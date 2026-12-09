import subprocess
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal, NamedTuple

if TYPE_CHECKING:
    from pathlib import Path

from golem import chains, ledger, locks
from golem.worktrees import task_directories

HOLD_INTERVAL: Literal["interval"] = "interval"
NORMAL_MEMORY_PRESSURE = 1
START_INTERVAL = timedelta(minutes=1)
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
            timeout=SYSCTL_TIMEOUT_SECONDS,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def resource_hold() -> ledger.ResourceHold | None:
    pressure = sysctl_value("kern.memorystatus_vm_pressure_level")
    if pressure is not None and pressure.isdigit() and int(pressure) > NORMAL_MEMORY_PRESSURE:
        return ledger.RESOURCE_HOLD_MEMORY
    core_count_text = sysctl_value("hw.physicalcpu")
    load_text = sysctl_value("vm.loadavg")
    if core_count_text is None or load_text is None:
        return None
    try:
        core_count = int(core_count_text)
        load_average = float(load_text.strip("{} ").split()[0])
    except ValueError, IndexError:
        return None
    return ledger.RESOURCE_HOLD_CPU if load_average >= core_count else None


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
    if not any(task["status"] == ledger.STATUS_RUNNING for task in tasks.values()):
        return None
    return resource_hold() or (HOLD_INTERVAL if is_recent_start(now) else None)


def is_known_directory_busy(tasks: ledger.Tasks, task: ledger.Task) -> bool:
    if task_directories.is_recorded_worktree_overridden(task):
        worktree, _ = task_directories.resolved_worktree(tasks, task)
        return worktree is not None and locks.is_directory_busy(worktree)
    recorded = task_directories.recorded_worktree(tasks, task)
    if recorded is not None:
        directory = recorded[0]
    elif task_directories.is_worktree_left_to_agent(task):
        directory = task["cwd"]
    else:
        return False
    return locks.is_directory_busy(directory)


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
            and due_time(tasks, task, now) <= now
            and not is_known_directory_busy(tasks, task)
        ):
            candidates.append(StartCandidate(due_time(tasks, task, now), task_id, task_id))
        elif (
            chains.can_start_dependents(task)
            and (dependent_ids := chains.waiting_dependent_ids(tasks, task_id))
            and not chains.has_running_dependent(tasks, task_id)
            and not is_known_directory_busy(tasks, tasks[dependent_ids[0]])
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
