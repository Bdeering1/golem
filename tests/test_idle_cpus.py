import os
from datetime import UTC, datetime

from golem import file_changes, idle_cpus, ledger
from tests import support


def test_idle_cpus_are_saved_once_a_window_reaches_thirty_seconds(monkeypatch):
    window_start = support.tick_reading(
        0.0, idle_ticks=1000, busy_ticks=idle_cpus.TICK_MODULUS - 50
    )
    readings = iter(
        [
            support.tick_reading(29.0, idle_ticks=1020, busy_ticks=10),
            support.tick_reading(30.0, idle_ticks=1025, busy_ticks=25),
        ]
    )
    monkeypatch.setattr(idle_cpus, "read_cpu_ticks", lambda: next(readings))
    monkeypatch.setattr(os, "cpu_count", lambda: 8)

    assert idle_cpus.measure_idle_cpus(window_start) == window_start
    assert idle_cpus.recent_idle_cpu_count(datetime.now(UTC)) is None

    window_end = idle_cpus.measure_idle_cpus(window_start)

    assert window_end is not None
    assert window_end.read_at == 30.0
    assert idle_cpus.recent_idle_cpu_count(datetime.now(UTC)) == 2.0


def test_saving_idle_cpus_does_not_wake_the_launch_agent():
    idle_cpus.save_idle_cpu_count(8.0, datetime.now(UTC))
    with file_changes.directory_changes(ledger.state_directory()) as state_changes:
        idle_cpus.save_idle_cpu_count(1.0, datetime.now(UTC))

        assert state_changes.control(None, 1, 0) == []
