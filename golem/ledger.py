import argparse
import fcntl
import json
import os
import shutil
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, cast, get_args

from golem import migrations

if TYPE_CHECKING:
    from collections.abc import Callable, Generator


STATUS_SCHEDULED = "scheduled"
STATUS_RUNNING = "running"
STATUS_WAITING = "waiting"
STATUS_BLOCKED = "blocked"
STATUS_FAILED = "failed"
STATUS_FINISHED = "finished"
STATUS_CANCELLED = "cancelled"
NOT_STARTED_STATUSES = {STATUS_SCHEDULED, STATUS_WAITING}
BACKEND_CLAUDE = "claude"
BACKEND_CODEX = "codex"
BACKEND_T3 = "t3"
LIST_STATUS_ORDER = (
    STATUS_BLOCKED,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_SCHEDULED,
    STATUS_WAITING,
    STATUS_FINISHED,
    STATUS_CANCELLED,
)
ALL_STATUSES: set[str] = set(LIST_STATUS_ORDER)
CLEAN_EXIT_STATUSES = {STATUS_BLOCKED, STATUS_FINISHED}
UNFINISHED_STATUSES = {STATUS_SCHEDULED, STATUS_RUNNING, STATUS_WAITING, STATUS_BLOCKED}
CANCELLABLE_STATUSES = {
    STATUS_SCHEDULED,
    STATUS_WAITING,
    STATUS_RUNNING,
    STATUS_FAILED,
    STATUS_BLOCKED,
}
CHAIN_DONE_AGE_DAYS = 7
MAX_MEASUREMENT_AGE = timedelta(seconds=90)
ThreadState = Literal["unsettled", "settled", "archived", "deleted"]
THREAD_STATE_UNSETTLED: ThreadState = "unsettled"
THREAD_STATE_SETTLED: ThreadState = "settled"
THREAD_STATE_ARCHIVED: ThreadState = "archived"
THREAD_STATE_DELETED: ThreadState = "deleted"
ThreadSettle = Literal["pending", "done"]
THREAD_SETTLE_PENDING: ThreadSettle = "pending"
THREAD_SETTLE_DONE: ThreadSettle = "done"
ResourceHold = Literal["memory", "slot", "cpu"]
RESOURCE_HOLD_MEMORY: ResourceHold = "memory"
RESOURCE_HOLD_SLOT: ResourceHold = "slot"
RESOURCE_HOLD_CPU: ResourceHold = "cpu"
PullRequestState = Literal["open", "merged", "closed"]
PULL_REQUEST_STATES: tuple[PullRequestState, ...] = get_args(PullRequestState)
PULL_REQUEST_STATE_OPEN: PullRequestState = "open"
PULL_REQUEST_STATE_MERGED: PullRequestState = "merged"
PULL_REQUEST_STATE_CLOSED: PullRequestState = "closed"


class RepositoryBranch(TypedDict):
    repository: str
    branch: str


class PullRequest(TypedDict):
    url: str
    state: PullRequestState


class Task(TypedDict):
    cwd: str
    prompt: str
    agent_args: list[str]
    status: str
    session_id: str
    backend: str
    label: NotRequired[str]
    environment: NotRequired[dict[str, str]]
    after: NotRequired[str]
    due_at: NotRequired[str]
    worktree: NotRequired[str]
    worktree_pending: NotRequired[bool]
    thread_id: NotRequired[str]
    t3_code_thread_id: NotRequired[str]
    t3_code_thread_state: NotRequired[ThreadState]
    t3_code_thread_settle: NotRequired[ThreadSettle]
    native_session_id: NotRequired[str]
    model: NotRequired[str]
    result: NotRequired[str]
    returncode: NotRequired[int]
    usage_limit_resume_count: NotRequired[int]
    started_at: NotRequired[str]
    finished_at: NotRequired[str]
    opened_at: NotRequired[str]
    closed_at: NotRequired[str]
    auto_pickup_client: NotRequired[str]
    no_worktree: NotRequired[bool]
    gate: NotRequired[str]
    gate_stop_reason: NotRequired[str]
    gate_released: NotRequired[bool]
    setup: NotRequired[str]
    setup_complete: NotRequired[bool]
    setup_failure_reason: NotRequired[str]
    setup_directory: NotRequired[str]
    setup_busy_retry_count: NotRequired[int]
    repository_branches: NotRequired[list[RepositoryBranch]]
    pull_requests: NotRequired[list[PullRequest]]
    account: NotRequired[int]
    agent_pid: NotRequired[int]
    command_process_group: NotRequired[int]
    resource_hold: NotRequired[ResourceHold]


class WorktreeResource(TypedDict):
    owner: str
    session_id: str
    repository: NotRequired[str]
    released_at: NotRequired[str]
    removed_at: NotRequired[str]
    removal_error: NotRequired[str]


class Settings(TypedDict):
    worktree_retention_days: NotRequired[int]
    agent_environment: NotRequired[dict[str, str]]


class Arguments(argparse.Namespace):
    command: str
    handler: Callable[[Arguments], int]
    agent_args: list[str]
    id: str | None
    label: str | None
    prompt: str | None
    file: str | None
    backend: str
    after: str | int | None
    now: bool
    at: str | None
    all: bool
    client: str | None
    yes: bool
    off: bool
    action: str
    session_id: str
    remove_worktree: bool
    then: list[list[str]]
    env: list[str]
    auto_pickup: bool
    no_worktree: bool
    gate: str | None
    setup: str | None
    force: bool
    event: str
    ids: list[str]
    chain: bool
    directory: str | None
    account: str | None
    account_value: str


type Tasks = dict[str, Task]
type Worktrees = dict[str, WorktreeResource]
type JsonObject = dict[str, object]
type StateFiles = dict[str, JsonObject]


def xdg_golem_directory(variable: str, fallback: Path) -> Path:
    base_directory = Path(os.environ.get(variable, ""))
    return (base_directory if base_directory.is_absolute() else fallback) / "golem"


def state_directory() -> Path:
    golem_state_directory = xdg_golem_directory("XDG_STATE_HOME", Path.home() / ".local" / "state")
    golem_state_directory.mkdir(parents=True, exist_ok=True)
    return golem_state_directory


def ledger_path() -> Path:
    return state_directory() / "tasks.json"


def worktree_ledger_path() -> Path:
    return state_directory() / "worktrees.json"


def agent_log_path() -> Path:
    return ledger_path().parent / "agent.log"


def settings_path() -> Path:
    return state_directory() / "settings.json"


def follow_up_sessions_path() -> Path:
    return state_directory() / "sessions_with_running_follow_ups"


def state_version_path() -> Path:
    return state_directory() / "state_version"


def pending_migrations() -> list[Callable[[StateFiles], None]]:
    path = state_version_path()
    version = int(path.read_text(encoding="utf-8")) if path.exists() else 0
    supported_version = len(migrations.MIGRATIONS)
    if version > supported_version:
        raise SystemExit(
            f"golem: state version {version} is newer than this golem supports "
            f"({supported_version}); update golem"
        )
    return migrations.MIGRATIONS[version:]


def apply_migrations(pending: list[Callable[[StateFiles], None]]) -> None:
    golem_state_directory = state_directory()
    paths = list(golem_state_directory.glob("*.json"))
    backup_directory = (
        golem_state_directory / f"backup-v{len(migrations.MIGRATIONS) - len(pending)}"
    )
    if paths:
        backup_directory.mkdir(exist_ok=True)
    for path in paths:
        shutil.copy2(path, backup_directory / path.name)
    state_files = defaultdict[str, JsonObject](dict, {path.name: load_json(path) for path in paths})
    original_texts = {name: json.dumps(contents) for name, contents in state_files.items()}
    for migration in pending:
        migration(state_files)
    for name, contents in state_files.items():
        if json.dumps(contents) != original_texts.get(name, json.dumps({})):
            save_json(golem_state_directory / name, contents)
    for name in original_texts.keys() - state_files.keys():
        (golem_state_directory / name).unlink()
    save_json(state_version_path(), len(migrations.MIGRATIONS))


def migrate_state() -> None:
    if not pending_migrations():
        return
    with ledger_lock():
        if pending := pending_migrations():
            apply_migrations(pending)


def load_state_file(path: Path) -> JsonObject:
    migrate_state()
    return load_json(path)


def load_json(path: Path) -> JsonObject:
    if not path.exists():
        return {}
    return cast("JsonObject", json.loads(path.read_text(encoding="utf-8")))


def parse_json(text: str) -> object:
    return cast("object", json.loads(text))


def json_object(value: object) -> JsonObject | None:
    return cast("JsonObject", value) if isinstance(value, dict) else None


def recent_measurement(path: Path, now: datetime) -> JsonObject | None:
    try:
        result = json_object(parse_json(path.read_text(encoding="utf-8")))
    except FileNotFoundError, ValueError:
        return None
    measured_at = None if result is None else result.get("measured_at")
    if not isinstance(measured_at, str):
        return None
    try:
        is_stale = abs(now - datetime.fromisoformat(measured_at)) > MAX_MEASUREMENT_AGE
    except ValueError:
        return None
    return None if is_stale else result


def ledger_temporary_prefix(task_ledger_path: Path) -> str:
    return f".{task_ledger_path.name}."


def load_tasks() -> Tasks:
    return cast("Tasks", load_state_file(ledger_path()))


def load_worktrees() -> Worktrees:
    return cast("Worktrees", load_state_file(worktree_ledger_path()))


def load_settings() -> Settings:
    return cast("Settings", load_state_file(settings_path()))


def save_json(path: Path, value: object) -> None:
    replace_file(path, json.dumps(value, indent=2) + "\n")


def replace_file(path: Path, text: str) -> None:
    file_descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=ledger_temporary_prefix(path),
        text=True,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as temporary_file:
            temporary_file.write(text)
        temporary_path.chmod(0o600)
        temporary_path.replace(path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def save_tasks(tasks: Tasks) -> None:
    save_json(ledger_path(), tasks)
    save_follow_up_sessions(tasks)


def agent_session_ids(task: Task) -> list[str]:
    session_ids = (task["session_id"], task.get("native_session_id"), task.get("thread_id"))
    return [session_id for session_id in session_ids if session_id]


def save_follow_up_sessions(tasks: Tasks) -> None:
    session_ids: set[str] = set()
    for task in tasks.values():
        if task["status"] != STATUS_RUNNING:
            continue
        ancestor = tasks.get(task.get("after", ""))
        while ancestor is not None:
            session_ids.update(agent_session_ids(ancestor))
            ancestor = tasks.get(ancestor.get("after", ""))
    path = follow_up_sessions_path()
    if not session_ids:
        path.unlink(missing_ok=True)
        return
    replace_file(path, "".join(f"{session_id}\n" for session_id in sorted(session_ids)))


def save_settings(settings: Settings) -> None:
    save_json(settings_path(), settings)


@contextmanager
def file_lock(lock_path: Path) -> Generator[None]:
    lock_path.touch(exist_ok=True)
    with lock_path.open("r+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        yield


@contextmanager
def ledger_lock() -> Generator[None]:
    with file_lock(ledger_path().with_suffix(".lock")):
        yield


@contextmanager
def locked_ledger() -> Generator[tuple[Tasks, Worktrees]]:
    migrate_state()
    with ledger_lock():
        tasks = load_tasks()
        worktrees = load_worktrees()
        original_tasks_text = json.dumps(tasks)
        original_worktrees_text = json.dumps(worktrees)
        yield tasks, worktrees
        if json.dumps(tasks) != original_tasks_text:
            save_tasks(tasks)
        if json.dumps(worktrees) != original_worktrees_text:
            save_json(worktree_ledger_path(), worktrees)


@contextmanager
def locked_tasks() -> Generator[Tasks]:
    with locked_ledger() as (tasks, _):
        yield tasks


def remove_interrupted_ledger_writes() -> None:
    task_ledger_path = ledger_path()
    for temporary_path in task_ledger_path.parent.glob(
        f"{ledger_temporary_prefix(task_ledger_path)}*"
    ):
        temporary_path.unlink(missing_ok=True)


def task_directory(task: Task) -> str:
    worktree = task.get("worktree")
    if worktree is not None and Path(worktree).is_dir():
        return worktree
    return task["cwd"]


def has_started(task: Task) -> bool:
    if task.get("status") == STATUS_CANCELLED:
        return "started_at" in task
    return task.get("status") not in NOT_STARTED_STATUSES


def is_session_running(tasks: Tasks, task_id: str, session_id: str) -> bool:
    task = tasks.get(task_id)
    return (
        task is not None and task["session_id"] == session_id and task["status"] == STATUS_RUNNING
    )


def is_cancellable(task: Task) -> bool:
    if task.get("status") == STATUS_FINISHED:
        return "command_process_group" in task
    return task.get("status") in CANCELLABLE_STATUSES


def directory_to_lock(task: Task, worktree: str | None) -> str:
    return worktree if worktree is not None else task["cwd"]


def existing_task(tasks: Tasks, task_id: str) -> Task:
    if task_id not in tasks:
        raise SystemExit(f"golem: task not found: {task_id}")
    return tasks[task_id]


def task_name(task_id: str, task: Task) -> str:
    label = task.get("label")
    return task_id if label is None else f"{task_id} {label}"


def are_pull_requests_finished(pull_requests: list[PullRequest]) -> bool:
    return bool(pull_requests) and all(
        pull_request["state"] != PULL_REQUEST_STATE_OPEN for pull_request in pull_requests
    )


def has_finished_pull_requests(task: Task) -> bool:
    return are_pull_requests_finished(task.get("pull_requests", []))


def has_field_in_subtree(tasks: Tasks, task_id: str, field: str) -> bool:
    return field in tasks[task_id] or any(
        dependent.get("after") == task_id and has_field_in_subtree(tasks, dependent_id, field)
        for dependent_id, dependent in tasks.items()
    )


def root_task_id(tasks: Tasks, task_id: str) -> str:
    while (parent_id := tasks[task_id].get("after")) is not None and parent_id in tasks:
        task_id = parent_id
    return task_id


def has_closed_chain(tasks: Tasks, task_id: str) -> bool:
    return has_field_in_subtree(tasks, root_task_id(tasks, task_id), "closed_at")


def is_counted_opened(tasks: Tasks, task_id: str) -> bool:
    return has_field_in_subtree(tasks, task_id, "opened_at") or has_closed_chain(tasks, task_id)
