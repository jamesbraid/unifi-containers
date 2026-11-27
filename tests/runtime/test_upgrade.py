"""The in-place Network upgrade: what it installs, in what order, and when it is done."""

import json
import subprocess

import pytest

from unifi_runtime import http, upgrade


def stage(tmp_path, *names):
    for name in names:
        (tmp_path / name).write_bytes(b"")
    return str(tmp_path)


def fields(table):
    """A deb_field stand-in reading (Package, Version) from the filename table."""
    return lambda path, field: table[path.rsplit("/", 1)[-1]][field == "Version"]


def test_dependencies_install_before_the_app(tmp_path):
    table = {
        "unifi_11.deb": ("unifi", "11.0.104-37279-1"),
        "zz-matter.deb": ("unifi-matter-controller", "1.0.2"),
    }
    debs = upgrade.staged(stage(tmp_path, *table), field=fields(table))
    assert [package for package, _, _ in debs] == ["unifi-matter-controller", "unifi"]
    assert debs[-1][1] == "11.0.104-37279-1"


def test_a_stage_without_the_app_is_an_error(tmp_path):
    table = {"matter.deb": ("unifi-matter-controller", "1.0.2")}
    with pytest.raises(upgrade.UpgradeError, match="no unifi deb"):
        upgrade.staged(stage(tmp_path, *table), field=fields(table))


def test_each_deb_installs_by_direct_url_through_the_products_updater():
    calls = []
    debs = [("unifi-matter-controller", "1.0.2", "m.deb"), ("unifi", "11.0.104-37279-1", "u.deb")]
    upgrade.install(debs, "http://127.0.0.1:1", run=lambda argv: calls.append(argv) or 0)
    assert calls == [
        [
            "uos",
            "runnable",
            "install",
            "unifi-matter-controller",
            "--direct-url",
            "http://127.0.0.1:1/m.deb",
        ],
        ["uos", "runnable", "install", "unifi", "--direct-url", "http://127.0.0.1:1/u.deb"],
    ]


def test_a_failed_install_stops_the_upgrade():
    with pytest.raises(upgrade.UpgradeError, match="exited 100"):
        upgrade.install([("unifi", "11", "u.deb")], "http://x", run=lambda argv: 100)


def test_upstream_strips_the_build_and_revision():
    assert upgrade.upstream("11.0.104-37279-1") == "11.0.104"


def status(version, running=True):
    body = json.dumps({"meta": {"server_version": version, "server_running": running}})
    return lambda: http.Response(200, body.encode())


def test_migrated_needs_the_migrators_stamp():
    # The new app answers /status before the stamp only if something else is
    # wrong; the stamp is the migrator's own word that it finished.
    assert not upgrade.migrated("11.0.104", read=lambda path: "", status=status("11.0.104"))


def test_migrated_needs_the_new_app_serving():
    assert not upgrade.migrated("11.0.104", read=lambda path: "11.0.104", status=status("10.6.109"))
    assert not upgrade.migrated(
        "11.0.104", read=lambda path: "11.0.104", status=status("11.0.104", running=False)
    )
    assert not upgrade.migrated(
        "11.0.104", read=lambda path: "11.0.104", status=lambda: http.Response(0)
    )


def test_migrated_once_stamped_and_serving():
    assert upgrade.migrated("11.0.104", read=lambda path: "11.0.104", status=status("11.0.104"))


def test_wait_gives_up_with_the_log_to_read(monkeypatch):
    monkeypatch.setattr(upgrade.time, "sleep", lambda seconds: None)
    ticks = iter(range(0, 10_000, 10))
    with pytest.raises(upgrade.UpgradeError, match="migration.log"):
        upgrade.wait_migrated(
            "11.0.104", timeout=30, check=lambda t: False, clock=lambda: next(ticks)
        )


def test_id_mapping_reads_the_migrators_table():
    seen = []

    def run(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(
            argv, 0, '[{"type":"wlanconf","source":"6b08","target":"c6c9"}]', ""
        )

    assert upgrade.id_mapping(run=run) == [{"type": "wlanconf", "source": "6b08", "target": "c6c9"}]
    assert seen[0][:4] == ["runuser", "-u", "postgres", "--"]
    assert "config.id_mapping" in seen[0][-1]


def test_unknown_command_is_a_usage_error():
    assert upgrade.main(["sideways"]) == 2
