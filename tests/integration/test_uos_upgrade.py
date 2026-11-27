"""The upgrade variant: boot the old app, upgrade it in place, and see it migrated.

One boot and one upgrade serve the whole file. Skipped unless the lane under
test builds the variant (UNIFI_TEST_UOS_UPGRADE_IMAGE).
"""

import json

import docker
import pytest

from unifi_containers import testing

pytestmark = [
    pytest.mark.integration,
    pytest.mark.timeout(2400),
    pytest.mark.skipif(not testing.UOS_UPGRADE_IMAGE, reason="no upgrade image under test"),
]

SYSINFO = "https://127.0.0.1/proxy/network/api/s/default/stat/sysinfo"


def upstream(version):
    return version.split("-", 1)[0]


@pytest.fixture(scope="module")
def target():
    labels = docker.from_env().images.get(testing.UOS_UPGRADE_IMAGE).labels
    return labels[testing.UPGRADE_LABEL]


@pytest.fixture(scope="module")
def upgraded(target):
    container = testing.uos_container(testing.UOS_UPGRADE_IMAGE)
    with testing.booted(container, testing.UOS_STARTUP_TIMEOUT) as running:
        before = testing.exec_in(running, ["dpkg-query", "-W", "-f", "${Version}", "unifi"])
        assert before != target, "the upgrade image already runs the version it upgrades to"
        testing.exec_in(running, ["python3", "-m", "unifi_runtime.upgrade"])
        yield running, before


def test_the_staged_release_is_installed(upgraded, target):
    container, _ = upgraded
    assert testing.exec_in(container, ["dpkg-query", "-W", "-f", "${Version}", "unifi"]) == target


def test_the_migrator_stamped_the_new_version(upgraded, target):
    container, _ = upgraded
    stamp = testing.read_file(container, "/usr/lib/unifi/data/db_migrator/version")
    assert stamp is not None and stamp.strip() == upstream(target)


def test_the_result_names_both_ends(upgraded, target):
    container, before = upgraded
    result = json.loads(testing.read_file(container, "/unifi/upgrade.json") or "{}")
    assert (result["from"], result["to"]) == (before, target)


def test_the_id_mapping_rekeys_the_default_site(upgraded):
    container, _ = upgraded
    mapping = json.loads(testing.read_file(container, "/unifi/id-mapping.json") or "[]")
    sites = [row for row in mapping if row["type"] == "site"]
    assert sites, "the default site was not re-keyed"
    assert all(len(row["source"]) == 24 for row in sites)  # an ObjectId
    assert all(len(row["target"]) == 36 for row in sites)  # a UUID


def test_the_seeded_key_still_works_after_the_upgrade(upgraded, target):
    container, _ = upgraded
    key = (testing.read_file(container, testing.UOS_API_KEY_FILE) or "").strip()
    body = testing.exec_in(container, ["curl", "-ks", "-H", f"X-API-KEY: {key}", SYSINFO])
    assert json.loads(body)["data"][0]["version"] == upstream(target)
