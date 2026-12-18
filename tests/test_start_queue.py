import os
import time
from datetime import UTC, datetime, timedelta

import pytest

from golem import (
    executor,
    idle_cpus,
    launch_agent,
    ledger,
    locks,
    spawn,
    start_queue,
    t3_code,
    working_threads,
)
from tests import support

RUNNING_ID = "run1"
EARLIER_ID = "ear1"
REVIEW_ID = "rev1"
GIB = 2**30
ACTIVE_RUN = {"id": "run", "ordinal": 1, "status": "running", "startedAt": "2030-01-01T10:00:00Z"}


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
    idle_cpus.save_idle_cpu_count(
        idle_cpu_count, datetime.now(UTC) - timedelta(seconds=age_seconds)
    )


def write_due_task(ledger_path, *, is_other_running: bool, **other_tasks: ledger.Task) -> None:
    tasks = {support.TASK_ID: support.task_record(ledger.STATUS_SCHEDULED), **other_tasks}
    if is_other_running:
        tasks[RUNNING_ID] = support.task_record(ledger.STATUS_RUNNING, task_id=RUNNING_ID)
    support.write_tasks(ledger_path, tasks)


def review_task(**fields: object) -> ledger.Task:
    return support.task_record(
        ledger.STATUS_FINISHED,
        task_id=REVIEW_ID,
        finished_at=minutes_ago(1),
        t3_code_thread_id="thread",
        **fields,
    )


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
@pytest.mark.parametrize(
    ("config_text", "memory_size", "free_memory_percent", "idle_cpu_count", "expected_hold"),
    [
        pytest.param("max_running_tasks = 1", None, "50", 8.0, "slot", id="configured-cap"),
        pytest.param("max_running_tasks = 2", 4 * GIB, "50", 8.0, None, id="below-cap"),
        pytest.param("", 8 * GIB - 1, "50", 8.0, "slot", id="default-cap-rounds-down"),
        pytest.param("", 8 * GIB, "50", 8.0, None, id="default-cap"),
        pytest.param("", None, "50", 8.0, None, id="unreadable-memory-size"),
        pytest.param("max_running_tasks = 0", 4 * GIB, "50", 8.0, "slot", id="invalid-cap"),
        pytest.param("max_running_tasks = 1", None, "14", 8.0, "memory", id="memory-first"),
        pytest.param("max_running_tasks = 1", None, "50", 0.5, "slot", id="cap-before-cpu"),
    ],
)
def test_agent_holds_due_task_at_the_running_task_cap(
    ledger_path,
    started_task_ids,
    monkeypatch,
    config_text,
    memory_size,
    free_memory_percent,
    idle_cpu_count,
    expected_hold,
):
    support.write_config_text(config_text)
    if memory_size is not None:
        monkeypatch.setenv("GOLEM_MEMORY_SIZE", str(memory_size))
    monkeypatch.setenv("GOLEM_FREE_MEMORY_PERCENT", free_memory_percent)
    save_idle_cpus(idle_cpu_count)
    write_due_task(ledger_path, is_other_running=True)

    launch_agent.run_launch_agent_pass()

    assert started_task_ids == ([] if expected_hold else [support.TASK_ID])
    assert support.read_task(ledger_path).get("resource_hold") == expected_hold


@pytest.mark.parametrize(
    ("review_fields", "projection", "expected_hold"),
    [
        pytest.param({}, {"runs": [ACTIVE_RUN]}, "slot", id="agent-working"),
        pytest.param(
            {"pull_requests": [{"url": "https://github.com/o/r/pull/1", "state": "open"}]},
            {"runs": [ACTIVE_RUN]},
            "slot",
            id="open-pull-request",
        ),
        pytest.param(
            {},
            {"runs": [ACTIVE_RUN], "runtimeRequests": [{"id": "request", "status": "pending"}]},
            None,
            id="waiting-for-answer",
        ),
        pytest.param(
            {},
            {"runs": [{**ACTIVE_RUN, "status": "completed"}]},
            None,
            id="agent-finished",
        ),
    ],
)
def test_review_task_counts_while_an_agent_works_in_its_thread(
    ledger_path,
    started_task_ids,
    server,
    review_fields,
    projection,
    expected_hold,
):
    support.write_config_text("max_running_tasks = 1")
    server.projections = [projection]
    write_due_task(ledger_path, is_other_running=False, **{REVIEW_ID: review_task(**review_fields)})

    launch_agent.run_launch_agent_pass()

    assert started_task_ids == ([] if expected_hold else [support.TASK_ID])
    assert support.read_task(ledger_path).get("resource_hold") == expected_hold


@pytest.mark.parametrize(
    ("error", "unreadable_thread_ids", "expected_hold"),
    [
        pytest.param(
            t3_code.T3CodeError("Thread not found"), {"gone"}, "slot", id="missing-thread"
        ),
        pytest.param(OSError("connection refused"), {"gone", "thread"}, None, id="server-down"),
    ],
)
@pytest.mark.usefixtures("server")
def test_unreadable_review_thread_does_not_count(
    ledger_path, started_task_ids, monkeypatch, error, unreadable_thread_ids, expected_hold
):
    support.write_config_text("max_running_tasks = 1")

    def thread_projection(_origin: str, _token: str, thread_id: str) -> ledger.JsonObject:
        if thread_id in unreadable_thread_ids:
            raise error
        return {"runs": [ACTIVE_RUN]}

    monkeypatch.setattr(t3_code, "thread_projection", thread_projection)
    unreadable_task = support.task_record(
        ledger.STATUS_FINISHED,
        task_id="gone1",
        finished_at=minutes_ago(1),
        t3_code_thread_id="gone",
    )
    write_due_task(
        ledger_path, is_other_running=False, gone1=unreadable_task, **{REVIEW_ID: review_task()}
    )

    launch_agent.run_launch_agent_pass()

    assert started_task_ids == ([] if expected_hold else [support.TASK_ID])
    assert support.read_task(ledger_path).get("resource_hold") == expected_hold


@pytest.mark.parametrize("age_seconds", [0, 91, -91])
def test_start_hold_counts_only_a_recent_working_thread_result(ledger_path, age_seconds):
    support.write_config_text("max_running_tasks = 1")
    working_threads.save_working_threads(
        {REVIEW_ID: "thread"}, datetime.now(UTC) - timedelta(seconds=age_seconds)
    )
    write_due_task(ledger_path, is_other_running=False, **{REVIEW_ID: review_task()})

    is_held = start_queue.is_start_held(
        support.read_tasks(ledger_path), support.TASK_ID, datetime.now(UTC)
    )

    assert is_held == (age_seconds == 0)


def test_working_review_task_applies_the_memory_hold(
    ledger_path, started_task_ids, server, monkeypatch
):
    monkeypatch.setenv("GOLEM_FREE_MEMORY_PERCENT", "5")
    server.projections = [{"runs": [ACTIVE_RUN]}]
    write_due_task(ledger_path, is_other_running=False, **{REVIEW_ID: review_task()})

    launch_agent.run_launch_agent_pass()

    assert started_task_ids == []
    assert support.read_task(ledger_path).get("resource_hold") == ledger.RESOURCE_HOLD_MEMORY


@pytest.mark.usefixtures("running_task_lock")
@pytest.mark.parametrize("age_seconds", [91, -91])
def test_agent_ignores_stale_idle_cpu_result(ledger_path, started_task_ids, age_seconds):
    save_idle_cpus(0.0, age_seconds=age_seconds)
    write_due_task(ledger_path, is_other_running=True)

    launch_agent.run_launch_agent_pass()

    assert started_task_ids == [support.TASK_ID]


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
    ("other_task", "free_memory_percent", "config_text", "expected_hold"),
    [
        (
            support.task_record(ledger.STATUS_SCHEDULED, task_id=EARLIER_ID, due_at=minutes_ago(1)),
            "50",
            "",
            None,
        ),
        (
            support.task_record(ledger.STATUS_RUNNING, task_id=RUNNING_ID),
            "14",
            "",
            ledger.RESOURCE_HOLD_MEMORY,
        ),
        (
            support.task_record(ledger.STATUS_RUNNING, task_id=RUNNING_ID),
            "50",
            "max_running_tasks = 1",
            ledger.RESOURCE_HOLD_SLOT,
        ),
    ],
    ids=["became-due-earlier", "low-memory", "at-cap"],
)
def test_next_chain_step_is_held(
    ledger_path, monkeypatch, other_task, free_memory_percent, config_text, expected_hold
):
    monkeypatch.setenv("GOLEM_FREE_MEMORY_PERCENT", free_memory_percent)
    support.write_config_text(config_text)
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
