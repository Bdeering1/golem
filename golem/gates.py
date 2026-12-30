import json
import sys
from datetime import UTC, datetime

from golem import chains, ledger, locks, notifications, spawn, thread_settling
from golem.backends import claude_hooks, registry, t3

GATE_TIMEOUT_SECONDS = 300
HOOK_GATE_TIMEOUT_SECONDS = 20


def gate_input_json(task_id: str, task: ledger.Task) -> str:
    transcript_path = next(iter(registry.task_backend(task).transcript_paths(task)), None)
    return json.dumps(
        {
            "task_id": task_id,
            "label": task.get("label"),
            "session_id": task["session_id"],
            "directory": ledger.task_directory(task),
            "started_at": task.get("started_at"),
            "exit_code": task.get("returncode"),
            "result": task.get("result"),
            "transcript_path": None if transcript_path is None else str(transcript_path),
        }
    )


def gate_stop_reason(
    task_id: str, task: ledger.Task, timeout_seconds: int | None = None
) -> str | None:
    gate = task.get("gate")
    if gate is None:
        return None
    if timeout_seconds is None:
        timeout_seconds = GATE_TIMEOUT_SECONDS
    stop_reason, _ = spawn.shell_command_outcome(
        gate, task_id, "gate", task, gate_input_json(task_id, task), timeout_seconds
    )
    return stop_reason


def run_pending_gate(task_id: str) -> None:
    tasks = ledger.load_tasks()
    if not chains.is_gate_pending(tasks, task_id):
        return
    stop_reason = gate_stop_reason(task_id, tasks[task_id])
    if stop_reason is None:
        return
    with ledger.locked_tasks() as locked_tasks_by_id:
        current = locked_tasks_by_id.get(task_id)
        if current is None:
            return
        if current.get("status") != ledger.STATUS_FINISHED:
            return
        current["status"] = ledger.STATUS_BLOCKED
        current["gate_stop_reason"] = stop_reason
        directory = ledger.task_directory(current)
        stopped_task = current.copy()
    claude_hooks.sync_hooks(directory)
    notifications.notify_task(task_id, stopped_task, notifications.OUTCOME_BLOCKED)


def continue_task(task_id: str, *, is_forced: bool) -> int:
    task = ledger.existing_task(ledger.load_tasks(), task_id)
    if t3.is_waiting_for_answer(task):
        raise SystemExit(
            f"golem: task is waiting for an answer in T3 Code; golem finishes it after you answer: "
            f"{task_id}"
        )
    if "gate_stop_reason" not in task or task["status"] != ledger.STATUS_BLOCKED:
        raise SystemExit(f"golem: task is not stopped at a gate: {task_id}")
    if not is_forced:
        directory_lock_file = locks.acquire_task_directory_lock(task)
        if directory_lock_file is None:
            raise SystemExit(f"golem: directory is busy: {task_id}")
        try:
            stop_reason = gate_stop_reason(task_id, task)
        finally:
            locks.release_lock(directory_lock_file)
        if stop_reason is not None:
            with ledger.locked_tasks() as tasks:
                stopped_task = ledger.existing_task(tasks, task_id)
                if "gate_stop_reason" in stopped_task:
                    stopped_task["gate_stop_reason"] = stop_reason
            print(stop_reason, file=sys.stderr)
            return 1
    if not release_gate_stop(task_id):
        raise SystemExit(f"golem: task is not stopped at a gate: {task_id}")
    return 0


def release_gate_stop(task_id: str, result: str | None = None) -> bool:
    with ledger.locked_tasks() as tasks:
        task = tasks.get(task_id)
        if task is None:
            return False
        if "gate_stop_reason" not in task or task["status"] != ledger.STATUS_BLOCKED:
            return False
        del task["gate_stop_reason"]
        if result is not None:
            task["result"] = result
        task["status"] = ledger.STATUS_FINISHED
        task["finished_at"] = datetime.now(UTC).isoformat()
        task["gate_released"] = True
        thread_settling.mark_parent_pending(tasks, task)
    spawn.start_task_executor(task_id, task)
    return True


def read_hook_payload() -> ledger.JsonObject:
    try:
        payload = ledger.json_object(ledger.parse_json(sys.stdin.read()))
    except ValueError:
        return {}
    return payload or {}


def non_empty_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def session_task_id(tasks: ledger.Tasks, session_id: str | None) -> str | None:
    if session_id is None:
        return None
    return next(
        (
            task_id
            for task_id, task in tasks.items()
            if session_id in {task.get("session_id"), task.get("native_session_id")}
        ),
        None,
    )


def hook_stop() -> int:
    tasks = ledger.load_tasks()
    payload = read_hook_payload()
    task_id = session_task_id(tasks, non_empty_string(payload.get("session_id")))
    if task_id is None:
        return 0
    task = tasks[task_id]
    next_ids = chains.waiting_dependent_ids(tasks, task_id)
    if "gate_stop_reason" not in task or not next_ids or t3.is_waiting_for_answer(task):
        return 0
    reply = non_empty_string(payload.get("last_assistant_message"))
    if reply is not None:
        task = task.copy()
        task["result"] = reply
    directory_lock_file = locks.acquire_task_directory_lock(task)
    if directory_lock_file is None:
        return 0
    try:
        stop_reason = gate_stop_reason(task_id, task, HOOK_GATE_TIMEOUT_SECONDS)
    finally:
        locks.release_lock(directory_lock_file)
    if stop_reason is not None:
        return 0
    if not release_gate_stop(task_id, reply):
        return 0
    print(json.dumps({"systemMessage": f"golem: continuing chain with {next_ids[0]}"}))
    return 0


def hook_pre_tool_use() -> int:
    tasks = ledger.load_tasks()
    task_id = session_task_id(tasks, non_empty_string(read_hook_payload().get("session_id")))
    if task_id is None:
        return 0
    running_ids = chains.descendant_ids_with_status(tasks, task_id, {ledger.STATUS_RUNNING})
    if not running_ids:
        return 0
    reason = f"golem is running {running_ids[0]}; wait for it to finish"
    output = {
        "hookSpecificOutput": {
            "hookEventName": claude_hooks.HOOK_EVENT_PRE_TOOL_USE,
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    print(json.dumps(output))
    return 0


def run_pending_gate_under_directory_lock(task_id: str) -> bool:
    tasks = ledger.load_tasks()
    if not chains.is_gate_pending(tasks, task_id):
        return True
    directory_lock_file = locks.acquire_task_directory_lock(tasks[task_id])
    if directory_lock_file is None:
        return False
    try:
        run_pending_gate(task_id)
    finally:
        locks.release_lock(directory_lock_file)
    return True
