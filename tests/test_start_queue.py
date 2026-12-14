import os
import time
from datetime import UTC, datetime, timedelta

import pytest

from golem import executor, file_changes, idle_cpus, launch_agent, ledger, locks, spawn, start_queue
from tests import support

RUNNING_ID = "run1"
EARLIER_ID = "ear1"


@pytest.fixture
def running_task_lock():
    run_lock_file = locks.acquire_run_lock(f"{RUNNING_ID}-session")
    assert run_lock_file is not None
    yield
    locks.release_run_lock(run_lock_file, f"{RUNNING_ID}-session")


@pytest.fixture
def started_task_ids(monkeypatch):
    task_ids: list[str] = []
    monkeypatch.setattr(
        spawn, "start_task_executor", lambda task_id, task, **_: task_ids.append(task_id)
    )
    return task_ids


def minutes_ago(minutes: int) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()


def save_idle_cpus(idle_cpu_count: float, *, age_seconds: int = 0) -> None:
    measured_at = datetime.now(UTC) - timedelta(seconds=age_seconds)
    ledger.save_json(
        idle_cpus.idle_cpus_path(),
        {"idle_cpus": idle_cpu_count, "measured_at": measured_at.isoformat()},
    )


def tick_reading(read_at: float, *, idle_ticks: int, busy_ticks: int) -> idle_cpus.TickReading:
    return idle_cpus.TickReading(read_at, (busy_ticks, 0, idle_ticks, 0))


def write_due_task(ledger_path, *, is_other_running: bool) -> None:
    tasks = {support.TASK_ID: support.task_record(ledger.STATUS_SCHEDULED)}
    if is_other_running:
        tasks[RUNNING_ID] = support.task_record(ledger.STATUS_RUNNING, task_id=RUNNING_ID)
    support.write_tasks(ledger_path, tasks)


@pytest.mark.usefixtures("running_task_lock")
@pytest.mark.parametrize(
    ("free_memory_percent", "idle_cpu_count", "expected_hold"),
    [
        ("14", 8.0, ledger.RESOURCE_HOLD_MEMORY),
        ("5", 0.5, ledger.RESOURCE_HOLD_MEMORY),
        ("15", 1.9, ledger.RESOURCE_HOLD_CPU),
        ("15", 2.0, None),
        ("unreadable", None, None),
    ],
)
def test_agent_holds_due_task_while_another_runs_under_load(
    ledger_path, started_task_ids, monkeypatch, free_memory_percent, idle_cpu_count, expected_hold
):
    monkeypatch.setenv("GOLEM_FREE_MEMORY_PERCENT", free_memory_percent)
    if idle_cpu_count is not None:
        save_idle_cpus(idle_cpu_count)
    write_due_task(ledger_path, is_other_running=True)

    launch_agent.run_launch_agent_pass()

    assert started_task_ids == ([] if expected_hold else [support.TASK_ID])
    assert support.read_task(ledger_path).get("resource_hold") == expected_hold

    monkeypatch.setenv("GOLEM_FREE_MEMORY_PERCENT", "50")
    save_idle_cpus(8.0)
    start_queue.record_start()
    launch_agent.run_launch_agent_pass()

    assert "resource_hold" not in support.read_task(ledger_path)


@pytest.mark.usefixtures("running_task_lock")
def test_agent_ignores_stale_idle_cpu_result(ledger_path, started_task_ids):
    save_idle_cpus(0.0, age_seconds=91)
    write_due_task(ledger_path, is_other_running=True)

    launch_agent.run_launch_agent_pass()

    assert started_task_ids == [support.TASK_ID]


def test_idle_cpus_are_saved_once_a_window_reaches_thirty_seconds(monkeypatch):
    window_start = tick_reading(0.0, idle_ticks=1000, busy_ticks=idle_cpus.TICK_MODULUS - 50)
    readings = iter(
        [
            tick_reading(29.0, idle_ticks=1020, busy_ticks=10),
            tick_reading(30.0, idle_ticks=1025, busy_ticks=25),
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
    save_idle_cpus(8.0)
    with file_changes.directory_changes(ledger.state_directory()) as state_changes:
        save_idle_cpus(1.0)

        assert state_changes.control(None, 1, 0) == []


def test_agent_starts_due_task_under_load_when_nothing_runs(
    ledger_path, started_task_ids, monkeypatch
):
    monkeypatch.setenv("GOLEM_FREE_MEMORY_PERCENT", "5")
    write_due_task(ledger_path, is_other_running=False)

    launch_agent.run_launch_agent_pass()

    assert started_task_ids == [support.TASK_ID]


@pytest.mark.usefixtures("running_task_lock")
def test_agent_starts_at_most_one_task_per_minute_while_another_runs(ledger_path, started_task_ids):
    write_due_task(ledger_path, is_other_running=True)
    start_queue.record_start()

    launch_agent.run_launch_agent_pass()
    assert started_task_ids == []
    assert "resource_hold" not in support.read_task(ledger_path)

    minute_ago = time.time() - start_queue.START_INTERVAL.total_seconds()
    os.utime(start_queue.last_start_path(), (minute_ago, minute_ago))
    launch_agent.run_launch_agent_pass()
    assert started_task_ids == [support.TASK_ID]


def test_agent_starts_earliest_due_task_first(ledger_path, started_task_ids):
    support.write_tasks(
        ledger_path,
        {
            support.TASK_ID: support.task_record(ledger.STATUS_SCHEDULED, due_at=minutes_ago(1)),
            EARLIER_ID: support.task_record(
                ledger.STATUS_SCHEDULED, task_id=EARLIER_ID, due_at=minutes_ago(2)
            ),
        },
    )

    launch_agent.run_launch_agent_pass()

    assert started_task_ids == [EARLIER_ID]


@pytest.mark.usefixtures("running_task_lock", "started_task_ids")
@pytest.mark.parametrize(
    ("other_task", "free_memory_percent", "expected_hold"),
    [
        (
            support.task_record(ledger.STATUS_SCHEDULED, task_id=EARLIER_ID, due_at=minutes_ago(1)),
            "50",
            None,
        ),
        (
            support.task_record(ledger.STATUS_RUNNING, task_id=RUNNING_ID),
            "14",
            ledger.RESOURCE_HOLD_MEMORY,
        ),
    ],
    ids=["became-due-earlier", "low-memory"],
)
def test_next_chain_step_is_held(
    ledger_path, monkeypatch, other_task, free_memory_percent, expected_hold
):
    monkeypatch.setenv("GOLEM_FREE_MEMORY_PERCENT", free_memory_percent)
    support.write_tasks(
        ledger_path,
        {
            support.PARENT_ID: support.task_record(ledger.STATUS_FINISHED),
            support.CHILD_ID: support.task_record(
                ledger.STATUS_WAITING, task_id=support.CHILD_ID, after=support.PARENT_ID
            ),
            "other": other_task,
        },
    )
    parent = support.read_task(ledger_path, support.PARENT_ID)

    assert executor.claim_next_dependent(support.PARENT_ID, parent["session_id"]) is None
    launch_agent.run_launch_agent_pass()

    held_step = support.read_task(ledger_path, support.CHILD_ID)
    assert held_step["status"] == ledger.STATUS_WAITING
    assert held_step.get("resource_hold") == expected_hold


def test_task_that_cannot_claim_its_directory_does_not_block_later_tasks(
    ledger_path, started_task_ids, tmp_path
):
    busy_directory = tmp_path / "busy"
    busy_directory.mkdir()
    support.write_tasks(
        ledger_path,
        {
            EARLIER_ID: support.task_record(
                ledger.STATUS_SCHEDULED,
                task_id=EARLIER_ID,
                cwd=str(busy_directory),
                due_at=minutes_ago(2),
            ),
            support.TASK_ID: support.task_record(ledger.STATUS_SCHEDULED, due_at=minutes_ago(1)),
        },
    )
    directory_lock_file = locks.acquire_lock(locks.directory_lock_path(str(busy_directory)))
    try:
        launch_agent.run_launch_agent_pass()
    finally:
        assert directory_lock_file is not None
        locks.release_lock(directory_lock_file)

    assert started_task_ids == [support.TASK_ID]
