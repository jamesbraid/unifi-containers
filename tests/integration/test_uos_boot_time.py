"""Every seeded UniFi OS variant reaches healthy inside its own health window.

Docker marks a container unhealthy once the HEALTHCHECK's start period has run
out and its retries have failed, and testcontainers stops waiting at that
verdict whatever its own budget. So a seed that grows slower than the start
period turns into "unhealthy" on a fast host, not just a slow one. Measured in
ubitofu run 2197: -rc-upgrade at 1267959 went unhealthy with "login stage: no
API key at /unifi/api-key yet".

This boots each variant under test, prints how long it took and how long each
seed phase took, and fails when healthy arrives with less than MARGIN of the
start period left, so creep shows up here before a consumer hits the cliff.
"""

import time

import docker
import pytest

from unifi_containers import testing

#: Headroom required between time-to-healthy and the image's start period.
MARGIN = 180

_IMAGES = [
    (image, name)
    for image, name in (
        (testing.UOS_SEEDED_IMAGE, "seeded"),
        (testing.UOS_UPGRADE_IMAGE, "upgrade"),
        (testing.UOS_MIGRATED_IMAGE, "migrated"),
        (testing.UOS_MIGRATED_ZBF_IMAGE, "migrated-zbf"),
    )
    if image
]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.timeout(2400),
    pytest.mark.skipif(not _IMAGES, reason="no seeded image under test"),
]


def start_period(image):
    """The HEALTHCHECK start period an image declares, in seconds."""
    health = docker.from_env().images.get(image).attrs["Config"].get("Healthcheck") or {}
    return int(health.get("StartPeriod", 0)) // 1_000_000_000


@pytest.mark.parametrize(
    "image,name", _IMAGES or [(None, "none")], ids=[n for _, n in _IMAGES] or ["none"]
)
def test_healthy_inside_the_health_window(image, name, capsys):
    container = testing.uos_container(image)
    started = time.monotonic()
    with testing.booted(container, testing.UOS_STARTUP_TIMEOUT) as running:
        took = round(time.monotonic() - started)
        phases = testing.exec_in(
            running, ["journalctl", "-u", "uos-seed-owner", "-o", "cat", "--no-pager"]
        )
    window = start_period(image)
    with capsys.disabled():
        print(f"\n{name}: healthy after {took}s (start period {window}s)")
        for line in phases.splitlines():
            if " at +" in line or "answered" in line:
                print(f"  {line.strip()}")
    assert window, f"{image} declares no HEALTHCHECK start period"
    assert took + MARGIN <= window, (
        f"{name} took {took}s to become healthy, leaving under {MARGIN}s of its {window}s "
        "start period: a slower host would go unhealthy"
    )
