"""Produce the migrated variant's volume: a seeded site, already upgraded.

Boots the upgrade variant on a scratch volume, seeds one of every re-keyed object
on the old Network app, upgrades it in place, clean-stops, and snapshots /unifi
for unifi-os/migrated/Dockerfile to ADD. A test that only needs the result of
the migration then starts from it in one boot instead of three steps.

The snapshot carries the fixture's own record of the upgrade:
/unifi/fixture-report.json (old id, new id and the migrator's mapping for every
seeded object, references left on old ids, watched fields that changed),
fixture-before.json / fixture-after.json, and id-mapping.json.
"""

import os
import sys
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
    return ["-models", ",".join(models), "-inform", f"http://{console}:8080/inform"]


def run_kwargs(contract):
    """docker-py run() keywords for the runtime contract the image publishes."""
    return {
        "cgroupns": contract["cgroupns"],
        "cap_drop": contract["cap_drop"],
        "cap_add": contract["cap_add"],
        "security_opt": contract["security_opt"],
        "tmpfs": contract["tmpfs"],
    }


def build(upgrade_image, out=None, zbf=False, emu_image=None, emu_env=None):
    """Seed, upgrade and snapshot. Returns an exit status.

    With `emu_image`, a unifi-emu fleet is adopted before the seed and kept
    informing through the upgrade, so devices are among the re-keyed objects.
    It is stopped before the snapshot: in the image they are adopted but
    offline until something informs as them again.
    """
    out = DEFAULT_OUT if out is None else Path(out)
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
                environment=emu_env or {},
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
        print("==> clean stop + snapshot", flush=True)
        if emu_image:
            client.containers.get(emu).stop(timeout=10)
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
