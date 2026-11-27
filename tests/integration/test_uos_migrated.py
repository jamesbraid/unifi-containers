"""The migrated variants: a fixture site already upgraded, served after one boot.

The upgrade itself was proven when the image was built (make-migrated fails on
any step). This checks what ships: the volume restores into a working console,
the report it carries is clean, and the live ids are the ones it records.
"""

import json

import docker
import pytest

from unifi_containers import testing

_IMAGES = [
    (image, flavour)
    for image, flavour in (
        (testing.UOS_MIGRATED_IMAGE, "default"),
        (testing.UOS_MIGRATED_ZBF_IMAGE, "zbf"),
    )
    if image
]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.timeout(1200),
    pytest.mark.skipif(not _IMAGES, reason="no migrated image under test"),
]

NETWORKCONF = "https://127.0.0.1/proxy/network/api/s/default/rest/networkconf"


@pytest.fixture(scope="module", params=_IMAGES or [None], ids=[f for _, f in _IMAGES] or ["none"])
def migrated(request):
    image, flavour = request.param
    container = testing.uos_container(image)
    with testing.booted(container, testing.UOS_STARTUP_TIMEOUT) as running:
        yield running, image, flavour


def report(container):
    return json.loads(testing.read_file(container, "/unifi/fixture-report.json") or "{}")


def test_the_image_says_which_fixture_it_carries(migrated):
    container, image, flavour = migrated
    assert docker.from_env().images.get(image).labels[testing.FIXTURE_LABEL] == flavour
    assert report(container)["seeded"]["flavour"] == flavour


def test_every_seeded_object_was_mapped_to_the_id_it_now_has(migrated):
    container, _, _ = migrated
    result = report(container)
    assert result["objects"], "the fixture report lists no objects"
    assert result["unmapped"] == []
    assert result["mismatched"] == []


def test_the_restored_console_serves_the_reported_ids(migrated):
    container, _, _ = migrated
    key = (testing.read_file(container, testing.UOS_API_KEY_FILE) or "").strip()
    body = testing.exec_in(container, ["curl", "-ks", "-H", f"X-API-KEY: {key}", NETWORKCONF])
    live = {n["name"]: n["_id"] for n in json.loads(body)["data"]}
    reported = {
        o["name"]: o["after"]
        for o in report(container)["objects"]
        if o["collection"] == "networkconf"
    }
    assert reported and all(live.get(name) == uuid for name, uuid in reported.items())


def test_the_zone_based_flavour_kept_its_custom_zone(migrated):
    container, _, flavour = migrated
    names = {o["name"] for o in report(container)["objects"] if o["collection"] == "firewall_zone"}
    assert ("fx-zone" in names) == (flavour == "zbf")
