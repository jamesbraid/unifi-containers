"""The runtime-contract label the UOS Dockerfile stamps, held to the harness's own copy.

Other harnesses read the label instead of copying the cap list, so a label that
drifted from what our own tests apply would hand them a contract nobody boots.
The published schema is the same contract for harnesses that validate rather
than import, so both copies are held to it too.
"""

import json
import re
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from unifi_containers import testing

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "unifi-os" / "Dockerfile"
SCHEMA = ROOT / "schemas" / "runtime.schema.json"


def schema():
    loaded = json.loads(SCHEMA.read_text())
    Draft202012Validator.check_schema(loaded)
    return loaded


def stamped_label():
    match = re.search(
        rf"{re.escape(testing.RUNTIME_LABEL)}='([^']*)'", DOCKERFILE.read_text(), re.MULTILINE
    )
    assert match, f"{testing.RUNTIME_LABEL} is not stamped in {DOCKERFILE}"
    return json.loads(match.group(1))


def test_the_dockerfile_label_is_the_harness_contract():
    assert stamped_label() == testing.runtime_contract()


def test_the_contract_is_unprivileged():
    contract = testing.runtime_contract()
    assert contract["cap_drop"] == ["ALL"]
    assert "privileged" not in contract
    assert "SYS_MODULE" not in contract["cap_add"]


@pytest.mark.parametrize(
    "label",
    [testing.runtime_contract, stamped_label],
    ids=["runtime_contract", "dockerfile"],
)
def test_the_label_matches_the_published_schema(label):
    Draft202012Validator(schema()).validate(label())


def test_the_schema_describes_every_field_the_label_carries():
    # The schema lets readers ignore unknown keys, so an undocumented field
    # would pass validation. Hold the two key sets together instead.
    described = schema()["properties"]
    assert set(described) == set(testing.runtime_contract())
    assert described["schema"]["const"] == testing.runtime_contract()["schema"]


def test_the_schema_rejects_a_label_missing_a_field():
    label = testing.runtime_contract()
    del label["cap_add"]
    assert not Draft202012Validator(schema()).is_valid(label)
