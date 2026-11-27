"""The upgrade fixture's seeder and its before/after comparison, without a console."""

import pytest

from unifi_runtime import fixture, http

OLD_LAN = "6b099edf37187d91bbcb9430"
NEW_LAN = "336c35cf-b269-42cd-9001-db0197f0ebc8"


class FakeConsole:
    """Stores what is POSTed; GET returns it. Enough for create()'s read-back."""

    def __init__(self, drop=False):
        self.stored = {}
        self.drop = drop

    def call(self, method, url, payload=None):
        if method == "POST" and not self.drop:
            item = dict(payload, _id=f"id{len(self.stored)}")
            self.stored.setdefault(url, []).append(item)
        return {}

    def items(self, url):
        return list(self.stored.get(url, []))


def test_create_reads_back_what_it_wrote():
    console = FakeConsole()
    item = fixture.create(console, "usergroup", {"name": "fx-ug"})
    assert item["_id"] == "id0"


def test_an_accepted_but_unstored_write_is_an_error():
    with pytest.raises(fixture.FixtureError, match="not stored"):
        fixture.create(FakeConsole(drop=True), "usergroup", {"name": "fx-ug"})


def test_seeding_twice_is_refused_rather_than_reporting_the_wrong_ids():
    console = FakeConsole()
    fixture.create(console, "usergroup", {"name": "fx-ug"})
    with pytest.raises(fixture.FixtureError, match="already exists"):
        fixture.create(console, "usergroup", {"name": "fx-ug"})


def snapshot(lan_id, user_net, use_fixedip=True):
    return {
        "networkconf": [{"_id": lan_id, "name": "fx-lan", "enabled": True}],
        "user": [
            {
                "_id": "u-" + lan_id,
                "name": "fx-client-1",
                "network_id": user_net,
                "use_fixedip": use_fixedip,
                "fixed_ip": "10.97.1.101",
            }
        ],
        "device": [],
        "nat": {"error": "gone"},
    }


MAPPING = [
    {"type": "networkconf", "source": OLD_LAN, "target": NEW_LAN},
    {"type": "user", "source": "u-" + OLD_LAN, "target": "u-" + NEW_LAN},
]


def test_compare_pairs_each_object_with_the_migrators_record():
    report = fixture.compare(snapshot(OLD_LAN, OLD_LAN), snapshot(NEW_LAN, NEW_LAN), MAPPING)
    lan = next(o for o in report["objects"] if o["name"] == "fx-lan")
    assert (lan["before"], lan["after"], lan["mapped_type"]) == (OLD_LAN, NEW_LAN, "networkconf")
    assert report["unmapped"] == [] and report["mismatched"] == []


def test_compare_flags_a_reference_left_on_an_old_id():
    # Measured: rest/user.network_id keeps the old networkconf ObjectId.
    report = fixture.compare(snapshot(OLD_LAN, OLD_LAN), snapshot(NEW_LAN, OLD_LAN), MAPPING)
    ref = next(r for r in report["references"] if r["field"] == "network_id")
    assert ref["still_old_ids"] == [OLD_LAN]


def test_compare_records_a_watched_field_that_changed():
    report = fixture.compare(
        snapshot(OLD_LAN, OLD_LAN), snapshot(NEW_LAN, NEW_LAN, use_fixedip=False), MAPPING
    )
    assert report["watched"] == [
        {
            "collection": "user",
            "name": "fx-client-1",
            "field": "use_fixedip",
            "before": True,
            "after": False,
        }
    ]


def test_compare_catches_an_unmapped_or_mismatched_object():
    bad = [{"type": "networkconf", "source": OLD_LAN, "target": "somewhere-else"}]
    report = fixture.compare(snapshot(OLD_LAN, OLD_LAN), snapshot(NEW_LAN, NEW_LAN), bad)
    assert [o["name"] for o in report["mismatched"]] == ["fx-lan"]
    assert [o["name"] for o in report["unmapped"]] == ["fx-client-1"]


def test_old_ids_are_found_inside_nested_references():
    found = fixture._old_ids({"source": {"network_ids": [OLD_LAN, NEW_LAN]}}, {OLD_LAN: None})
    assert found == {OLD_LAN}


def test_unknown_command_is_a_usage_error():
    assert fixture.main(["sideways"]) == 2
    assert fixture.main(["seed", "--everything"]) == 2


class DeviceConsole:
    def __init__(self, polls):
        self.polls = iter(polls)

    def items(self, url):
        result = next(self.polls)
        if isinstance(result, Exception):
            raise result
        return result


def test_wait_devices_returns_once_enough_are_connected():
    polls = [
        [],
        fixture.FixtureError("app restarting"),
        [{"state": 1}, {"state": 2}],
        [{"state": 1}] * 2,
    ]
    connected = fixture.wait_devices(DeviceConsole(polls), 2, sleep=lambda s: None)
    assert len(connected) == 2


def test_wait_devices_gives_up_saying_how_many_made_it():
    ticks = iter(range(0, 10_000, 100))
    console = DeviceConsole([[{"state": 1}]] * 100)
    with pytest.raises(fixture.FixtureError, match="1/3 devices"):
        fixture.wait_devices(
            console, 3, timeout=300, clock=lambda: next(ticks), sleep=lambda s: None
        )


# --- adoption ------------------------------------------------------------


class Fleet:
    """A controller's device docs, scripted per adopt sent."""

    def __init__(self, macs, on_adopt):
        self.docs = {mac: {"mac": mac, "state": 2, "adopted": False} for mac in macs}
        self.on_adopt = on_adopt
        self.adopts = []

    def items(self, url):
        return list(self.docs.values())

    def request(self, method, url, payload=None):
        mac = payload["mac"]
        self.adopts.append(mac)
        self.docs[mac].update(self.on_adopt(mac, self.adopts.count(mac)))
        return http.Response(200, b'{"meta":{"rc":"ok"}}')


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_an_adopt_lost_at_state_9_is_sent_again_after_the_wait():
    # Measured: accepted, doc adopted=true state 9, never provisioned. The
    # second adopt recovers it.
    def on_adopt(mac, n):
        return {"adopted": True, "state": 9 if n == 1 else 1}

    fleet, clock = Fleet(["aa", "bb"], lambda m, n: {"adopted": True, "state": 1}), Clock()
    fleet.on_adopt = lambda mac, n: (
        on_adopt(mac, n) if mac == "aa" else {"adopted": True, "state": 1}
    )
    fixture.adopt(fleet, 2, clock=clock, sleep=clock.sleep)
    assert fleet.adopts.count("aa") == 2 and fleet.adopts.count("bb") == 1
    assert clock.now >= fixture.READOPT_AFTER


def test_a_provisioning_device_is_not_restarted_by_a_re_adopt():
    fleet, clock = Fleet(["aa"], lambda m, n: {"adopted": True, "state": 5}), Clock()
    with pytest.raises(fixture.FixtureError, match="not all connected"):
        fixture.adopt(fleet, 1, timeout=600, clock=clock, sleep=clock.sleep)
    assert fleet.adopts == ["aa"]


def test_re_adopts_are_bounded_and_the_failure_names_the_device():
    fleet, clock = Fleet(["aa"], lambda m, n: {"adopted": True, "state": 9}), Clock()
    with pytest.raises(fixture.FixtureError, match="aa=state=9,adopted=True,adopts sent: 4"):
        fixture.adopt(fleet, 1, timeout=3600, clock=clock, sleep=clock.sleep)
    assert len(fleet.adopts) == 1 + fixture.READOPT_LIMIT


def test_adoption_waits_for_the_whole_fleet_to_be_seen():
    fleet, clock = Fleet([], lambda m, n: {}), Clock()
    with pytest.raises(fixture.FixtureError, match="0/3 devices seen"):
        fixture.adopt(fleet, 3, timeout=60, clock=clock, sleep=clock.sleep)


def test_nothing_is_adopted_until_the_whole_fleet_is_pending():
    fleet, clock = Fleet(["aa"], lambda m, n: {"adopted": True, "state": 1}), Clock()
    with pytest.raises(fixture.FixtureError, match="1/2 devices seen"):
        fixture.adopt(fleet, 2, timeout=60, clock=clock, sleep=clock.sleep)
    assert fleet.adopts == []
