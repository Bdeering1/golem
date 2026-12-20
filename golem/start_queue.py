import os
import subprocess
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal, NamedTuple

if TYPE_CHECKING:
    from pathlib import Path

from golem import chains, config, idle_cpus, ledger, locks, working_threads
from golem.worktrees import task_directories

HOLD_INTERVAL: Literal["interval"] = "interval"
MIN_FREE_MEMORY_PERCENT = 15
MIN_IDLE_CPUS = 2
START_INTERVAL = timedelta(minutes=1)
MEMORY_PER_TASK_BYTES = 4 * 2**30
SYSCTL_TIMEOUT_SECONDS = 5
type StartHold = ledger.ResourceHold | Literal["interval"]


class StartCandidate(NamedTuple):
    due_at: datetime
    task_id: str
    executor_task_id: str


def sysctl_value(name: str) -> str | None:
    try:
        result = subprocess.run(
            ["sysctl", "-n", name],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
            timeout=SYSCTL_TIMEOUT_SECONDS,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def default_running_task_cap() -> int | None:
    memory_size = sysctl_value("hw.memsize")
    if memory_size is None or not memory_size.isdigit():
        return None
    return max(1, int(memory_size) // MEMORY_PER_TASK_BYTES)


def running_task_cap() -> int | None:
    try:
        configured_cap = config.max_running_tasks()
    except SystemExit:
        configured_cap = None
    return configured_cap or default_running_task_cap()


def counted_task_count(tasks: ledger.Tasks, now: datetime) -> int:
    working_task_ids = working_threads.recent_working_task_ids(now)
    return sum(
        task["status"] == ledger.STATUS_RUNNING or task_id in working_task_ids
        for task_id, task in tasks.items()
    )


def resource_hold(task_count: int, now: datetime) -> ledger.ResourceHold | None:
    free_memory_percent = sysctl_value("kern.memorystatus_level")
    if (
        free_memory_percent is not None
        and free_memory_percent.isdigit()
        and int(free_memory_percent) < MIN_FREE_MEMORY_PERCENT
    ):
        return ledger.RESOURCE_HOLD_MEMORY
    cap = running_task_cap()
    if cap is not None and task_count >= cap:
        return ledger.RESOURCE_HOLD_SLOT
    idle_cpu_count = idle_cpus.recent_idle_cpu_count(now)
    if idle_cpu_count is not None and idle_cpu_count < MIN_IDLE_CPUS:
        return ledger.RESOURCE_HOLD_CPU
    return None


def last_start_path() -> Path:
    return ledger.ledger_path().parent / "last_start"


def record_start() -> None:
    last_start_path().touch()


def is_recent_start(now: datetime) -> bool:
    try:
        started_at = datetime.fromtimestamp(last_start_path().stat().st_mtime, now.tzinfo)
    except FileNotFoundError:
        return False
    return now - started_at < START_INTERVAL


def start_hold(tasks: ledger.Tasks, now: datetime) -> StartHold | None:
    task_count = counted_task_count(tasks, now)
    if task_count == 0:
        return None
    return resource_hold(task_count, now) or (HOLD_INTERVAL if is_recent_start(now) else None)


def is_claim_directory_busy(tasks: ledger.Tasks, task: ledger.Task) -> bool:
    _, _, lock_directory = task_directories.claim_directories(tasks, task)
    return locks.is_directory_busy(lock_directory)


def due_time(tasks: ledger.Tasks, task: ledger.Task, now: datetime) -> datetime:
    if task["status"] == ledger.STATUS_SCHEDULED and (due_at := task.get("due_at")) is not None:
        return datetime.fromisoformat(due_at)
    parent = tasks.get(task.get("after", ""))
    finished_at = None if parent is None else parent.get("finished_at")
    return now if finished_at is None else datetime.fromisoformat(finished_at)


def start_candidates(tasks: ledger.Tasks, now: datetime) -> list[StartCandidate]:
    candidates: list[StartCandidate] = []
    for task_id, task in tasks.items():
        if (
            task["status"] == ledger.STATUS_SCHEDULED
            and "due_at" in task
            and (task_due_at := due_time(tasks, task, now)) <= now
            and not is_claim_directory_busy(tasks, task)
        ):
            candidates.append(StartCandidate(task_due_at, task_id, task_id))
        elif (
            chains.can_start_dependents(task)
            and (dependent_ids := chains.waiting_dependent_ids(tasks, task_id))
            and not chains.has_running_dependent(tasks, task_id)
            and not is_claim_directory_busy(tasks, tasks[dependent_ids[0]])
            and locks.is_run_lock_free(task["session_id"])
        ):
            dependent = tasks[dependent_ids[0]]
            candidates.append(
                StartCandidate(due_time(tasks, dependent, now), dependent_ids[0], task_id)
            )
    return sorted(candidates)


def is_start_held(tasks: ledger.Tasks, task_id: str, now: datetime) -> bool:
    if start_hold(tasks, now) is not None:
        return True
    task_due_at = due_time(tasks, tasks[task_id], now)
    return any(
        candidate.due_at < task_due_at and candidate.task_id != task_id
        for candidate in start_candidates(tasks, now)
    )


def record_resource_holds(
    tasks: ledger.Tasks, candidates: list[StartCandidate], hold: StartHold | None
) -> None:
    held_ids = {candidate.task_id for candidate in candidates}
    for task_id, task in tasks.items():
        if task_id in held_ids and hold is not None and hold != HOLD_INTERVAL:
            task["resource_hold"] = hold
        else:
            task.pop("resource_hold", None)
