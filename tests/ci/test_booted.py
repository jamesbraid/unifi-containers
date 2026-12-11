"""testing.booted() dumps boot diagnostics whichever way the health wait fails."""

import pytest

from unifi_containers import testing


class _NeverHealthy:
    """A container whose start fails the way testcontainers' health wait does."""

    def __init__(self, error):
        self.error = error

    def waiting_for(self, strategy):
        return self

    def __enter__(self):
        raise self.error

    def __exit__(self, *exc):
        return False


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("Container health check reported unhealthy"),
        TimeoutError("Container health check did not report healthy within 900.0 seconds"),
    ],
    ids=["unhealthy", "timed-out"],
)
def test_a_failed_health_wait_dumps_diagnostics(monkeypatch, error):
    dumped = []
    monkeypatch.setattr(testing, "dump_boot_diagnostics", dumped.append)
    container = _NeverHealthy(error)
    with pytest.raises(type(error)):
        with testing.booted(container, timeout=1):
            pass
    assert dumped == [container]
