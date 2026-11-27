"""Simulation-mode seed for the bundled Network Application.

Runs from the entrypoint's init-hook dir before the systemd handoff. Targets the
Network App API on 127.0.0.1:8081 and leaves the UOS ucore API unconfigured: the
demo Network App and unifi-core's /api/setup are mutually exclusive.
"""

import os
import subprocess
import sys

from .. import sysprops

#: The app's own link to its data directory, which the deb ships. UniFi OS 5
#: points it at /var/lib/unifi; UniFi OS 6 moved the data to /data/unifi/data
#: while keeping /var/lib/unifi for env-overrides, so a key written there is
#: never read and the demo never seeds.
APP_DATA_LINK = "/usr/lib/unifi/data"
#: Where the standalone image keeps it. Its link is made at boot by the
#: service helper, after this hook has run.
FALLBACK_DIR = "/var/lib/unifi"
OWNER = "unifi:unifi"


def sysprops_path(link=APP_DATA_LINK, fallback=FALLBACK_DIR):
    """The system.properties the Network App will actually read."""
    directory = os.path.realpath(link) if os.path.islink(link) else fallback
    return os.path.join(directory, "system.properties")


def demo_settings(env):
    """The keys simulation mode needs."""
    return {
        "is_simulation": "true",
        "demo.num_uap": env.get("DEMO_NUM_UAP") or "3",
        "demo.num_ugw": env.get("DEMO_NUM_UGW") or "1",
        "demo.num_usw": env.get("DEMO_NUM_USW") or "5",
    }


def apply(path=None, env=None):
    """Add the demo keys to system.properties; the Network App rewrites this file itself."""
    env = os.environ if env is None else env
    path = path or sysprops_path()
    os.makedirs(os.path.dirname(path) or "/", exist_ok=True)
    try:
        with open(path) as handle:
            existing = handle.read()
    except OSError:
        existing = ""
    with open(path, "w") as handle:
        handle.write(sysprops.merge(existing, demo_settings(env), only_if_absent=True))


def main(env=None):
    path = sysprops_path()
    apply(path=path, env=env)
    # The account may not exist in a stripped image; the file is still
    # readable by the app either way.
    subprocess.call(["chown", OWNER, path], stderr=subprocess.DEVNULL)
    return 0


if __name__ == "__main__":
    sys.exit(main())
