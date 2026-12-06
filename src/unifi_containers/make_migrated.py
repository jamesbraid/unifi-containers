"""Produce the migrated variant's volume: a seeded site, already upgraded.

Boots the upgrade variant on a scratch volume, seeds one of every re-keyed object
on the old Network app, upgrades it in place, clean-stops, and snapshots /unifi
for unifi-os/migrated/Dockerfile to ADD. A test that only needs the result of
the migration then starts from it in one boot instead of three steps.

The snapshot carries the fixture's own record of the upgrade:
/unifi/fixture-report.json (old id, new id and the migrator's mapping for every
seeded object, references left on old ids, watched fields that changed),
fixture-before.json / fixture-after.json, and id-mapping.json.

With an emulated fleet it also writes each device's saved unifi-emu state to
devices/ beside the snapshot, for the image to carry outside /unifi. The
emulator is stopped before the snapshot, and without its state a fresh one
with the same MACs starts on the default key, which the console won't take
back. The state is read after the post-upgrade report, from devices that have
been informing the upgraded console since it came back, so it holds the key
that console last accepted.
"""

import io
import json
import os
import re
import shutil
import sys
import tarfile
from pathlib import Path

from unifi_containers import docker, testing
from unifi_containers.make_seed import discard, snapshot

#: src/unifi_containers/ -> the repo root, where the image directories live.
DEFAULT_OUT = Path(__file__).resolve().parents[2] / "unifi-os" / "migrated" / "fixture.tgz"
HEALTH_TIMEOUT = testing.UOS_STARTUP_TIMEOUT
#: Room for postgres, mongod and the app to stop cleanly. A snapshot of a
#: killed database is the one thing this image must not contain.
STOP_TIMEOUT = 180


#: The emulated fleet: an AP, a switch, and a gateway. The gateway matters
#: beyond its own record: adopting it creates the site's WAN ("Internet 1"),
#: whose fields the migration rewrites.
DEVICE_MODELS = ("U7PRO", "USM8P", "UXGENT")

#: The fleet's first MAC, less one: unifi-emu gives the device at index i the
#: base plus i + 1. Locally administered, because unifi-emu-herder accepts
#: only such MACs, and a consumer resuming the fleet must reuse these.
DEVICE_MAC_BASE = "02:27:22:e0:00:00"

#: Where the emulator keeps each device's state, inside its own container.
#: unifi-emu creates the directory; it is read back once the emulator stops.
EMU_STATE_DIR = "/state"

#: The inform key of an unadopted device.
DEFAULT_AUTHKEY = "ba86f2bbe107c7c57eb5f2690775c712"

#: unifi-emu names a device's state file for its MAC's hex digits.
STATE_FILE = re.compile(r"^[0-9a-f]{12}\.json$")


class CaptureError(Exception):
    """The fleet's saved state cannot resume it on the console that was snapshotted."""


def steps(zbf, devices=0):
    """The commands run inside the container, in order. Each must exit 0.

    With devices, each report waits for the whole fleet to be connected first:
    after the upgrade they re-inform to the new app, and a snapshot taken before
    they do would record the reconnect, not the migration.
    """
    fixture = ["python3", "-m", "unifi_runtime.fixture"]
    adopt = [fixture + ["adopt", str(devices)]] if devices else []
    wait = [fixture + ["wait-devices", str(devices)]] if devices else []
    return (
        adopt
        + [fixture + ["seed"] + (["--zbf"] if zbf else [])]
        + [fixture + ["report", "before"]]
        + [["python3", "-m", "unifi_runtime.upgrade"]]
        + wait
        + [fixture + ["report", "after"], fixture + ["compare"]]
    )


def emulator_args(console, models=DEVICE_MODELS):
    """unifi-emu's command line: inform to the console, and nothing more.

    Not `-adopt`: unifi-emu 0.6.0 adopts serially inside one deadline, so a
    single lost adopt (measured, 1 run in 4) sank the whole fleet. The fixture
    adopts from inside the console instead, with a per-device retry.
    """
    return [
        "-models",
        ",".join(models),
        "-inform",
        f"http://{console}:8080/inform",
        "-state-dir",
        EMU_STATE_DIR,
    ]


def fleet(models=DEVICE_MODELS, base=DEVICE_MAC_BASE):
    """(model, mac) for each device, derived the way unifi-emu derives them."""
    value = int(base.replace(":", ""), 16)
    out = []
    for index, model in enumerate(models):
        digits = f"{value + index + 1:012x}"
        out.append((model, ":".join(digits[i : i + 2] for i in range(0, 12, 2))))
    return out


def state_file(mac):
    return mac.replace(":", "").lower() + ".json"


def read_states(archive):
    """{file name: raw bytes} for each state file in a get_archive tar of EMU_STATE_DIR.

    unifi-emu writes through a dot-prefixed temporary file and a rename, so a
    leftover temporary is skipped rather than taken for a state.
    """
    states = {}
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar.getmembers():
            name = os.path.basename(member.name)
            if member.isfile() and STATE_FILE.match(name):
                handle = tar.extractfile(member)
                if handle is not None:
                    states[name] = handle.read()
    return states


def _devices_by_mac(report):
    devices = report.get("device") if isinstance(report, dict) else None
    if not isinstance(devices, list):
        return {}
    return {str(d.get("mac", "")).lower(): d for d in devices}


def capture(states, before, after, devices=None):
    """The herder request that resumes the fleet, and what was learned checking it.

    Raises CaptureError when a device has no state, isn't adopted, still holds
    the default key, or holds a key the upgraded console says is not its own.
    `before` and `after` are the fixture's reports from either side of the
    upgrade. Where the console's device docs carry `x_authkey`, the saved key
    is held to the post-upgrade one, and the two sides are compared to say
    whether the upgrade changed it. Where they don't, that is said instead.
    """
    devices = fleet() if devices is None else devices
    before_docs, after_docs = _devices_by_mac(before), _devices_by_mac(after)
    resumed, notes = [], []
    for model, mac in devices:
        raw = states.get(state_file(mac))
        if raw is None:
            raise CaptureError(f"{model} {mac} saved no state")
        try:
            state = json.loads(raw)
        except ValueError as exc:
            raise CaptureError(f"{model} {mac} saved a state that does not parse: {exc}") from None
        key = state.get("authkey")
        if not state.get("adopted") or not key or key == DEFAULT_AUTHKEY:
            raise CaptureError(f"{model} {mac} saved a state that is not adopted")
        held = (after_docs.get(mac) or {}).get("x_authkey")
        if held is None:
            notes.append(f"{model} {mac}: adopted; the console reports no x_authkey to check")
        elif held != key:
            raise CaptureError(f"{model} {mac} saved a key the upgraded console does not hold")
        else:
            earlier = (before_docs.get(mac) or {}).get("x_authkey")
            if earlier is None:
                upgrade = "not reported before the upgrade"
            elif earlier == held:
                upgrade = "unchanged by the upgrade"
            else:
                upgrade = "changed by the upgrade"
            notes.append(f"{model} {mac}: saved key matches the console's, {upgrade}")
        resumed.append({"model": model, "mac": mac, "state": state})
    return {"version": 1, "devices": resumed}, notes


def write_devices(directory, states=None, request=None):
    """Replace `directory` with the state files as saved, and the herder request.

    With no fleet it is left empty, so the migrated Dockerfile's COPY still has
    a source.
    """
    directory = Path(directory)
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True)
    for name, raw in (states or {}).items():
        (directory / name).write_bytes(raw)
    if request is not None:
        (directory / "request.json").write_text(json.dumps(request, indent=2) + "\n")


def run_kwargs(contract):
    """docker-py run() keywords for the runtime contract the image publishes."""
    return {
        "cgroupns": contract["cgroupns"],
        "cap_drop": contract["cap_drop"],
        "cap_add": contract["cap_add"],
        "security_opt": contract["security_opt"],
        "tmpfs": contract["tmpfs"],
    }


def console_json(container, path):
    """A JSON file from inside the running console, or None when it can't be read."""
    result = container.exec_run(["cat", path])
    if result.exit_code != 0:
        return None
    try:
        return json.loads(result.output)
    except ValueError:
        return None


def build(upgrade_image, out=None, zbf=False, emu_image=None, emu_env=None):
    """Seed, upgrade and snapshot. Returns an exit status.

    With `emu_image`, a unifi-emu fleet is adopted before the seed and kept
    informing through the upgrade, so devices are among the re-keyed objects.
    It is stopped before the snapshot, after each device's state is saved to
    devices/ beside `out`: in the image the devices are adopted but offline
    until something informs as them again, which that state lets it do.
    """
    out = DEFAULT_OUT if out is None else Path(out)
    devices_dir = out.parent / "devices"
    write_devices(devices_dir)
    name = f"migratedgen-{os.getpid()}"
    emu = f"migratedemu-{os.getpid()}"
    volume = f"migratedvol-{os.getpid()}"
    network = f"migratednet-{os.getpid()}"
    contract = testing.runtime_contract()

    client = docker.client()
    client.volumes.create(volume)
    client.networks.create(network)
    try:
        volumes = dict(contract["volumes"])
        volumes[volume] = {"bind": contract["data_volume"], "mode": "rw"}
        container = client.containers.run(
            upgrade_image,
            name=name,
            detach=True,
            volumes=volumes,
            network=network,
            **run_kwargs(contract),
        )
        print("==> waiting for the console to become healthy", flush=True)
        if not docker.wait_healthy(name, HEALTH_TIMEOUT):
            return 1
        if emu_image:
            print(f"==> adopting {', '.join(DEVICE_MODELS)} from {emu_image}", flush=True)
            client.containers.run(
                emu_image,
                emulator_args(name),
                name=emu,
                detach=True,
                network=network,
                environment={"SIM_MAC_BASE": DEVICE_MAC_BASE, **(emu_env or {})},
            )
        for argv in steps(zbf, devices=len(DEVICE_MODELS) if emu_image else 0):
            print(f"==> {' '.join(argv[2:])}", flush=True)
            result = container.exec_run(argv)
            sys.stdout.write(result.output.decode("utf-8", "replace"))
            if result.exit_code != 0:
                print(f"{' '.join(argv)} exited {result.exit_code}", file=sys.stderr)
                if emu_image:
                    # The cleanup below removes the emulator, and with it the
                    # only record of why a device did not adopt.
                    tail = client.containers.get(emu).logs(tail=30).decode("utf-8", "replace")
                    print(f"--- {emu} log tail\n{tail}", file=sys.stderr)
                return 1
        if emu_image:
            # After the last report, with the console still up: what the
            # devices hold now is what the upgraded console last accepted.
            print("==> stopping the emulator and saving each device's state", flush=True)
            emulator = client.containers.get(emu)
            emulator.stop(timeout=10)
            stream, _ = emulator.get_archive(EMU_STATE_DIR)
            states = read_states(b"".join(stream))
            try:
                request, notes = capture(
                    states,
                    console_json(container, "/unifi/fixture-before.json"),
                    console_json(container, "/unifi/fixture-after.json"),
                )
            except CaptureError as exc:
                print(f"device state: {exc}", file=sys.stderr)
                tail = emulator.logs(tail=30).decode("utf-8", "replace")
                print(f"--- {emu} log tail\n{tail}", file=sys.stderr)
                return 1
            for note in notes:
                print(f"    {note}", flush=True)
            write_devices(devices_dir, states, request)
        print("==> clean stop + snapshot", flush=True)
        container.stop(timeout=STOP_TIMEOUT)
        out.parent.mkdir(parents=True, exist_ok=True)
        snapshot(volume, out)
    finally:
        if emu_image:
            discard(lambda: client.containers.get(emu).remove(force=True, v=True))
        discard(lambda: client.containers.get(name).remove(force=True, v=True))
        discard(lambda: client.volumes.get(volume).remove(force=True))
        discard(lambda: client.networks.get(network).remove())

    print(f"==> wrote {out} ({out.stat().st_size // (1 << 20)} MiB)")
    return 0
