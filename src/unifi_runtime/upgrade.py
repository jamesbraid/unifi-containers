"""Upgrade the bundled Network app in place, and wait for its database migration.

    python3 -m unifi_runtime.upgrade          # install the staged release, then wait
    python3 -m unifi_runtime.upgrade wait     # an upgrade started some other way: wait

Network 11 moves the controller from MongoDB to PostgreSQL and re-keys every
ObjectId to a UUID, and it does that only when an existing 10.x database is
upgraded. A fresh install never shows it. So the -upgrade image ships the 10.x
app with the next release already downloaded, and this command performs the
upgrade a console would: the product's own updater (`uos runnable install`)
installs it, and the new app migrates its database on first start.

It needs no internet. `uos runnable install` resolves metadata from the
firmware API unless given `--direct-url`, and it resolves a dependency the
same way, so each staged deb is served from loopback and installed by
direct URL, dependencies before the app. The bytes installed are the ones
staged at build, whatever the firmware API says later.

Measured on UniFi OS 6.0.21: with egress, each package installs in about a
second. With none, each `uos runnable install` sits in a network wait for
about 95 seconds before it unpacks, so the 10.6.109 -> 11.0.104 upgrade takes
about six minutes instead of one. The migration itself is the same either
way.

The command returns once the migration has finished, which a responsive
/status does not prove: the migrator stamps db_migrator/version with the app
version when its last phase completes, and only then does the app start
serving. On success it leaves two files on the data volume:

    /unifi/upgrade.json     what was upgraded, to what, and how long it took
    /unifi/id-mapping.json  every re-keyed id: [{"type", "source", "target"}]

id-mapping.json is the migrator's own `config.id_mapping` table, old ObjectId
to new UUID per collection type, so a test can assert that an object kept its
identity rather than just that it has a UUID.
"""

import functools
import json
import os
import subprocess
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

from . import http

#: Baked by the -upgrade image's Dockerfile, outside /data so it stays in the
#: image instead of being copied onto every volume.
STAGE_DIR = "/usr/local/share/unifi-containers/upgrade"
APP_PACKAGE = "unifi"

#: The app's own data link (see entrypoint.demo); the migrator writes here.
APP_DATA = "/usr/lib/unifi/data"
MIGRATOR_VERSION = APP_DATA + "/db_migrator/version"
MIGRATION_LOG = "/usr/lib/unifi/logs/migration.log"

STATUS_URL = "http://127.0.0.1:8081/status"

RESULT_FILE = "/unifi/upgrade.json"
MAPPING_FILE = "/unifi/id-mapping.json"

#: The console's application postgres cluster, where Network 11 keeps its data.
PG_PORT = "5434"
PG_DATABASE = "unifi-network"
MAPPING_QUERY = (
    "select coalesce(json_agg(json_build_object("
    "'type', type, 'source', source, 'target', target) order by type, source), '[]')"
    " from config.id_mapping"
)

#: A large site migrates for minutes; a small one in about fifteen seconds.
DEFAULT_TIMEOUT = 1800
POLL = 3


class UpgradeError(RuntimeError):
    """The upgrade or its migration did not complete."""


# --- what is staged, what is installed ---------------------------------


def deb_field(path, field, run=subprocess.run):
    out = run(["dpkg-deb", "-f", path, field], capture_output=True, text=True, check=True)
    return out.stdout.strip()


def staged(stage_dir=STAGE_DIR, field=deb_field):
    """(package, version, filename) for each staged deb, the app last."""
    debs = []
    for name in sorted(os.listdir(stage_dir)) if os.path.isdir(stage_dir) else ():
        if name.endswith(".deb"):
            path = os.path.join(stage_dir, name)
            debs.append((field(path, "Package"), field(path, "Version"), name))
    if not any(package == APP_PACKAGE for package, _, _ in debs):
        raise UpgradeError(f"no {APP_PACKAGE} deb staged in {stage_dir}")
    return sorted(debs, key=lambda deb: deb[0] == APP_PACKAGE)


def installed_version(package=APP_PACKAGE, run=subprocess.run):
    out = run(
        ["dpkg-query", "-W", "-f", "${Version}", package],
        capture_output=True,
        text=True,
        check=False,
    )
    return out.stdout.strip() if out.returncode == 0 else ""


def upstream(version):
    """10.6.109 from the dpkg version 10.6.109-36013-1."""
    return version.split("-", 1)[0]


# --- installing --------------------------------------------------------


def serve(directory):
    """A loopback HTTP server over `directory`. Returns (server, base_url)."""
    handler = functools.partial(_QuietHandler, directory=directory)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - the base class's name
        """The installer's requests are not worth a line each in docker logs."""


def install(debs, base_url, run=subprocess.call):
    for package, version, name in debs:
        print(f"==> installing {package} {version}", flush=True)
        rc = run(["uos", "runnable", "install", package, "--direct-url", f"{base_url}/{name}"])
        if rc != 0:
            raise UpgradeError(f"uos runnable install {package} exited {rc}")


# --- waiting for the migration -----------------------------------------


def read(path):
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return ""


def migrated(target, read=read, status=lambda: http.json_request(STATUS_URL)):
    """True once the migrator has stamped `target` and that app is serving."""
    if read(MIGRATOR_VERSION) != target:
        return False
    meta = status().json().get("meta") or {}
    return meta.get("server_version") == target and bool(meta.get("server_running"))


def wait_migrated(target, timeout=DEFAULT_TIMEOUT, check=migrated, clock=time.monotonic):
    deadline = clock() + timeout
    while not check(target):
        if clock() > deadline:
            raise UpgradeError(
                f"Network {target} had not finished migrating after {timeout}s; see {MIGRATION_LOG}"
            )
        time.sleep(POLL)


def id_mapping(run=subprocess.run):
    out = run(
        [
            "runuser",
            "-u",
            "postgres",
            "--",
            "psql",
            "-p",
            PG_PORT,
            "-d",
            PG_DATABASE,
            "-AtX",
            "-c",
            MAPPING_QUERY,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0:
        raise UpgradeError(f"reading config.id_mapping failed: {out.stderr.strip()[:300]}")
    return json.loads(out.stdout or "[]")


def write_json(path, value):
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        json.dump(value, handle, indent=1)
        handle.write("\n")
    os.replace(tmp, path)


# --- the command -------------------------------------------------------


def finish(from_version, target, started):
    mapping = id_mapping()
    write_json(MAPPING_FILE, mapping)
    result = {
        "from": from_version,
        "to": installed_version(),
        "seconds": round(time.monotonic() - started, 1),
        "id_mappings": len(mapping),
    }
    write_json(RESULT_FILE, result)
    print(f"==> Network {target} migrated: {json.dumps(result)}", flush=True)
    return result


def upgrade(timeout=DEFAULT_TIMEOUT):
    debs = staged()
    app_version = debs[-1][1]
    target = upstream(app_version)
    current = installed_version()
    started = time.monotonic()
    if current != app_version:
        server, base_url = serve(STAGE_DIR)
        try:
            install(debs, base_url)
        finally:
            server.shutdown()
    wait_migrated(target, timeout)
    return finish(current, target, started)


def wait(timeout=DEFAULT_TIMEOUT):
    current = installed_version()
    started = time.monotonic()
    wait_migrated(upstream(current), timeout)
    return finish(current, upstream(current), started)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    command = argv[0] if argv else "upgrade"
    if command not in ("upgrade", "wait"):
        print("usage: python3 -m unifi_runtime.upgrade [upgrade|wait]", file=sys.stderr)
        return 2
    try:
        (upgrade if command == "upgrade" else wait)()
    except UpgradeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
