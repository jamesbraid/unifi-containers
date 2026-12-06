"""make-migrated's plan, without booting anything."""

import io
import json
import tarfile
from pathlib import Path

import pytest

from unifi_containers import make_migrated, testing

ROOT = Path(__file__).resolve().parents[2]


def test_the_fixture_is_seeded_reported_upgraded_reported_and_compared_in_that_order():
    commands = [" ".join(argv[2:]) for argv in make_migrated.steps(zbf=False)]
    assert commands == [
        "unifi_runtime.fixture seed",
        "unifi_runtime.fixture report before",
        "unifi_runtime.upgrade",
        "unifi_runtime.fixture report after",
        "unifi_runtime.fixture compare",
    ]


def test_the_zone_based_flavour_only_changes_the_seed():
    plain, zbf = make_migrated.steps(zbf=False), make_migrated.steps(zbf=True)
    assert zbf[0][-1] == "--zbf"
    assert zbf[1:] == plain[1:]


def test_it_boots_under_the_contract_the_images_publish():
    contract = testing.runtime_contract()
    kwargs = make_migrated.run_kwargs(contract)
    assert kwargs["cap_add"] == list(testing.UOS_CAPS)
    assert kwargs["security_opt"] == list(testing.UOS_SECURITY_OPT)
    assert kwargs["cap_drop"] == ["ALL"] and kwargs["cgroupns"] == "host"


def test_with_devices_each_report_waits_for_the_fleet():
    commands = [" ".join(argv[2:]) for argv in make_migrated.steps(zbf=False, devices=3)]
    assert commands == [
        "unifi_runtime.fixture adopt 3",
        "unifi_runtime.fixture seed",
        "unifi_runtime.fixture report before",
        "unifi_runtime.upgrade",
        "unifi_runtime.fixture wait-devices 3",
        "unifi_runtime.fixture report after",
        "unifi_runtime.fixture compare",
    ]


def test_the_emulator_only_informs_and_the_fixture_adopts():
    args = make_migrated.emulator_args("console")
    assert args[args.index("-inform") + 1] == "http://console:8080/inform"
    assert args[args.index("-models") + 1] == "U7PRO,USM8P,UXGENT"
    assert "-adopt" not in args


def test_the_emulator_saves_each_devices_state():
    args = make_migrated.emulator_args("console")
    assert args[args.index("-state-dir") + 1] == make_migrated.EMU_STATE_DIR


def test_the_fleet_macs_are_the_emulators_and_the_herder_accepts_them():
    devices = make_migrated.fleet()
    assert [model for model, _ in devices] == list(make_migrated.DEVICE_MODELS)
    # unifi-emu: the device at index i gets the base plus i + 1.
    assert [mac for _, mac in devices] == [
        "02:27:22:e0:00:01",
        "02:27:22:e0:00:02",
        "02:27:22:e0:00:03",
    ]
    for _, mac in devices:
        first = int(mac.split(":")[0], 16)
        # unifi-emu-herder takes only locally administered unicast MACs.
        assert first & 0b10 and not first & 0b01


def test_the_fleet_carries_over_a_byte_boundary():
    assert make_migrated.fleet(("U7PRO",), base="02:00:00:00:00:ff") == [
        ("U7PRO", "02:00:00:00:01:00")
    ]


ADOPTED = {"authkey": "0" * 31 + "1", "cfgversion": "abc", "adopted": True}


def saved(devices=None, **overrides):
    devices = make_migrated.fleet() if devices is None else devices
    state = dict(ADOPTED, **overrides)
    return {make_migrated.state_file(mac): json.dumps(state).encode() for _, mac in devices}


def report(key=None):
    docs = [{"mac": mac, **({"x_authkey": key} if key else {})} for _, mac in make_migrated.fleet()]
    return {"device": docs}


def test_the_request_resumes_every_device_by_mac():
    request, _ = make_migrated.capture(saved(), report(), report())
    assert request["version"] == 1
    assert [(d["model"], d["mac"]) for d in request["devices"]] == make_migrated.fleet()
    assert all(d["state"] == ADOPTED for d in request["devices"])


def test_a_device_without_state_fails_the_build():
    states = saved()
    states.pop(make_migrated.state_file(make_migrated.fleet()[1][1]))
    with pytest.raises(make_migrated.CaptureError, match="USM8P .* saved no state"):
        make_migrated.capture(states, report(), report())


@pytest.mark.parametrize(
    "overrides",
    [{"adopted": False}, {"authkey": make_migrated.DEFAULT_AUTHKEY}, {"authkey": ""}],
    ids=["not-adopted", "default-key", "no-key"],
)
def test_a_state_that_cannot_resume_an_adoption_fails_the_build(overrides):
    with pytest.raises(make_migrated.CaptureError, match="not adopted"):
        make_migrated.capture(saved(**overrides), report(), report())


def test_a_key_the_upgraded_console_does_not_hold_fails_the_build():
    with pytest.raises(make_migrated.CaptureError, match="does not hold"):
        make_migrated.capture(saved(), report(), report(key="f" * 32))


def test_the_check_says_whether_the_upgrade_changed_the_key():
    _, kept = make_migrated.capture(saved(), report(ADOPTED["authkey"]), report(ADOPTED["authkey"]))
    assert all("matches the console's, unchanged by the upgrade" in note for note in kept)
    _, changed = make_migrated.capture(saved(), report("e" * 32), report(ADOPTED["authkey"]))
    assert all("changed by the upgrade" in note for note in changed)


def test_a_console_that_hides_the_key_is_said_not_checked():
    _, notes = make_migrated.capture(saved(), report(), None)
    assert len(notes) == 3
    assert all("reports no x_authkey" in note for note in notes)


def archive(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        directory = tarfile.TarInfo("state")
        directory.type = tarfile.DIRTYPE
        tar.addfile(directory)
        for name, raw in files.items():
            info = tarfile.TarInfo(f"state/{name}")
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    return buffer.getvalue()


def test_only_whole_state_files_are_read_back():
    files = {
        "022722e00001.json": b"{}",
        ".022722e00001.json.123": b"{",  # unifi-emu's temporary, mid-rename
        "notes.txt": b"",
    }
    assert make_migrated.read_states(archive(files)) == {"022722e00001.json": b"{}"}


def test_the_devices_directory_is_replaced_not_merged(tmp_path):
    directory = tmp_path / "devices"
    directory.mkdir()
    (directory / "stale.json").write_text("{}")
    states = saved()
    request, _ = make_migrated.capture(states, None, None)
    make_migrated.write_devices(directory, states, request)
    names = sorted(p.name for p in directory.iterdir())
    assert names == sorted([*states, "request.json"])
    assert json.loads((directory / "request.json").read_text()) == request
    # Each state file is the emulator's own bytes, so -state-dir reads it as written.
    for name, raw in states.items():
        assert (directory / name).read_bytes() == raw


def test_without_a_fleet_the_directory_is_empty(tmp_path):
    make_migrated.write_devices(tmp_path / "devices")
    assert list((tmp_path / "devices").iterdir()) == []


def test_the_image_carries_the_devices_where_the_interface_label_says():
    dockerfile = (ROOT / "unifi-os" / "migrated" / "Dockerfile").read_text()
    assert f"COPY devices/ {testing.DEVICE_STATE_PATH}/" in dockerfile
    devices = testing.interface("uos-migrated")["emulated_devices"]
    assert devices["state_dir"] == testing.DEVICE_STATE_PATH
    assert devices["herder_request"] == f"{testing.DEVICE_STATE_PATH}/request.json"
    assert not testing.DEVICE_STATE_PATH.startswith(testing.runtime_contract()["data_volume"])
