import os
import plistlib
import shutil
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from golem import (
    chains,
    display,
    ledger,
    locks,
    notifications,
    progress_log,
    spawn,
    t3_code,
    thread_settling,
    usage_windows,
)
from golem.backends import claude_hooks, t3
from golem.worktrees import branch_pull_requests, task_directories, worktree_cleanup

LAUNCH_AGENT_ERROR = "golem: the agent is not installed or is out of date; run golem agent install"
LAUNCH_AGENT_LABEL = "com.github.bdeering1.golem"
LAUNCH_AGENT_INTERVAL_SECONDS = 300
LAUNCH_AGENT_POLL_SECONDS = 10
ABANDONED_TASK_REASON = "golem stopped before the task finished"


def launch_agent_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"


def agent_log_path() -> Path:
    return ledger.ledger_path().parent / "agent.log"


def rotate_agent_log() -> None:
    log_path = agent_log_path()
    if log_path.exists() and log_path.stat().st_size > progress_log.AGENT_LOG_MAX_BYTES:
        shutil.copyfile(log_path, log_path.with_name(f"{log_path.name}.1"))
        log_path.write_text("", encoding="utf-8")


def launch_agent_plist_data() -> bytes:
    log_path = str(agent_log_path())
    plist: dict[str, object] = {
        "Label": LAUNCH_AGENT_LABEL,
        "ProgramArguments": ["/usr/bin/caffeinate", "-is", *spawn.golem_command(), "_agent"],
        "RunAtLoad": True,
        "StartInterval": LAUNCH_AGENT_INTERVAL_SECONDS,
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }
    state_home = os.environ.get("XDG_STATE_HOME", "")
    if Path(state_home).is_absolute():
        plist["EnvironmentVariables"] = {"XDG_STATE_HOME": state_home}
    return plistlib.dumps(plist)


def launch_agent_target() -> str:
    return f"gui/{os.getuid()}/{LAUNCH_AGENT_LABEL}"


def run_launchctl(arguments: list[str]) -> str | None:
    result = subprocess.run(
        ["launchctl", *arguments],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return None
    return result.stderr.strip() or result.stdout.strip() or f"launchctl {arguments[0]} failed"


def install_launch_agent() -> int:
    plist_path = launch_agent_plist_path()
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_bytes(launch_agent_plist_data())
    settings = ledger.load_settings()
    settings["agent_environment"] = spawn.captured_environment()
    ledger.save_settings(settings)
    run_launchctl(["bootout", launch_agent_target()])
    error = run_launchctl(["bootstrap", f"gui/{os.getuid()}", str(plist_path)])
    if error is not None:
        plist_path.unlink()
        raise SystemExit(f"golem: could not install agent: {error}; run golem agent install again")
    return 0


def uninstall_launch_agent() -> int:
    run_launchctl(["bootout", launch_agent_target()])
    launch_agent_plist_path().unlink(missing_ok=True)
    return 0


def require_launch_agent() -> None:
    plist_path = launch_agent_plist_path()
    if (
        not plist_path.exists()
        or plist_path.read_bytes() != launch_agent_plist_data()
        or "agent_environment" not in ledger.load_settings()
    ):
        raise SystemExit(LAUNCH_AGENT_ERROR)


def wake_launch_agent_and_report(task_id: str, when: datetime) -> int:
    error = run_launchctl(["kickstart", launch_agent_target()])
    if error is not None:
        print(f"golem: could not wake agent: {error}", file=sys.stderr)
    if when <= datetime.now(UTC):
        print(f"golem: queued {task_id}")
        return 0
    print(f"golem: scheduled {task_id} for {when:%Y-%m-%d %H:%M %Z %z}")
    return 0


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


def run_launch_agent_pass() -> list[subprocess.Popen[bytes]]:
    rotate_agent_log()
    now = datetime.now(UTC)
    due_tasks: list[tuple[str, ledger.Task]] = []
    failed_tasks: list[tuple[str, ledger.Task]] = []
    hook_directories: set[str] = set()
    is_t3_code_running = t3_code.is_running()
    with ledger.locked_tasks() as tasks:
        locks.remove_orphan_run_locks()
        ledger.remove_interrupted_ledger_writes()
        for task_id, task in tasks.items():
            if task["status"] == ledger.STATUS_RUNNING:
                if not locks.is_run_lock_free(task["session_id"]):
                    continue
                if not t3.is_watch_resumable(task):
                    task["status"] = ledger.STATUS_FAILED
                    task["result"] = ABANDONED_TASK_REASON
                    failed_tasks.append((task_id, task.copy()))
                    hook_directories |= claude_hooks.hook_affected_directories(tasks, task)
                elif is_t3_code_running:
                    due_tasks.append((task_id, task.copy()))
            elif (
                (
                    task["status"] == ledger.STATUS_SCHEDULED
                    and (due_at := task.get("due_at")) is not None
                    and datetime.fromisoformat(due_at) <= now
                    and not is_known_directory_busy(tasks, task)
                )
                or (
                    chains.can_start_dependents(task)
                    and (dependent_ids := chains.waiting_dependent_ids(tasks, task_id))
                    and not chains.has_running_dependent(tasks, task_id)
                    and not is_known_directory_busy(tasks, tasks[dependent_ids[0]])
                    and locks.is_run_lock_free(task["session_id"])
                )
                or (
                    is_t3_code_running
                    and t3.is_waiting_for_answer(task)
                    and locks.is_run_lock_free(task["session_id"])
                )
            ):
                due_tasks.append((task_id, task.copy()))
    for directory in hook_directories:
        claude_hooks.sync_hooks(directory)
    notifications.notify_failed_tasks(failed_tasks)
    processes: list[subprocess.Popen[bytes]] = []
    for task_id, task in due_tasks:
        processes.append(spawn.start_task_executor(task_id, task))
    return processes


def is_waiting_for_t3_code(task: ledger.Task, *, is_t3_code_running: bool) -> bool:
    return (
        not is_t3_code_running
        and t3.is_watch_resumable(task)
        and locks.is_run_lock_free(task["session_id"])
    )


def has_pending_tasks(tasks: ledger.Tasks) -> bool:
    is_t3_code_running = t3_code.is_running()
    return any(
        task["status"] == ledger.STATUS_SCHEDULED
        or (
            task["status"] == ledger.STATUS_RUNNING
            and not is_waiting_for_t3_code(task, is_t3_code_running=is_t3_code_running)
        )
        or (
            task["status"] == ledger.STATUS_WAITING
            and (parent := tasks.get(task.get("after", ""))) is not None
            and chains.can_start_dependents(parent)
            and not chains.has_running_dependent(tasks, task.get("after", ""))
        )
        for task in tasks.values()
    )


def thread_ids_to_refresh(tasks: ledger.Tasks) -> dict[str, str]:
    thread_ids: dict[str, str] = {}
    for chain_ids in chains.chain_id_sets(tasks):
        if not chains.is_chain_finished(tasks, chain_ids):
            continue
        step_id = display.thread_deciding_step_id(tasks, chain_ids)
        if step_id is None:
            continue
        thread_id = tasks[step_id].get("t3_code_thread_id")
        if thread_id is not None:
            thread_ids[step_id] = thread_id
    return thread_ids


def refresh_thread_states() -> None:
    if not t3_code.is_running():
        return
    tasks = ledger.load_tasks()
    thread_ids = thread_ids_to_refresh(tasks)
    if not thread_ids:
        return
    thread_states: dict[str, ledger.ThreadState] = {}
    try:
        origin = t3_code.server_origin()
        token = t3_code.issue_token()
        for task_id, thread_id in thread_ids.items():
            thread_state = t3_code.thread_state(origin, token, thread_id)
            if thread_state is not None:
                thread_states[task_id] = thread_state
    except t3_code.T3_CODE_ERRORS as error:
        print(f"golem: could not read T3 Code thread states: {error}", file=sys.stderr)
    with ledger.locked_tasks() as locked_tasks_by_id:
        for task_id, thread_state in thread_states.items():
            task = locked_tasks_by_id.get(task_id)
            if task is not None and task["session_id"] == tasks[task_id]["session_id"]:
                task["t3_code_thread_state"] = thread_state


def refresh_chain_states() -> None:
    branch_pull_requests.refresh_pull_requests()
    thread_settling.settle_pending_threads()
    refresh_thread_states()


def agent_usage_window_entries(
    environment: dict[str, str],
) -> list[usage_windows.UsageWindowEntry]:
    try:
        return usage_windows.usage_window_entries(environment)
    except SystemExit as error:
        print(error, file=sys.stderr)
        return []


def run_launch_agent() -> int:
    window_environment = {**os.environ, **ledger.load_settings().get("agent_environment", {})}
    window_entries = agent_usage_window_entries(window_environment)
    pull_request_refresh = threading.Thread(target=refresh_chain_states)
    pull_request_refresh.start()
    worktree_cleanup.auto_remove_worktrees()
    processes = run_launch_agent_pass()
    usage_windows.open_due_usage_windows(window_entries, window_environment, datetime.now(UTC))
    while True:
        if has_pending_tasks(ledger.load_tasks()):
            time.sleep(LAUNCH_AGENT_POLL_SECONDS)
        elif pull_request_refresh.is_alive():
            # A wake while the agent still runs is dropped, so keep polling for queued tasks.
            pull_request_refresh.join(LAUNCH_AGENT_POLL_SECONDS)
        else:
            return 0
        processes = spawn.reap_finished_executors(processes)
        processes.extend(run_launch_agent_pass())
        usage_windows.open_due_usage_windows(window_entries, window_environment, datetime.now(UTC))
