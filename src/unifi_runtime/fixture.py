"""Seed a Network site with one of every re-keyed object, and report what an upgrade did to it.

    python3 -m unifi_runtime.fixture seed [--zbf]   # on the old app, before the upgrade
    python3 -m unifi_runtime.fixture report before  # snapshot every seeded collection
    python3 -m unifi_runtime.upgrade                # the upgrade under test
    python3 -m unifi_runtime.fixture report after
    python3 -m unifi_runtime.fixture compare        # -> /unifi/fixture-report.json

Network 11's migration re-keys every ObjectId to a UUID and rewrites some
references but not others, so a test needs a site where each kind of object
and reference exists before the upgrade. The payloads are the smallest ones
known to succeed on Network 10.6; each one is read back after it is written,
because a write's own response is not evidence of what was stored.

`--zbf` converts the site to the zone-based firewall first and adds a custom
zone and a policy that reference the LAN, the shape a console that adopted
zones on 10.x has. Without it the site keeps the legacy firewall, and the
migration converts it during the upgrade.

Talks to the console on 127.0.0.1:443 with the seeded X-API-KEY, so it runs
only in the -seeded and -upgrade variants.
"""

import json
import os
import sys
import time

from . import http
from .env import KEY_FILE

BASE = "https://127.0.0.1/proxy/network"
V1 = BASE + "/api/s/default"
V2 = BASE + "/v2/api/site/default"
OUT_DIR = "/unifi"
SEEDED = OUT_DIR + "/fixture.json"
MAPPING = OUT_DIR + "/id-mapping.json"
REPORT = OUT_DIR + "/fixture-report.json"
PREFIX = "fx-"

#: collection name -> (url, how a seeded item is named). The collections the
#: report snapshots; every seeded object lives in one of them.
COLLECTIONS = {
    "networkconf": (V1 + "/rest/networkconf", "name"),
    "wlanconf": (V1 + "/rest/wlanconf", "name"),
    "usergroup": (V1 + "/rest/usergroup", "name"),
    "portconf": (V1 + "/rest/portconf", "name"),
    "firewallgroup": (V1 + "/rest/firewallgroup", "name"),
    "portforward": (V1 + "/rest/portforward", "name"),
    "dynamicdns": (V1 + "/rest/dynamicdns", "host_name"),
    "user": (V1 + "/rest/user", "name"),
    "apgroup": (V2 + "/apgroups", "name"),
    "static_dns": (V2 + "/static-dns", "key"),
    "trafficroute": (V2 + "/trafficroutes", "description"),
    "nat": (V2 + "/nat", "description"),
    "firewall_zone": (V2 + "/firewall/zone", "name"),
    "firewall_policy": (V2 + "/firewall-policies", "name"),
    "device": (V1 + "/stat/device", "mac"),
}

#: References a test cares about, per collection: does the upgrade rewrite them?
REFERENCES = {
    "wlanconf": ("networkconf_id", "usergroup_id", "ap_group_ids"),
    "portconf": ("native_networkconf_id",),
    "user": ("network_id",),
    "trafficroute": ("network_id", "target_devices"),
    "nat": ("out_interface",),
    "firewall_zone": ("network_ids",),
    "firewall_policy": ("source", "destination"),
}

#: Fields whose survival across the upgrade is in question on real consoles.
WATCHED = {
    "user": ("use_fixedip", "fixed_ip"),
    "networkconf": ("enabled",),
    # A list on 10.6.109; a fresh write on 11.0.104 reads back as the string
    # Java's List.toString renders. Watched for whether the upgrade does it too.
    "dynamicdns": ("options",),
}

EMPTY_FILTER = {
    "filter_type": "NONE",
    "firewall_group_ids": [],
    "invert_address": False,
    "invert_port": False,
}


class FixtureError(RuntimeError):
    """A seed step was refused, or its result could not be read back."""


class Console:
    def __init__(self, key):
        self.headers = {"X-API-KEY": key}

    def request(self, method, url, payload=None):
        return http.json_request(url, method, payload, headers=self.headers, timeout=30)

    def call(self, method, url, payload=None):
        response = self.request(method, url, payload)
        if not response.ok:
            raise FixtureError(f"{method} {url} -> {response.status}: {response.text[:300]}")
        return response.json()

    def items(self, url):
        body = self.call("GET", url)
        return body.get("data", []) if isinstance(body, dict) else body


def items_of(console, collection):
    url, _ = COLLECTIONS[collection]
    return console.items(url)


def find(console, collection, value):
    """Re-read `collection` and return the item named `value`."""
    _, field = COLLECTIONS[collection]
    for item in items_of(console, collection):
        if item.get(field) == value:
            return item
    raise FixtureError(f"{collection} {value!r} was accepted but is not stored")


def create(console, collection, payload, url=None):
    _, field = COLLECTIONS[collection]
    # Several collections accept a duplicate name, and find() would then hand
    # back whichever came first: a second seed would report the wrong ids.
    if any(item.get(field) == payload[field] for item in items_of(console, collection)):
        raise FixtureError(f"{collection} {payload[field]!r} already exists; seed a fresh volume")
    console.call("POST", url or COLLECTIONS[collection][0], payload)
    item = find(console, collection, payload[field])
    print(f"    {collection:<16} {payload[field]:<22} {item['_id']}", flush=True)
    return item


def existing_wan(console, group):
    for network in items_of(console, "networkconf"):
        if network.get("purpose") == "wan" and network.get("wan_networkgroup") == group:
            return network
    return None


def zone_by_key(console, key):
    for zone in items_of(console, "firewall_zone"):
        if zone.get("zone_key") == key:
            return zone
    raise FixtureError(f"no {key} firewall zone")


# --- the site ----------------------------------------------------------


def seed(console, zbf=False):
    """Create every fixture object, references in dependency order. Returns name -> id."""
    made = {}

    def add(collection, payload, url=None):
        item = create(console, collection, payload, url)
        made[f"{collection}:{payload[COLLECTIONS[collection][1]]}"] = item["_id"]
        return item

    # NAT, port forwards and traffic routes all need a WAN. A site with an
    # adopted gateway already has one ("Internet 1"), and a second WAN of the
    # same group is refused, so that one is used. A site without a gateway has
    # none, and gets fx-wan. The second WAN is disabled on purpose: consoles
    # have been seen with it enabled after the upgrade, and this records
    # whether the migration is what does it.
    wan = existing_wan(console, "WAN")
    if wan is not None:
        made[f"networkconf:{wan['name']}"] = wan["_id"]
        print(f"    {'networkconf':<16} {wan['name']:<22} {wan['_id']} (the gateway's)", flush=True)
    else:
        wan = add(
            "networkconf",
            {
                "name": "fx-wan",
                "purpose": "wan",
                "enabled": True,
                "wan_networkgroup": "WAN",
                "wan_type": "dhcp",
                "wan_type_v6": "disabled",
            },
        )
    add(
        "networkconf",
        {
            "name": "fx-wan2",
            "purpose": "wan",
            "enabled": False,
            "wan_networkgroup": "WAN2",
            "wan_type": "dhcp",
            "wan_type_v6": "disabled",
        },
    )
    lan = add(
        "networkconf",
        {
            "name": "fx-lan",
            "purpose": "corporate",
            "enabled": True,
            "ip_subnet": "10.97.1.1/24",
            "vlan_enabled": True,
            "vlan": 971,
            "networkgroup": "LAN",
            "setting_preference": "manual",
            "dhcpd_enabled": True,
            "dhcpd_start": "10.97.1.6",
            "dhcpd_stop": "10.97.1.254",
            "dhcpd_leasetime": 7200,
        },
    )
    add(
        "dynamicdns",
        {
            "interface": "wan",
            "service": "dyndns",
            "host_name": "fx-ddns.example.com",
            "login": "fx-login",
            "x_password": "fx-secret",
            "server": "members.dyndns.org",
            "options": ["opt1=val1", "opt2=val2"],
        },
    )
    apgroup = add("apgroup", {"name": "fx-apg", "device_macs": []})
    usergroup = add(
        "usergroup", {"name": "fx-ug", "qos_rate_max_down": 1000, "qos_rate_max_up": 500}
    )
    add(
        "wlanconf",
        {
            "name": "fx-wlan",
            "enabled": True,
            "security": "wpapsk",
            "wpa_mode": "wpa2",
            "wpa_enc": "ccmp",
            "x_passphrase": "fixture-pass-1",
            "ap_group_ids": [apgroup["_id"]],
            "ap_group_mode": "all",
            "networkconf_id": lan["_id"],
            "usergroup_id": usergroup["_id"],
        },
    )
    add(
        "portconf",
        {
            "name": "fx-pc",
            "forward": "customize",
            "native_networkconf_id": lan["_id"],
            "tagged_networkconf_ids": [],
            "setting_preference": "manual",
            "poe_mode": "auto",
            "autoneg": True,
            "op_mode": "switch",
        },
    )
    add(
        "firewallgroup",
        {
            "name": "fx-fg",
            "group_type": "address-group",
            "group_members": ["192.0.2.10", "198.51.100.0/24"],
        },
    )
    for record_type, value in (("A", "10.1.2.3"), ("AAAA", "2001:db8::3")):
        # Same key twice: the natural key is (key, record_type), and find()
        # matching on the key alone would return the first one.
        console.call(
            "POST",
            COLLECTIONS["static_dns"][0],
            {
                "key": "fx.example",
                "record_type": record_type,
                "value": value,
                "enabled": True,
                "ttl": 300,
            },
        )
    for record in items_of(console, "static_dns"):
        if record.get("key") == "fx.example":
            made[f"static_dns:fx.example/{record['record_type']}"] = record["_id"]
    if not any(key.startswith("static_dns:") for key in made):
        raise FixtureError("static DNS records were accepted but are not stored")
    add(
        "portforward",
        {
            "name": "fx-pf",
            "enabled": True,
            "proto": "tcp",
            "dst_port": "8022",
            "fwd": "10.97.1.10",
            "fwd_port": "22",
            "src": "any",
            "pfwd_interface": "wan",
        },
    )
    add(
        "nat",
        {
            "description": "fx-nat",
            "enabled": True,
            "type": "MASQUERADE",
            "ip_version": "IPV4",
            "protocol": "all",
            "out_interface": wan["_id"],
            "source_filter": dict(EMPTY_FILTER),
            "destination_filter": dict(EMPTY_FILTER),
        },
    )
    # network_id is the egress (a WAN); the LAN goes in target_devices.
    add(
        "trafficroute",
        {
            "description": "fx-tr",
            "enabled": True,
            "network_id": wan["_id"],
            "kill_switch_enabled": True,
            "matching_target": "IP",
            "next_hop": "192.0.2.1",
            "ip_addresses": [{"ip_or_subnet": "192.0.2.0/24", "ip_version": "v4", "ports": [443]}],
            "domains": [],
            "ip_ranges": [],
            "regions": [],
            "target_devices": [{"type": "NETWORK", "network_id": lan["_id"]}],
        },
    )
    # Reserved addresses, the other field seen changed on real consoles after
    # the upgrade, and one client with no reservation for contrast.
    for n in (1, 2, 3):
        add(
            "user",
            {
                "mac": f"02:00:00:97:00:0{n}",
                "name": f"fx-client-{n}",
                "use_fixedip": True,
                "fixed_ip": f"10.97.1.10{n}",
                "network_id": lan["_id"],
            },
        )
    add("user", {"mac": "02:00:00:97:00:04", "name": "fx-client-4"})

    if zbf:
        seed_zbf(console, lan, add)
    return made


def seed_zbf(console, lan, add):
    """Convert the site to zones, then add a zone and a policy that reference the LAN."""
    # 204 on 10.6; 11.x sites are zone-based from birth and have no route.
    console.call("POST", V2 + "/firewall/migrate")
    # Proves the conversion made the built-in zones; fx-zone takes fx-lan from it.
    zone_by_key(console, "internal")
    external = zone_by_key(console, "external")
    # Moves fx-lan out of Internal: a network belongs to one zone.
    zone = add("firewall_zone", {"name": "fx-zone", "network_ids": [lan["_id"]]})
    add(
        "firewall_policy",
        {
            "name": "fx-pol",
            "enabled": True,
            "action": "ALLOW",
            "predefined": False,
            "index": 10000,
            "protocol": "all",
            "ip_version": "BOTH",
            "connection_state_type": "ALL",
            "connection_states": [],
            "logging": False,
            "create_allow_respond": False,
            "source": {
                "zone_id": zone["_id"],
                "matching_target": "NETWORK",
                "matching_target_type": "SPECIFIC",
                "network_ids": [lan["_id"]],
            },
            "destination": {"zone_id": external["_id"], "matching_target": "ANY"},
            "schedule": {"mode": "ALWAYS", "time_all_day": True, "repeat_on_days": []},
        },
    )


# --- reporting ---------------------------------------------------------


def snapshot(console):
    """Every collection, as stored now. One the app no longer serves is recorded, not fatal."""
    out = {}
    for collection in COLLECTIONS:
        try:
            out[collection] = items_of(console, collection)
        except FixtureError as exc:
            out[collection] = {"error": str(exc)}
    return out


def seeded_items(items, collection, ids=()):
    """The fixture's items: named fx-, every device, and anything recorded in `ids`."""
    _, field = COLLECTIONS[collection]
    if not isinstance(items, list):
        return {}
    named = {}
    for item in items:
        name = str(item.get(field, ""))
        if collection == "static_dns":
            name = f"{name}/{item.get('record_type')}"
        if (
            collection == "device"
            or name.startswith(PREFIX)
            or name.startswith("fx.")
            or item.get("_id") in ids
        ):
            named[name] = item
    return named


def compare(before, after, mapping, seeded_ids=()):
    """Per seeded object: old id, new id, what the migrator recorded, and the watched fields.

    `seeded_ids` are pre-upgrade ids the seed recorded but did not name, like a
    gateway's own WAN. After the upgrade they are found by name.
    """
    by_source = {row["source"]: row for row in mapping}
    seeded_ids = set(seeded_ids)
    names = {
        name
        for collection in COLLECTIONS
        for name in seeded_items(before.get(collection), collection, seeded_ids)
    }
    ids_before = {
        item["_id"]: (collection, name)
        for collection in COLLECTIONS
        for name, item in seeded_items(before.get(collection), collection, seeded_ids).items()
    }
    report: dict[str, list] = {
        key: [] for key in ("objects", "unmapped", "mismatched", "references", "watched")
    }
    for collection in COLLECTIONS:
        old = seeded_items(before.get(collection), collection, seeded_ids)
        new = {
            name: item
            for name, item in _by_name(after.get(collection), collection).items()
            if name in names
        }
        for name in sorted(set(old) | set(new)):
            was, now = old.get(name, {}), new.get(name, {})
            row = by_source.get(was.get("_id"))
            entry = {
                "collection": collection,
                "name": name,
                "before": was.get("_id"),
                "after": now.get("_id"),
                "mapped_type": row and row["type"],
                "legacy_id": now.get("legacy_id"),
            }
            report["objects"].append(entry)
            if was and not row:
                report["unmapped"].append(entry)
            elif row and now and row["target"] != now.get("_id"):
                report["mismatched"].append(entry)
            for field in REFERENCES.get(collection, ()):
                if field in was or field in now:
                    report["references"].append(
                        {
                            "collection": collection,
                            "name": name,
                            "field": field,
                            "before": was.get(field),
                            "after": now.get(field),
                            "still_old_ids": sorted(_old_ids(now.get(field), ids_before)),
                        }
                    )
            for field in WATCHED.get(collection, ()):
                if was.get(field) != now.get(field):
                    report["watched"].append(
                        {
                            "collection": collection,
                            "name": name,
                            "field": field,
                            "before": was.get(field),
                            "after": now.get(field),
                        }
                    )
    return report


def _by_name(items, collection):
    return seeded_items(
        items, collection, {i.get("_id") for i in items or [] if isinstance(i, dict)}
    )


def _old_ids(value, ids_before):
    """Pre-upgrade ids still present anywhere inside `value`."""
    found = set()
    if isinstance(value, str) and value in ids_before:
        found.add(value)
    elif isinstance(value, list):
        for part in value:
            found |= _old_ids(part, ids_before)
    elif isinstance(value, dict):
        for part in value.values():
            found |= _old_ids(part, ids_before)
    return found


# --- the command -------------------------------------------------------


def write_json(path, value):
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        json.dump(value, handle, indent=1, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def read_json(path):
    with open(path) as handle:
        return json.load(handle)


def console_from_key(path=KEY_FILE):
    try:
        with open(path) as handle:
            return Console(handle.read().strip())
    except OSError as exc:
        raise FixtureError(f"no API key at {path}: this needs a -seeded or -upgrade image") from exc


USAGE = (
    "usage: python3 -m unifi_runtime.fixture "
    "seed [--zbf] | report <label> | compare | wait-devices <count> | adopt <count>"
)

#: Adoption takes ~30s a device; re-informing after the upgrade about as long.
DEVICE_TIMEOUT = 600


# --- adoption ------------------------------------------------------------
#
# Ported from ubitofu's tests/controllertest/adopt.py, timings included: the
# device must exist before it is adopted, an adopt takes tens of seconds and
# re-sending it restarts the process, and CannotAdopt against a seconds-old
# pending doc means "not yet". One case is added. Measured on 10.6.109 (1 run
# in 4), an accepted adopt can be lost: the doc reads adopted=true, state 9,
# while the controller answers the device's informs with 404 and never queues
# its mgmt_cfg. ubitofu never re-sends to an adopted doc, so that device would
# sit until the deadline. State 9 is INFORM_ERROR in the 10.6.109 device-state
# enum, not a rejection. Here a doc stuck at 9 past READOPT_AFTER is adopted
# again, at most READOPT_LIMIT times, and nothing is adopted until the whole
# fleet is pending.

POLL = 6.0
READOPT_AFTER = 90.0
READOPT_LIMIT = 3
ADOPT_TIMEOUT = 600.0
STATE_CONNECTED = 1
STATE_ADOPTION_FAILED = 9
_RETRYABLE_ADOPT = ("cannotadopt",)


def devices_by_mac(console):
    return {str(d.get("mac", "")).lower(): d for d in items_of(console, "device")}


def send_adopt(console, mac):
    """'' when accepted, the message when it is the retryable kind; raises otherwise."""
    response = console.request("POST", V1 + "/cmd/devmgr", {"cmd": "adopt", "mac": mac})
    meta = response.json().get("meta") or {}
    if meta.get("rc") == "ok":
        return ""
    message = str(meta.get("msg", "")) or f"HTTP {response.status}"
    if any(term in message.lower() for term in _RETRYABLE_ADOPT):
        return message
    raise FixtureError(f"adopt {mac} rejected: {meta or response.text[:200]}")


def _connected(doc):
    return doc.get("state") == STATE_CONNECTED and bool(doc.get("adopted"))


def _describe(mac, doc, sent):
    if doc is None:
        return f"{mac}=absent (adopts sent: {sent})"
    return "{}=state={!r},adopted={},adopts sent: {}".format(
        mac, doc.get("state"), bool(doc.get("adopted")), sent
    )


def adopt(console, count, timeout=ADOPT_TIMEOUT, clock=time.monotonic, sleep=time.sleep):
    """Adopt `count` informing devices and block until all of them are connected."""
    deadline = clock() + timeout
    issued: dict[str, float] = {}
    sent: dict[str, int] = {}
    rejected: dict[str, str] = {}
    while True:
        try:
            seen = devices_by_mac(console)
        except FixtureError:
            seen = {}
        want = sorted(seen)
        pending = [m for m in want if not _connected(seen[m])]
        if len(want) >= count and not pending:
            print(f"==> {len(want)} devices adopted and connected", flush=True)
            return
        now = clock()
        # Nothing is adopted until the whole fleet is informing: the one lost
        # adopt was issued the second the console came up, and every run that
        # waited for all devices to be pending first adopted cleanly.
        ready = len(want) >= count or sent
        for mac in pending if ready else ():
            doc = seen[mac]
            last = issued.get(mac)
            stale = last is None or now - last >= READOPT_AFTER
            lost = doc.get("adopted") and doc.get("state") == STATE_ADOPTION_FAILED
            if doc.get("adopted") and not lost:
                issued[mac] = now  # provisioning; re-sending would restart it
                continue
            if not stale:
                continue
            if sent.get(mac, 0) > READOPT_LIMIT:
                raise FixtureError(
                    "gave up re-adopting "
                    + _describe(mac, doc, sent[mac])
                    + (f" last-rejection={rejected[mac]!r}" if mac in rejected else "")
                )
            message = send_adopt(console, doc.get("mac", mac))
            if message:
                # Retryable: again next poll, and not counted against the
                # bound, which is for adopts the controller accepted and lost.
                rejected[mac] = message
                issued.pop(mac, None)
                continue
            sent[mac] = sent.get(mac, 0) + 1
            print(f"    adopt {mac} (state {doc.get('state')}, attempt {sent[mac]})", flush=True)
            issued[mac] = now
        if clock() > deadline:
            detail = ", ".join(_describe(m, seen.get(m), sent.get(m, 0)) for m in pending)
            raise FixtureError(
                f"{len(want)}/{count} devices seen, not all connected after {timeout}s: "
                + (detail or "none informing")
            )
        sleep(POLL)


def wait_devices(console, count, timeout=DEVICE_TIMEOUT, clock=None, sleep=None):
    """Block until `count` devices are adopted and connected (state 1)."""
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    deadline = clock() + timeout
    while True:
        try:
            connected = [d for d in items_of(console, "device") if d.get("state") == 1]
        except FixtureError:
            # The app restarts across an upgrade; a refused read is not a verdict.
            connected = []
        if len(connected) >= count:
            print(f"==> {len(connected)} devices connected", flush=True)
            return connected
        if clock() > deadline:
            raise FixtureError(f"{len(connected)}/{count} devices connected after {timeout}s")
        sleep(5)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if argv[:1] == ["seed"] and argv[1:] in ([], ["--zbf"]):
            zbf = argv[1:] == ["--zbf"]
            print(
                f"==> seeding the {'zone-based' if zbf else 'legacy-firewall'} fixture", flush=True
            )
            made = seed(console_from_key(), zbf=zbf)
            write_json(SEEDED, {"flavour": "zbf" if zbf else "default", "ids": made})
        elif argv[:1] == ["report"] and len(argv) == 2:
            write_json(f"{OUT_DIR}/fixture-{argv[1]}.json", snapshot(console_from_key()))
        elif argv[:1] == ["adopt"] and len(argv) == 2 and argv[1].isdigit():
            adopt(console_from_key(), int(argv[1]))
        elif argv[:1] == ["wait-devices"] and len(argv) == 2 and argv[1].isdigit():
            wait_devices(console_from_key(), int(argv[1]))
        elif argv == ["compare"]:
            seeded = read_json(SEEDED)
            report = compare(
                read_json(OUT_DIR + "/fixture-before.json"),
                read_json(OUT_DIR + "/fixture-after.json"),
                read_json(MAPPING),
                seeded_ids=seeded["ids"].values(),
            )
            report["seeded"] = seeded
            write_json(REPORT, report)
            print(
                "==> {} objects, {} unmapped, {} mismatched, {} watched fields changed".format(
                    len(report["objects"]),
                    len(report["unmapped"]),
                    len(report["mismatched"]),
                    len(report["watched"]),
                ),
                flush=True,
            )
        else:
            print(USAGE, file=sys.stderr)
            return 2
    except (FixtureError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
