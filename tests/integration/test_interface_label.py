"""Each built image publishes its own variant's interface label, not its parent's.

tests/ci checks the Dockerfiles. This checks what the build produced, since a
variant inherits every label its Dockerfile does not restate. It reads labels
only, so it boots nothing, and it checks only images the lane has built
locally: a published image from before the label has nothing to check.
"""

import json

import docker
import pytest

from unifi_containers import testing

pytestmark = [pytest.mark.integration, pytest.mark.timeout(60)]

IMAGES = {
    "uos": testing.UOS_IMAGE,
    "uos-sim": testing.UOS_SIM_IMAGE,
    "uos-seeded": testing.UOS_SEEDED_IMAGE,
    "uos-upgrade": testing.UOS_UPGRADE_IMAGE,
    "uos-migrated": testing.UOS_MIGRATED_IMAGE,
    "uos-migrated-zbf": testing.UOS_MIGRATED_ZBF_IMAGE,
    "network": testing.NETWORK_IMAGE,
    "network-sim": testing.NETWORK_SIM_IMAGE,
    "network-seeded": testing.NETWORK_SEEDED_IMAGE,
}


@pytest.mark.parametrize("name", sorted(IMAGES))
def test_the_image_carries_its_variants_interface(name):
    image = IMAGES[name]
    if not image:
        pytest.skip("no such variant in the lane under test")
    try:
        labels = docker.from_env().images.get(image).labels or {}
    except docker.errors.ImageNotFound:
        pytest.skip(f"{image} is not built locally")
    if testing.INTERFACE_LABEL not in labels:
        pytest.skip(f"{image} predates the interface label")
    variant = name.removesuffix("-zbf")
    assert json.loads(labels[testing.INTERFACE_LABEL]) == testing.interface(variant)
