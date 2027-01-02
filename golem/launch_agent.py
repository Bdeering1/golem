import functools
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
    config,
    display,
    file_changes,
    idle_cpus,
    ledger,
    locks,
    notifications,
    progress_log,
    spawn,
    start_queue,
    t3_code,
    thread_settling,
    usage_windows,
    working_threads,
)
from golem.backends import claude_hooks, codex_hooks, t3
from golem.worktrees import branch_pull_requests, worktree_cleanup

LAUNCH_AGENT_ERROR = "golem: the agent is not installed or is out of date; run golem agent install"
LAUNCH_AGENT_LABEL = "com.github.bdeering1.golem"
LAUNCH_AGENT_INTERVAL_SECONDS = 300
LAUNCH_AGENT_CHECK_SECONDS = 30
ABANDONED_TASK_REASON = "golem stopped before the task finished"


def launch_agent_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"


def rotate_agent_log() -> None:
    log_path = ledger.agent_log_path()
    if log_path.exists() and log_path.stat().st_size > progress_log.AGENT_LOG_MAX_BYTES:
        shutil.copyfile(log_path, log_path.with_name(f"{log_path.name}.1"))
        log_path.write_text("", encoding="utf-8")


def launch_agent_plist_data() -> bytes:
    log_path = str(ledger.agent_log_path())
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


def review_thread_ids(tasks: ledger.Tasks) -> dict[str, str]:
    thread_ids: dict[str, str] = {}
    for row in display.list_rows(tasks, datetime.now().astimezone().date()):
        thread_id = tasks[row.task_id].get("t3_code_thread_id")
        if row.column == display.COLUMN_REVIEW and thread_id is not None:
            thread_ids[row.task_id] = thread_id
    return thread_ids


@functools.lru_cache(maxsize=1)
def reused_token(_origin: str, _reissue_period: int) -> str:
    return t3_code.issue_token()


def working_thread_ids(thread_ids: dict[str, str]) -> dict[str, str]:
    try:
        origin = t3_code.server_origin()
        # Wall-clock time, since monotonic time stops while the Mac sleeps and the token expires.
        token = reused_token(origin, int(time.time() // t3.TOKEN_REISSUE_SECONDS))
    except t3_code.T3_CODE_ERRORS:
        return {}
    working_ids: dict[str, str] = {}
    for task_id, thread_id in thread_ids.items():
        try:
            if t3.is_agent_working(t3_code.thread_projection(origin, token, thread_id)):
                working_ids[task_id] = thread_id
        # A connection error would repeat for every other thread.
        except t3_code.CONNECTION_ERRORS:
            reused_token.cache_clear()
            break
        except t3_code.T3_CODE_ERRORS:
            continue
    return working_ids


def measure_working_threads(*, is_t3_code_running: bool) -> None:
    thread_ids = review_thread_ids(ledger.load_tasks()) if is_t3_code_running else {}
    working_ids = working_thread_ids(thread_ids) if thread_ids else {}
    working_threads.save_working_threads(working_ids, datetime.now(UTC))


def run_launch_agent_pass() -> list[subprocess.Popen[bytes]]:
    rotate_agent_log()
    is_t3_code_running = t3_code.is_running()
    measure_working_threads(is_t3_code_running=is_t3_code_running)
    now = datetime.now(UTC)
    due_tasks: list[tuple[str, ledger.Task]] = []
    failed_tasks: list[tuple[str, ledger.Task]] = []
    hook_directories: set[str] = set()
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
                is_t3_code_running
                and t3.is_waiting_for_answer(task)
                and locks.is_run_lock_free(task["session_id"])
            ):
                due_tasks.append((task_id, task.copy()))
        candidates = start_queue.start_candidates(tasks, now)
        hold = start_queue.start_hold(tasks, now) if candidates else None
        start_queue.record_resource_holds(tasks, candidates, hold)
        if candidates and hold is None:
            executor_task_id = candidates[0].executor_task_id
            due_tasks.append((executor_task_id, tasks[executor_task_id].copy()))
    for directory in hook_directories:
        claude_hooks.sync_hooks(directory)
    if failed_tasks:
        codex_hooks.remove_unneeded_hooks()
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
            chains.is_startable_dependent(tasks, task)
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


def refresh_chain_states_then_signal(refresh_done: threading.Event, done_writer: int) -> None:
    try:
        refresh_chain_states()
    finally:
        refresh_done.set()
        os.close(done_writer)


def report_invalid_running_task_cap() -> None:
    try:
        config.max_running_tasks()
    except SystemExit as error:
        print(error, file=sys.stderr)


def run_launch_agent() -> int:
    report_invalid_running_task_cap()
    window_environment = {**os.environ, **ledger.load_settings().get("agent_environment", {})}
    window_entries = agent_usage_window_entries(window_environment)
    refresh_done = threading.Event()
    done_reader, done_writer = os.pipe()
    with (
        file_changes.directory_changes(ledger.state_directory()) as state_changes,
        os.fdopen(done_reader, "rb") as refresh_done_file,
    ):
        file_changes.watch_once_readable(state_changes, refresh_done_file.fileno())
        threading.Thread(
            target=refresh_chain_states_then_signal, args=(refresh_done, done_writer)
        ).start()
        worktree_cleanup.auto_remove_worktrees()
        cpu_window_start = idle_cpus.measure_idle_cpus(None)
        processes = run_launch_agent_pass()
        usage_windows.open_due_usage_windows(window_entries, window_environment, datetime.now(UTC))
        while has_pending_tasks(ledger.load_tasks()) or not refresh_done.is_set():
            file_changes.wait_for_change(state_changes, LAUNCH_AGENT_CHECK_SECONDS)
            cpu_window_start = idle_cpus.measure_idle_cpus(cpu_window_start)
            processes = spawn.reap_finished_executors(processes)
            processes.extend(run_launch_agent_pass())
            usage_windows.open_due_usage_windows(
                window_entries, window_environment, datetime.now(UTC)
            )
    return 0
