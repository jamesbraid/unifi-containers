"""The interface label every Dockerfile stamps, held to testing.interface() and the schema.

Docker replaces a label by key instead of merging it, so a variant that forgot
its own label would silently publish its parent's, claiming too little, or a
parent's extra field would leak into a variant without it. Each Dockerfile is
therefore checked against its own variant.
"""

import importlib.util
import json
import re
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from unifi_containers import testing
from unifi_runtime.healthcheck import PROBES

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "schemas" / "interface.schema.json"

#: variant -> (its Dockerfile, the variant its Dockerfile is built FROM).
DOCKERFILES = {
    "uos": ("unifi-os/Dockerfile", None),
    "uos-sim": ("unifi-os/sim/Dockerfile", "uos"),
    "uos-seeded": ("unifi-os/seeded/Dockerfile", "uos"),
    "uos-upgrade": ("unifi-os/upgrade/Dockerfile", "uos-seeded"),
    "uos-migrated": ("unifi-os/migrated/Dockerfile", "uos-seeded"),
    "network": ("network/Dockerfile", None),
    "network-sim": ("network/sim/Dockerfile", "network"),
    "network-seeded": ("network/seeded/Dockerfile", "network"),
}


def dockerfile(variant):
    return (ROOT / DOCKERFILES[variant][0]).read_text()


def stamped_label(variant):
    found = re.findall(rf"{re.escape(testing.INTERFACE_LABEL)}='([^']*)'", dockerfile(variant))
    assert len(found) == 1, f"{DOCKERFILES[variant][0]} stamps {len(found)} interface labels"
    return json.loads(found[0])


def readyz_probe(variant):
    """The READYZ_PROBE the image runs: its own ENV, or its parent's."""
    match = re.search(r"\bREADYZ_PROBE=([\w-]+)", dockerfile(variant))
    if match:
        return match.group(1)
    parent = DOCKERFILES[variant][1]
    assert parent, f"{DOCKERFILES[variant][0]} sets no READYZ_PROBE and has no parent"
    return readyz_probe(parent)


def schema():
    loaded = json.loads(SCHEMA.read_text())
    Draft202012Validator.check_schema(loaded)
    return loaded


def test_every_variant_has_a_dockerfile():
    assert set(DOCKERFILES) == set(testing.VARIANT_PROBES)


@pytest.mark.parametrize("variant", sorted(DOCKERFILES))
def test_the_dockerfile_label_is_the_variants_interface(variant):
    assert stamped_label(variant) == testing.interface(variant)


@pytest.mark.parametrize("variant", sorted(DOCKERFILES))
def test_the_label_matches_the_published_schema(variant):
    Draft202012Validator(schema()).validate(testing.interface(variant))


@pytest.mark.parametrize("variant", sorted(DOCKERFILES))
def test_the_readiness_claim_follows_the_probe_the_image_runs(variant):
    probe = readyz_probe(variant)
    assert probe == testing.VARIANT_PROBES[variant]
    assert probe in PROBES
    assert testing.interface(variant)["readiness"]["latched"] == (probe in testing.LATCHED_PROBES)


def test_only_marker_gated_probes_are_called_latched():
    # The base probes ask the app each time, so calling them latched would
    # promise a 200 that a stopped app takes back.
    assert testing.LATCHED_PROBES <= set(PROBES)
    assert not {"uos", "network"} & testing.LATCHED_PROBES


def test_the_schema_describes_every_field_any_label_carries():
    # The schema lets readers ignore unknown keys, so an undocumented field
    # would pass validation. Hold the key sets together instead.
    carried = set().union(*(testing.interface(v) for v in DOCKERFILES))
    assert set(schema()["properties"]) == carried


def test_only_seeded_variants_claim_credentials():
    claiming = {v for v in DOCKERFILES if "credentials" in testing.interface(v)}
    assert claiming == {"uos-seeded", "uos-upgrade", "uos-migrated", "network-seeded"}
    assert testing.interface("network-seeded")["credentials"]["password"] == (
        testing.NETWORK_SEEDED_PASSWORD
    )


def test_the_api_key_file_is_the_one_the_seed_writes():
    assert testing.interface("uos-seeded")["api_key_file"] == testing.UOS_API_KEY_FILE
    assert "api_key_file" not in testing.interface("network-seeded")


def test_the_upgrade_command_names_a_shipped_module():
    command = testing.interface("uos-upgrade")["upgrade"]["command"]
    assert command[:2] == ["python3", "-m"]
    assert importlib.util.find_spec(command[2]) is not None
    assert "upgrade" not in testing.interface("uos-migrated")


def test_the_schema_rejects_a_label_missing_readiness():
    label = testing.interface("uos")
    del label["readiness"]
    assert not Draft202012Validator(schema()).is_valid(label)
