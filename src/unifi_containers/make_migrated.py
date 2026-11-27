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


def steps(zbf):
    """The commands run inside the container, in order. Each must exit 0."""
    seed = ["python3", "-m", "unifi_runtime.fixture", "seed"] + (["--zbf"] if zbf else [])
    return [
        seed,
        ["python3", "-m", "unifi_runtime.fixture", "report", "before"],
        ["python3", "-m", "unifi_runtime.upgrade"],
        ["python3", "-m", "unifi_runtime.fixture", "report", "after"],
        ["python3", "-m", "unifi_runtime.fixture", "compare"],
    ]


def run_kwargs(contract):
    """docker-py run() keywords for the runtime contract the image publishes."""
    return {
        "cgroupns": contract["cgroupns"],
        "cap_drop": contract["cap_drop"],
        "cap_add": contract["cap_add"],
        "security_opt": contract["security_opt"],
        "tmpfs": contract["tmpfs"],
    }


def build(upgrade_image, out=None, zbf=False):
    """Seed, upgrade and snapshot. Returns an exit status."""
    out = DEFAULT_OUT if out is None else Path(out)
    name = f"migratedgen-{os.getpid()}"
    volume = f"migratedvol-{os.getpid()}"
    contract = testing.runtime_contract()

    client = docker.client()
    client.volumes.create(volume)
    try:
        volumes = dict(contract["volumes"])
        volumes[volume] = {"bind": contract["data_volume"], "mode": "rw"}
        container = client.containers.run(
            upgrade_image, name=name, detach=True, volumes=volumes, **run_kwargs(contract)
        )
        print("==> waiting for the console to become healthy", flush=True)
        if not docker.wait_healthy(name, HEALTH_TIMEOUT):
            return 1
        for argv in steps(zbf):
            print(f"==> {' '.join(argv[2:])}", flush=True)
            result = container.exec_run(argv)
            sys.stdout.write(result.output.decode("utf-8", "replace"))
            if result.exit_code != 0:
                print(f"{' '.join(argv)} exited {result.exit_code}", file=sys.stderr)
                return 1
        print("==> clean stop + snapshot", flush=True)
        container.stop(timeout=STOP_TIMEOUT)
        out.parent.mkdir(parents=True, exist_ok=True)
        snapshot(volume, out)
    finally:
        discard(lambda: client.containers.get(name).remove(force=True, v=True))
        discard(lambda: client.volumes.get(volume).remove(force=True))

    print(f"==> wrote {out} ({out.stat().st_size // (1 << 20)} MiB)")
    return 0
