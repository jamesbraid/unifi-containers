"""make-migrated's plan, without booting anything."""

from unifi_containers import make_migrated, testing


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
        "unifi_runtime.fixture wait-devices 3",
        "unifi_runtime.fixture seed",
        "unifi_runtime.fixture report before",
        "unifi_runtime.upgrade",
        "unifi_runtime.fixture wait-devices 3",
        "unifi_runtime.fixture report after",
        "unifi_runtime.fixture compare",
    ]


def test_the_emulator_informs_and_adopts_over_the_consoles_own_ports():
    args = make_migrated.emulator_args("console")
    assert args[args.index("-inform") + 1] == "http://console:8080/inform"
    assert args[args.index("-adopt-url") + 1] == "https://console:443"
    assert args[args.index("-models") + 1] == "U7PRO,USM8P,UXGENT"
