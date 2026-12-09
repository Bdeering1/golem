import os
import time
from datetime import UTC, datetime, timedelta

import pytest

from golem import executor, launch_agent, ledger, locks, spawn, start_holds
from tests import support

RUNNING_ID = "run1"
EARLIER_ID = "ear1"


@pytest.fixture(autouse=True)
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


def test_agent_starts_due_task_under_load_when_nothing_runs(
    ledger_path, started_task_ids, monkeypatch
):
    monkeypatch.setenv("GOLEM_MEMORY_PRESSURE", "4")
    write_due_task(ledger_path, is_other_running=False)

    launch_agent.run_launch_agent_pass()

    assert started_task_ids == [support.TASK_ID]


def test_agent_starts_at_most_one_task_per_minute_while_another_runs(ledger_path, started_task_ids):
    write_due_task(ledger_path, is_other_running=True)
    start_holds.record_start()

    launch_agent.run_launch_agent_pass()
    assert started_task_ids == []
    assert "resource_hold" not in support.read_task(ledger_path)

    minute_ago = time.time() - start_holds.START_INTERVAL.total_seconds()
    os.utime(start_holds.last_start_path(), (minute_ago, minute_ago))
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


def test_next_chain_step_waits_behind_task_that_became_due_earlier(ledger_path):
    support.write_tasks(
        ledger_path,
        {
            support.PARENT_ID: support.task_record(ledger.STATUS_FINISHED),
            support.CHILD_ID: support.task_record(
                ledger.STATUS_WAITING, task_id=support.CHILD_ID, after=support.PARENT_ID
            ),
            EARLIER_ID: support.task_record(
                ledger.STATUS_SCHEDULED, task_id=EARLIER_ID, due_at=minutes_ago(1)
            ),
        },
    )
    parent = support.read_task(ledger_path, support.PARENT_ID)

    assert executor.claim_next_dependent(support.PARENT_ID, parent["session_id"]) is None
    assert support.read_task(ledger_path, support.CHILD_ID)["status"] == ledger.STATUS_WAITING


def test_held_chain_step_shows_resource_hold(ledger_path, capsys, monkeypatch):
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

    assert "waiting for memory" in support.list_output(capsys)
