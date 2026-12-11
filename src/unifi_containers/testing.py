"""Support for the container integration tests: runtime contract, image pins, boot helper.

In the package rather than under tests/ so the contract is importable: ubitofu
carries a byte-for-byte fork of the capability list below.

On a daemon whose socket is not at /var/run/docker.sock — colima, lima, rootless
podman — testcontainers' reaper cannot bind-mount it and every boot fails at start.
Set `TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE=/var/run/docker.sock`.
"""

from __future__ import annotations

import datetime
import io
import os
import re
import sys
import tarfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import docker as docker_sdk
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import HealthcheckWaitStrategy

from unifi_runtime import env, fixture, readyz, upgrade
from unifi_runtime.seed import network_wizard

# --- the UniFi OS runtime contract ------------------------------------

#: systemd is PID 1 in the UOS images and will not boot without every one of
#: these. A missing capability shows up as unrelated misbehaviour, not a failed start.
#:
#: SETPCAP is for UniFi OS 6's systemd 257: without it the unit executor cannot
#: switch user (dbus exits 217/USER, logind and journald 218/CAPABILITIES) and
#: unifi-core never starts. UniFi OS 5 boots with or without it.
UOS_CAPS = (
    "SYS_ADMIN",
    "NET_ADMIN",
    "NET_RAW",
    "NET_BIND_SERVICE",
    "DAC_OVERRIDE",
    "DAC_READ_SEARCH",
    "FOWNER",
    "CHOWN",
    "SETUID",
    "SETGID",
    "KILL",
    "SYS_CHROOT",
    "SYS_PTRACE",
    "SYS_RESOURCE",
    "AUDIT_WRITE",
    "MKNOD",
    "SETPCAP",
)

#: systemd 257 runs its generators in a sandbox that first remounts / as
#: MS_SLAVE. Docker's default AppArmor profile denies mount, so PID 1 exits 255
#: before printing a line. This lifts the profile and nothing else: the
#: container stays unprivileged, and on a host without AppArmor it is a no-op.
UOS_SECURITY_OPT = ("apparmor=unconfined",)

#: mountpoint -> mount options, the way docker-py wants them.
UOS_TMPFS = {
    "/run": "exec",
    "/run/lock": "",
    "/tmp": "exec",
    "/var/lib/journal": "",
    "/var/opt/unifi/tmp": "size=64m",
}

CGROUPFS = "/sys/fs/cgroup"

#: Where the images publish this contract, so a harness in any language can
#: read it from the image it pulled instead of keeping its own copy.
RUNTIME_LABEL = "org.unifi-containers.runtime"


def runtime_contract() -> dict[str, Any]:
    """The contract as the runtime label carries it. Bump `schema` on a breaking change.

    schemas/runtime.schema.json publishes the same shape; tests/ci holds the two together.
    """
    return {
        "schema": 1,
        "cap_drop": ["ALL"],
        "cap_add": list(UOS_CAPS),
        "security_opt": list(UOS_SECURITY_OPT),
        "cgroupns": "host",
        "volumes": {CGROUPFS: {"bind": CGROUPFS, "mode": "rw"}},
        "tmpfs": dict(UOS_TMPFS),
        "data_volume": "/unifi",
        "stop_signal": "SIGRTMIN+3",
    }


# --- what each image offers a harness ----------------------------------

#: Where every image says what a harness may rely on once it is running:
#: readiness, credentials, and the files and commands its variant adds.
INTERFACE_LABEL = "org.unifi-containers.interface"

#: The readyz probe each image variant runs: its Dockerfile's READYZ_PROBE, or
#: the one it inherits (upgrade and migrated are built FROM a seeded image).
VARIANT_PROBES = {
    "uos": "uos",
    "uos-sim": "sim",
    "uos-seeded": "seeded",
    "uos-upgrade": "seeded",
    "uos-migrated": "seeded",
    "network": "network",
    "network-sim": "network-sim",
    "network-seeded": "network-seeded",
}

#: The probes healthcheck wraps in marker_gate. Once one passes it is a file
#: test in /tmp until the container restarts, so readyz stays 200 through
#: anything that happens inside the running container, an in-place upgrade
#: included. The base images' probes are live and follow the app down.
LATCHED_PROBES = frozenset({"sim", "seeded", "network-sim", "network-seeded"})

UOS_OWNER_VARIANTS = ("uos-seeded", "uos-upgrade", "uos-migrated")

#: The command that upgrades the upgrade variant in place, as `docker exec` takes it.
UPGRADE_COMMAND = ["python3", "-m", "unifi_runtime.upgrade"]

#: Where the migrated variant carries its emulated fleet's saved state. Outside
#: /unifi on purpose: anything there is copied into the consumer's data volume
#: on first run and would read as console state.
DEVICE_STATE_PATH = "/usr/local/share/unifi-containers/devices"
#: The same fleet as one unifi-emu-herder request, in that directory.
DEVICE_REQUEST_FILE = DEVICE_STATE_PATH + "/request.json"


def interface(variant: str) -> dict[str, Any]:
    """The interface label of one image variant. Bump `schema` on a breaking change.

    Docker replaces a label by key rather than merging it, so each variant's
    label is whole and claims only what that image has.
    schemas/interface.schema.json publishes the shape; tests/ci holds every
    Dockerfile's label to this.
    """
    probe = VARIANT_PROBES[variant]
    label: dict[str, Any] = {
        "schema": 1,
        "readiness": {
            "port": readyz.DEFAULT_PORT,
            "method": "GET",
            "path": readyz.PATH,
            "latched": probe in LATCHED_PROBES,
        },
    }
    if variant in UOS_OWNER_VARIANTS:
        label["credentials"] = {
            "api": "unifi-os",
            "username": env.SEED_DEFAULTS["UOS_ADMIN_USER"],
            "password": env.SEED_DEFAULTS["UOS_ADMIN_PASS"],
        }
        label["api_key_file"] = env.KEY_FILE
    if variant == "network-seeded":
        label["credentials"] = {
            "api": "network",
            "username": network_wizard.SEED_USER,
            "password": network_wizard.SEED_PASS,
        }
    if variant == "uos-upgrade":
        label["upgrade"] = {
            "command": list(UPGRADE_COMMAND),
            "result_file": upgrade.RESULT_FILE,
            "id_mapping_file": upgrade.MAPPING_FILE,
        }
    if variant == "uos-migrated":
        # The volume make-migrated snapshots after the upgrade ran on it.
        label["fixture"] = {
            "report_file": fixture.REPORT,
            "before_file": f"{fixture.OUT_DIR}/fixture-before.json",
            "after_file": f"{fixture.OUT_DIR}/fixture-after.json",
            "id_mapping_file": upgrade.MAPPING_FILE,
            "upgrade_result_file": upgrade.RESULT_FILE,
        }
        label["emulated_devices"] = {
            "state_dir": DEVICE_STATE_PATH,
            "herder_request": DEVICE_REQUEST_FILE,
        }
    return label


# --- image pins -------------------------------------------------------


def _pin(variable: str, default: str | None) -> str | None:
    """An image tag, overridable so a workflow can point a test at a just-built tag.

    `none` means the lane under test has no such variant — the RC lane has no
    sim, since Network 11 dropped simulation mode — and its tests drop out.
    """
    value = os.environ.get(variable) or default
    return None if value == "none" else value


NETWORK_IMAGE = _pin("UNIFI_TEST_NETWORK_IMAGE", "ghcr.io/jamesbraid/unifi-network:10.4.57")
NETWORK_SIM_IMAGE = _pin(
    "UNIFI_TEST_NETWORK_SIM_IMAGE", "ghcr.io/jamesbraid/unifi-network:10.4.57-sim"
)
NETWORK_SEEDED_IMAGE = _pin(
    "UNIFI_TEST_NETWORK_SEEDED_IMAGE", "ghcr.io/jamesbraid/unifi-network:10.4.57-seeded"
)
UOS_IMAGE = _pin("UNIFI_TEST_UOS_IMAGE", "ghcr.io/jamesbraid/unifi-os-server:5.1.21")
UOS_SIM_IMAGE = _pin("UNIFI_TEST_UOS_SIM_IMAGE", "ghcr.io/jamesbraid/unifi-os-server:5.1.21-sim")
UOS_SEEDED_IMAGE = _pin(
    "UNIFI_TEST_UOS_SEEDED_IMAGE", "ghcr.io/jamesbraid/unifi-os-server:5.1.21-seeded"
)
#: Only the RC lane builds these, so there is no default to fall back to.
UOS_UPGRADE_IMAGE = _pin("UNIFI_TEST_UOS_UPGRADE_IMAGE", None)
UOS_MIGRATED_IMAGE = _pin("UNIFI_TEST_UOS_MIGRATED_IMAGE", None)
UOS_MIGRATED_ZBF_IMAGE = _pin("UNIFI_TEST_UOS_MIGRATED_ZBF_IMAGE", None)

#: Which fixture flavour a migrated image carries.
FIXTURE_LABEL = "org.unifi-containers.fixture"

#: Where the upgrade variant says what it will upgrade to.
UPGRADE_LABEL = "org.unifi-containers.upgrade-network-version"

#: The UOS healthchecks allow a 10-minute start period, so the wait has to
#: outlast it. The network images answer within a couple of minutes.
UOS_STARTUP_TIMEOUT = 900
NETWORK_STARTUP_TIMEOUT = 300

#: The Network App's HTTPS listener, EXPOSEd by the network images.
NETWORK_HTTPS_PORT = 8443
#: Baked into the seeded image at build time by make-seed.
NETWORK_SEEDED_PASSWORD = network_wizard.SEED_PASS

#: The seeded UOS variant cannot choose the key's value — ULP mints it — so the
#: published path and the key's name are the contract. Both come from the shipped
#: package: an assertion against a second copy would pass while the image failed.
UOS_API_KEY_FILE = env.KEY_FILE
UOS_API_KEY_NAME = env.SEED_DEFAULTS["UOS_API_KEY_NAME"]

#: mongod logs to a file, not stdout, so a clean shutdown is only visible here.
MONGOD_LOG = "/usr/lib/unifi/logs/mongod.log"
MONGOD_SHUTDOWN_MARKER = "mongod shutdown complete"


# --- booting ----------------------------------------------------------


def daemon_reachable() -> bool:
    """Whether there is a docker daemon to talk to at all."""
    try:
        docker_sdk.from_env().ping()
    except Exception:
        return False
    return True


def uos_container(image: str, **run_kwargs: Any) -> DockerContainer:
    """An unstarted UOS container carrying the runtime contract. No published ports.

    Extra `run_kwargs` are further docker-py `run()` keywords; naming one the
    contract already sets is a TypeError rather than a silent override.
    """
    container = DockerContainer(image)
    container.with_volume_mapping(CGROUPFS, CGROUPFS, "rw")
    for path, options in UOS_TMPFS.items():
        container.with_tmpfs_mount(path, options)
    container.with_kwargs(
        cgroupns="host",
        cap_drop=["ALL"],
        cap_add=list(UOS_CAPS),
        security_opt=list(UOS_SECURITY_OPT),
        **run_kwargs,
    )
    return container


def network_container(image: str, *ports: int) -> DockerContainer:
    """An unstarted Network App container with `ports` published on random host ports."""
    container = DockerContainer(image)
    if ports:
        container.with_exposed_ports(*ports)
    return container


def dump_boot_diagnostics(container: DockerContainer) -> None:
    """Whatever the never-healthy container can still tell us, to stderr.

    A wait timeout used to surface as "unhealthy, Output: " and nothing else —
    the 5.1.37 regression sat undiagnosed for nine days behind exactly that.
    Best effort throughout: the container may be dead, or not a systemd image.
    """
    try:
        wrapped = container.get_wrapped_container()
    except Exception:
        print("boot diagnostics: container never materialized", file=sys.stderr)
        return
    print(f"boot diagnostics for {wrapped.image}:", file=sys.stderr)
    try:
        print(wrapped.logs(tail=40).decode(errors="replace"), file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - diagnostics never mask the real failure
        print(f"docker logs unavailable: {exc}", file=sys.stderr)
    for label, cmd in (
        ("failed units", ["systemctl", "--failed", "--no-legend"]),
        ("journal tail", ["journalctl", "-p", "warning", "-n", "30", "--no-pager"]),
        # The owner seed and the probe say, in their own words, which stage a
        # seeded console is stuck on and how long each phase took.
        (
            "owner seed",
            ["journalctl", "-u", "uos-seed-owner", "-o", "short-precise", "--no-pager"],
        ),
        (
            "probe verdict",
            ["sh", "-c", 'python3 -m unifi_runtime.healthcheck "$READYZ_PROBE"; echo rc=$?'],
        ),
    ):
        try:
            code, output = wrapped.exec_run(cmd)
            print(f"--- {label} (rc={code})", file=sys.stderr)
            print(output.decode(errors="replace").strip(), file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"--- {label}: exec failed: {exc}", file=sys.stderr)


@contextmanager
def booted(container: DockerContainer, timeout: int) -> Iterator[DockerContainer]:
    """Start `container`, wait for its own healthcheck, and always tear it down."""
    container.waiting_for(HealthcheckWaitStrategy().with_startup_timeout(timeout))
    try:
        with container as running:
            yield running
    except (RuntimeError, TimeoutError):
        # The wait strategy's verdict, not a test assertion: grab evidence
        # from the container before the context manager tears it down.
        # "unhealthy" raises RuntimeError; never getting there inside the
        # timeout raises the builtin TimeoutError, which is not one.
        dump_boot_diagnostics(container)
        raise


def _instant(stamp: str) -> datetime.datetime:
    """A Docker timestamp as an aware datetime. Docker writes nanoseconds; Python takes micro."""
    return datetime.datetime.fromisoformat(
        re.sub(r"(\.\d{6})\d+", r"\1", stamp.replace("Z", "+00:00"))
    )


def health_verdict(state: dict[str, Any]) -> str:
    """`healthy`, `unhealthy` or `pending`, counting only probes this boot ran.

    Docker carries health across a restart: a probe that was in flight while the
    container stopped fails, and its result lands on the new run, marking it
    `unhealthy` half a second after it started (FailingStreak 0, the log entry
    older than StartedAt). That says nothing about the new boot. UniFi OS 6's
    systemd shuts down slowly enough to make the overlap routine.
    """
    health = state.get("Health") or {}
    status = health.get("Status")
    if status == "healthy":
        return "healthy"
    if status != "unhealthy":
        return "pending"
    log = health.get("Log") or []
    if log and _instant(log[-1]["Start"]) < _instant(state["StartedAt"]):
        return "pending"
    return "unhealthy"


def wait_healthy(container: DockerContainer, timeout: int, poll: float = 2.0) -> None:
    """Wait for this boot's own healthcheck verdict. Raises on unhealthy or on timeout."""
    wrapped = container.get_wrapped_container()
    deadline = time.monotonic() + timeout
    while True:
        wrapped.reload()
        state = wrapped.attrs.get("State") or {}
        if state.get("Status") != "running":
            # An exited container keeps its last health record, which would
            # read as pending for the whole timeout.
            dump_boot_diagnostics(container)
            raise RuntimeError(
                f"container {state.get('Status')} (exit {state.get('ExitCode')}) after restart"
            )
        verdict = health_verdict(state)
        if verdict == "healthy":
            return
        if verdict == "unhealthy":
            dump_boot_diagnostics(container)
            raise RuntimeError("container reported unhealthy after restart")
        if time.monotonic() > deadline:
            dump_boot_diagnostics(container)
            raise TimeoutError(f"container not healthy {timeout}s after restart")
        time.sleep(poll)


def restart(container: DockerContainer, timeout: int) -> None:
    """Restart and wait for health. `timeout` is the health wait, not the stop grace."""
    container.get_wrapped_container().restart()
    wait_healthy(container, timeout)


def stop(container: DockerContainer) -> int:
    """`docker stop` the container and return its exit status, a smoke signal only."""
    wrapped = container.get_wrapped_container()
    wrapped.stop(timeout=10)
    wrapped.wait()
    wrapped.reload()
    return int((wrapped.attrs.get("State") or {}).get("ExitCode", -1))


# --- looking inside ---------------------------------------------------


def exec_in(container: DockerContainer, argv: list[str]) -> str:
    """Run a command inside a running container. Raises on a non-zero exit."""
    result = container.exec(argv)
    output = result.output.decode("utf-8", "replace")
    if result.exit_code != 0:
        raise RuntimeError(f"{' '.join(argv)} -> rc={result.exit_code}: {output[:500]}")
    return output


def read_file(container: DockerContainer, path: str) -> str | None:
    """A file's contents from inside a running container, or None when it is absent."""
    result = container.exec(["cat", path])
    if result.exit_code != 0:
        return None
    return result.output.decode("utf-8", "replace")


def archived_file(container: DockerContainer, path: str) -> str:
    """A file's contents copied out of the container — works when it is stopped."""
    stream, _ = container.get_wrapped_container().get_archive(path)
    with tarfile.open(fileobj=io.BytesIO(b"".join(stream))) as archive:
        member = archive.next()
        handle = archive.extractfile(member) if member else None
        if handle is None:
            raise RuntimeError(f"{path} is not a regular file in the container")
        return handle.read().decode("utf-8", "replace")


def http_status(container: DockerContainer, url: str, headers: dict[str, str] | None = None) -> str:
    """Status of an HTTP request from inside the container; curl's own failures give "000"."""
    argv = ["curl", "-ks", "--max-time", "15", "-o", "/dev/null", "-w", "%{http_code}"]
    for name, value in (headers or {}).items():
        argv += ["-H", f"{name}: {value}"]
    argv.append(url)
    return container.exec(argv).output.decode("utf-8", "replace").strip() or "000"
