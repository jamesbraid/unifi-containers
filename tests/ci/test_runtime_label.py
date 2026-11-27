"""The runtime-contract label the UOS Dockerfile stamps, held to the harness's own copy.

Other harnesses read the label instead of copying the cap list, so a label that
drifted from what our own tests apply would hand them a contract nobody boots.
"""

import json
import re
from pathlib import Path

from unifi_containers import testing

DOCKERFILE = Path(__file__).resolve().parents[2] / "unifi-os" / "Dockerfile"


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
