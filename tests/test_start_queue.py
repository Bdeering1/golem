import os
import time
from datetime import UTC, datetime, timedelta

import pytest

from golem import executor, launch_agent, ledger, locks, spawn, start_queue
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


def write_due_task(ledger_path, *, is_other_running: bool) -> None:
    tasks = {support.TASK_ID: support.task_record(ledger.STATUS_SCHEDULED)}
    if is_other_running:
        tasks[RUNNING_ID] = support.task_record(ledger.STATUS_RUNNING, task_id=RUNNING_ID)
    support.write_tasks(ledger_path, tasks)


@pytest.mark.usefixtures("running_task_lock")
@pytest.mark.parametrize(
    ("pressure", "load_average", "expected_hold"),
    [
        ("2", "0.00", ledger.RESOURCE_HOLD_MEMORY),
        ("4", "9.00", ledger.RESOURCE_HOLD_MEMORY),
        ("1", "8.00", ledger.RESOURCE_HOLD_CPU),
        ("1", "7.99", None),
        ("unreadable", "unreadable", None),
    ],
)
def test_agent_holds_due_task_while_another_runs_under_load(
    ledger_path, started_task_ids, monkeypatch, pressure, load_average, expected_hold
):
    monkeypatch.setenv("GOLEM_MEMORY_PRESSURE", pressure)
    monkeypatch.setenv("GOLEM_LOAD_AVERAGE", load_average)
    write_due_task(ledger_path, is_other_running=True)

    launch_agent.run_launch_agent_pass()

    assert started_task_ids == ([] if expected_hold else [support.TASK_ID])
    assert support.read_task(ledger_path).get("resource_hold") == expected_hold

    monkeypatch.setenv("GOLEM_MEMORY_PRESSURE", "1")
    monkeypatch.setenv("GOLEM_LOAD_AVERAGE", "0.00")
    start_queue.record_start()
    launch_agent.run_launch_agent_pass()

    assert "resource_hold" not in support.read_task(ledger_path)


def test_agent_starts_due_task_under_load_when_nothing_runs(
    ledger_path, started_task_ids, monkeypatch
):
    monkeypatch.setenv("GOLEM_MEMORY_PRESSURE", "4")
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


@pytest.mark.usefixtures("running_task_lock")
@pytest.mark.parametrize(
    ("other_task", "pressure"),
    [
        (
            support.task_record(ledger.STATUS_SCHEDULED, task_id=EARLIER_ID, due_at=minutes_ago(1)),
            "1",
        ),
        (support.task_record(ledger.STATUS_RUNNING, task_id=RUNNING_ID), "2"),
    ],
    ids=["became-due-earlier", "memory-pressure"],
)
def test_next_chain_step_is_held_in_parent_executor(ledger_path, monkeypatch, other_task, pressure):
    monkeypatch.setenv("GOLEM_MEMORY_PRESSURE", pressure)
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
    assert support.read_task(ledger_path, support.CHILD_ID)["status"] == ledger.STATUS_WAITING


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


@pytest.mark.usefixtures("running_task_lock")
def test_held_chain_step_records_resource_hold(ledger_path, monkeypatch):
    monkeypatch.setenv("GOLEM_MEMORY_PRESSURE", "2")
    support.write_tasks(
        ledger_path,
        {
            support.PARENT_ID: support.task_record(ledger.STATUS_FINISHED),
            support.CHILD_ID: support.task_record(
                ledger.STATUS_WAITING, task_id=support.CHILD_ID, after=support.PARENT_ID
            ),
            RUNNING_ID: support.task_record(ledger.STATUS_RUNNING, task_id=RUNNING_ID),
        },
    )

    launch_agent.run_launch_agent_pass()

    held_step = support.read_task(ledger_path, support.CHILD_ID)
    assert held_step.get("resource_hold") == ledger.RESOURCE_HOLD_MEMORY
