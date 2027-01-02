import json
import os
import subprocess
import tempfile
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast, overload

if TYPE_CHECKING:
    import io
    from collections.abc import Callable
    from pathlib import Path

from golem import accounts, ledger, progress_log, t3_code, task_processes
from golem.backends import antigravity, claude, codex, common
from golem.worktrees import task_directories

NAME: str = "T3 Code"
PROVIDER_ARGUMENT = "--provider"
MODEL_ARGUMENT = "--model"
EFFORT_ARGUMENT = "--effort"
PERMISSION_MODE_ARGUMENT = "--permission-mode"
SUPPORTED_ARGUMENTS = {PROVIDER_ARGUMENT, MODEL_ARGUMENT, EFFORT_ARGUMENT, PERMISSION_MODE_ARGUMENT}
PROJECTION_POLL_SECONDS = 2
RESTART_CONTINUATION_WAIT_SECONDS = 300
RUN_INTERRUPT_REQUEST_ITEM_TYPE = "run_interrupt_request"
UNRETRIED_FAILURE_CLASSES = {"usage_limit", "permission_error", "validation_error"}
ANSWER_POLL_SECONDS = 10
TOKEN_REISSUE_SECONDS = 60 * 60
EXIT_WAITING_FOR_ANSWER = 2
WAITING_FOR_ANSWER_REASON = "waiting for an answer in T3 Code"
TERMINAL_ITEM_STATUSES = {"completed", "failed", "cancelled", "interrupted"}
TERMINAL_RUN_STATUSES = {*TERMINAL_ITEM_STATUSES, "rolled_back"}
COMPLETED_STATUS = "completed"
SUBAGENT_ITEM_TYPE = "subagent"
SESSION_ENDED_STATUSES = {"stopped", "error"}
SESSION_STOPPED_REASON = "T3 Code stopped the session before its subagents finished"
THREAD_MISSING_REASON = "the T3 Code thread no longer exists"
NO_RUN_REASON = "the T3 Code thread has no run"
USAGE_LIMIT_FAILURE_CLASS = "usage_limit"
USED_UP_REASON = "the Antigravity usage limit was reached"
LOST_WATCH_OUTCOME = common.RunOutcome(1, None, is_usage_limit=False, is_watch_lost=True)


@dataclass(frozen=True)
class ThreadArguments:
    provider: str
    model: str | None
    effort: str | None

    @property
    def driver(self) -> str:
        return t3_code.INSTANCE_IDS[self.provider]

    @property
    def model_or_default(self) -> str:
        return self.model or t3_code.default_model(self.driver)


def thread_arguments(agent_args: list[str]) -> ThreadArguments:
    values: dict[str, str] = {}
    remaining_args = iter(agent_args)
    for argument in remaining_args:
        name, separator, value = argument.partition("=")
        if name not in SUPPORTED_ARGUMENTS:
            raise SystemExit(f"golem: T3 Code argument is not supported: {argument}")
        if not separator:
            value = next(remaining_args, "")
        if not value or value.startswith("-"):
            raise SystemExit(f"golem: {name} needs a value")
        values[name] = value
    provider = values.get(PROVIDER_ARGUMENT, ledger.BACKEND_CLAUDE)
    if provider not in t3_code.INSTANCE_IDS:
        raise SystemExit(
            f"golem: {PROVIDER_ARGUMENT} must be one of {', '.join(t3_code.INSTANCE_IDS)}, "
            f"got: {provider}"
        )
    return ThreadArguments(provider, values.get(MODEL_ARGUMENT), values.get(EFFORT_ARGUMENT))


def provider_id(agent_args: list[str]) -> str:
    return thread_arguments(agent_args).provider


def requested_model(agent_args: list[str]) -> str:
    arguments = thread_arguments(agent_args)
    return t3_code.model_slug(arguments.driver, arguments.model_or_default)


def is_antigravity_task(task: ledger.Task) -> bool:
    return (
        task["backend"] == ledger.BACKEND_T3
        and provider_id(task["agent_args"]) == ledger.BACKEND_ANTIGRAVITY
    )


def antigravity_usage_pool(
    agent_args: list[str], recorded_model: str | None
) -> antigravity.UsagePool:
    return antigravity.model_usage_pool(recorded_model or requested_model(agent_args))


def validate_run_arguments(agent_args: list[str]) -> None:
    arguments = thread_arguments(agent_args)
    if arguments.effort is None:
        return
    model = arguments.model_or_default
    levels = t3_code.effort_levels(arguments.driver, model)
    if levels is None or arguments.effort in levels:
        return
    if not levels:
        raise SystemExit(f"golem: {model} does not offer {EFFORT_ARGUMENT}")
    raise SystemExit(
        f"golem: {model} does not offer {EFFORT_ARGUMENT} {arguments.effort}; "
        f"choose from: {', '.join(levels)}"
    )


def is_waiting_for_answer(task: ledger.Task) -> bool:
    return (
        task["backend"] == ledger.BACKEND_T3
        and task["status"] == ledger.STATUS_BLOCKED
        and task.get("gate_stop_reason") == WAITING_FOR_ANSWER_REASON
    )


def is_session_waiting_for_answer(tasks: ledger.Tasks, task_id: str, session_id: str) -> bool:
    task = tasks.get(task_id)
    return task is not None and task["session_id"] == session_id and is_waiting_for_answer(task)


def is_watch_resumable(task: ledger.Task) -> bool:
    return (
        task["backend"] == ledger.BACKEND_T3
        and task["status"] == ledger.STATUS_RUNNING
        and "t3_code_thread_id" in task
    )


def is_session_watch_resumable(tasks: ledger.Tasks, task_id: str, session_id: str) -> bool:
    task = tasks.get(task_id)
    return task is not None and task["session_id"] == session_id and is_watch_resumable(task)


def conversation_id(task: ledger.Task) -> str:
    return f"golem:{ledger.BACKEND_T3}:{task['session_id']}"


def transcript_paths(task: ledger.Task) -> list[Path]:
    native_session_id = task.get("native_session_id")
    if native_session_id is None:
        return []
    provider = provider_id(task["agent_args"])
    if provider == ledger.BACKEND_CLAUDE:
        return claude.session_transcript_paths(native_session_id)
    if provider == ledger.BACKEND_ANTIGRAVITY:
        return t3_code.antigravity_transcript_paths(native_session_id)
    return codex.session_transcript_paths(task, native_session_id)


def create_thread(
    task_id: str,
    task: ledger.Task,
    thread_id: str,
    origin: str,
    token: str,
    instance: t3_code.ClaudeInstance | None,
) -> None:
    arguments = thread_arguments(task["agent_args"])
    driver = arguments.driver
    model = arguments.model_or_default
    t3_code.dispatch_command(
        origin,
        token,
        t3_code.thread_create_command(
            origin,
            token,
            task,
            thread_id,
            t3_code.thread_instance_id(driver, instance),
            model,
            task_id=task_id,
            model_options=t3_code.model_options(driver, model, arguments.effort),
        ),
    )
    common.record_session_field(task_id, task["session_id"], "t3_code_thread_id", thread_id)
    if arguments.provider == ledger.BACKEND_ANTIGRAVITY:
        # T3 Code's Antigravity turns don't say which model they ran on.
        slug = t3_code.model_slug(driver, model)
        common.record_session_field(task_id, task["session_id"], "model", slug)


def turn_item_progress(item: ledger.JsonObject) -> str | None:
    item_type = item.get("type")
    if item_type == "assistant_message":
        text = item.get("text")
        return text if isinstance(text, str) and item.get("streaming") is not True else None
    if item_type == "command_execution":
        return common.tool_call_progress("command", item.get("input"))
    if item_type == "file_change":
        paths = [change.get("path") for change in t3_code.json_objects(item.get("changes"))]
        changed_paths = " ".join(path for path in paths if isinstance(path, str))
        return common.tool_call_progress("file_change", changed_paths or item.get("fileName"))
    if item_type == "web_search":
        patterns = item.get("patterns")
        first_pattern = (
            cast("list[object]", patterns)[0] if isinstance(patterns, list) and patterns else None
        )
        return common.tool_call_progress("web_search", first_pattern)
    if item_type == "file_search":
        return common.tool_call_progress("file_search", item.get("pattern"))
    tool_name = item.get("toolName")
    if item_type == "dynamic_tool" and isinstance(tool_name, str):
        return common.tool_call_progress(tool_name, item.get("input"))
    return None


def projection_native_session_id(projection: ledger.JsonObject) -> str | None:
    thread = cast("ledger.JsonObject", projection["thread"])
    provider_threads = [
        provider_thread
        for provider_thread in t3_code.json_objects(projection.get("providerThreads"))
        if isinstance(provider_thread.get("nativeThreadRef"), dict)
    ]
    active_thread = next(
        (
            provider_thread
            for provider_thread in provider_threads
            if provider_thread.get("id") == thread.get("activeProviderThreadId")
        ),
        next(iter(provider_threads), None),
    )
    if active_thread is None:
        return None
    native_id = cast("ledger.JsonObject", active_thread["nativeThreadRef"]).get("nativeId")
    return native_id if isinstance(native_id, str) else None


def projection_model(projection: ledger.JsonObject, previous_turn_count: int) -> str | None:
    turns = t3_code.json_objects(projection.get("providerTurns"))[previous_turn_count:]
    models = [turn.get("model") for turn in turns]
    return next((model for model in reversed(models) if isinstance(model, str)), None)


@dataclass
class ThreadWatcher:
    task_id: str
    session_id: str
    thread_id: str
    origin: str
    record_progress: Callable[[str], None]
    token: str
    token_issued_at: float
    native_session_id: str | None = None
    model: str | None = None
    previous_turn_count: int = 0
    previous_item_ids: set[str] = field(default_factory=set)
    run_items: dict[str, ledger.JsonObject] = field(default_factory=dict)
    recorded_item_ids: set[str] = field(default_factory=set)
    run_id: str | None = None
    previous_run_ordinal: int | None = None
    is_title_request_pending: bool = False

    def current_token(self) -> str:
        now = time.time()
        if now - self.token_issued_at >= TOKEN_REISSUE_SECONDS:
            self.token = t3_code.issue_token()
            self.token_issued_at = now
        return self.token

    def projection(self) -> ledger.JsonObject:
        return t3_code.thread_projection(self.origin, self.current_token(), self.thread_id)

    def skip_previous_items(self, ended_by: datetime | None = None) -> None:
        with suppress(*t3_code.T3_CODE_ERRORS):
            projection = self.projection()
            if ended_by is None:
                self.previous_turn_count = len(
                    t3_code.json_objects(projection.get("providerTurns"))
                )
                latest_run = t3_code.latest_run(projection)
                ordinal = 0 if latest_run is None else latest_run.get("ordinal")
                self.previous_run_ordinal = ordinal if isinstance(ordinal, int) else None
            items = t3_code.json_objects(projection.get("turnItems"))
            self.previous_item_ids = {
                cast("str", item["id"])
                for item in items
                if ended_by is None or is_item_ended_by(item, ended_by)
            }

    def is_run_after_message(self, run: ledger.JsonObject) -> bool:
        ordinal = run.get("ordinal")
        return (
            self.previous_run_ordinal is not None
            and isinstance(ordinal, int)
            and ordinal > self.previous_run_ordinal
        )

    def poll(self) -> ledger.JsonObject | None:
        with suppress(*t3_code.T3_CODE_ERRORS):
            projection = self.projection()
            self.request_generated_title(projection)
            for item in t3_code.json_objects(projection.get("turnItems")):
                item_id = cast("str", item["id"])
                if item_id in self.previous_item_ids:
                    continue
                self.run_items[item_id] = item
                if item_id in self.recorded_item_ids or item.get("status") not in (
                    TERMINAL_ITEM_STATUSES
                ):
                    continue
                self.recorded_item_ids.add(item_id)
                if progress := turn_item_progress(item):
                    self.record_progress(progress)
            native_session_id = projection_native_session_id(projection)
            if native_session_id is not None and native_session_id != self.native_session_id:
                common.record_session_field(
                    self.task_id, self.session_id, "native_session_id", native_session_id
                )
                self.native_session_id = native_session_id
            model = projection_model(projection, self.previous_turn_count)
            if model is not None and model != self.model:
                common.record_session_field(self.task_id, self.session_id, "model", model)
                self.model = model
            return projection
        return None

    def is_origin_changed(self) -> bool:
        try:
            return t3_code.server_origin() != self.origin
        except t3_code.T3_CODE_ERRORS:
            return True

    def request_generated_title(self, projection: ledger.JsonObject) -> None:
        # T3 Code titles from the thread's messages and produces nothing while it has none.
        if not self.is_title_request_pending or not any(
            item.get("type") == "user_message"
            for item in t3_code.json_objects(projection.get("turnItems"))
        ):
            return
        self.is_title_request_pending = False
        self.update_thread_metadata({"regenerateTitle": True})

    def is_task_running(self) -> bool:
        return ledger.is_session_running(ledger.load_tasks(), self.task_id, self.session_id)

    def last_failed_error(self) -> ledger.JsonObject:
        failed_errors = [
            item
            for item in self.run_items.values()
            if item.get("type") == "error"
            and item.get("status") == "failed"
            and self.run_id in (None, item.get("runId"))
        ]
        return failed_errors[-1] if failed_errors else {}

    def last_failure(self) -> ledger.JsonObject:
        failure = self.last_failed_error().get("failure")
        return cast("ledger.JsonObject", failure) if isinstance(failure, dict) else {}

    def disable_auto_resume(self) -> None:
        if self.last_failure().get("class") != USAGE_LIMIT_FAILURE_CLASS:
            return
        # golem resumes the thread itself, so T3 Code's auto-resume would send a second turn.
        limit_recovery = {
            "runId": self.last_failed_error().get("runId"),
            "resetAt": self.last_failure().get("resetAt"),
            "autoResume": False,
        }
        self.update_thread_metadata({"limitRecovery": limit_recovery})

    def update_thread_metadata(self, fields: ledger.JsonObject) -> None:
        with suppress(*t3_code.T3_CODE_ERRORS):
            t3_code.dispatch_command(
                self.origin,
                self.current_token(),
                {
                    "type": "thread.metadata.update",
                    "commandId": str(uuid.uuid4()),
                    "threadId": self.thread_id,
                    **fields,
                },
            )


def task_thread_watcher(
    task_id: str,
    task: ledger.Task,
    thread_id: str,
    origin: str,
    token: str,
    record_progress: Callable[[str], None],
    *,
    is_title_request_pending: bool = False,
) -> ThreadWatcher:
    return ThreadWatcher(
        task_id,
        task["session_id"],
        thread_id,
        origin,
        record_progress,
        native_session_id=task.get("native_session_id"),
        token=token,
        token_issued_at=time.time(),
        is_title_request_pending=is_title_request_pending,
    )


def send_message(
    task: ledger.Task,
    thread_id: str,
    watcher: ThreadWatcher,
    lock_file_descriptors: tuple[int, ...],
) -> tuple[int, str, str]:
    message = (
        common.USAGE_LIMIT_RESUME_PROMPT if common.is_usage_limit_resume(task) else task["prompt"]
    )
    # Files, not pipes: a long reply would fill a pipe while golem polls the projection.
    with (
        tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as stdout_file,
        tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as stderr_file,
    ):
        process = subprocess.Popen(
            [str(t3_code.t3_cli_path()), "thread", "send", thread_id, "-", "--wait", "--json"],
            cwd=ledger.task_directory(task),
            stdin=subprocess.PIPE,
            stdout=stdout_file,
            stderr=stderr_file,
            encoding="utf-8",
            pass_fds=lock_file_descriptors,
        )
        with task_processes.recorded_process(
            watcher.task_id, task["session_id"], task_processes.FIELD_AGENT_PID, process
        ):
            try:
                standard_input = cast("io.TextIOWrapper", process.stdin)
                with suppress(BrokenPipeError):
                    standard_input.write(message)
                with suppress(BrokenPipeError):
                    standard_input.close()
                while True:
                    try:
                        returncode = process.wait(timeout=PROJECTION_POLL_SECONDS)
                        break
                    except subprocess.TimeoutExpired:
                        watcher.poll()
            except BaseException:
                process.kill()
                process.wait()
                raise
        stdout_file.seek(0)
        stderr_file.seek(0)
        return returncode, stdout_file.read(), stderr_file.read()


def parsed_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def is_item_ended_by(item: ledger.JsonObject, ended_by: datetime) -> bool:
    if item.get("status") not in TERMINAL_ITEM_STATUSES:
        return False
    ended_at = parsed_timestamp(item.get("completedAt") or item.get("updatedAt"))
    return ended_at is None or ended_at <= ended_by


def send_output(stdout: str) -> ledger.JsonObject:
    try:
        parsed_output = cast("object", json.loads(stdout))
    except json.JSONDecodeError:
        return {}
    return cast("ledger.JsonObject", parsed_output) if isinstance(parsed_output, dict) else {}


def waiting_outcome(reply_text: str | None) -> common.RunOutcome:
    return common.RunOutcome(
        EXIT_WAITING_FOR_ANSWER,
        reply_text,
        is_usage_limit=False,
        stop_reason=WAITING_FOR_ANSWER_REASON,
    )


def failed_run_outcome(
    returncode: int, failure: ledger.JsonObject, *messages: object
) -> common.RunOutcome:
    result = next((text for text in messages if isinstance(text, str) and text), None)
    is_usage_limit = failure.get("class") == USAGE_LIMIT_FAILURE_CLASS
    return common.RunOutcome(
        returncode,
        result,
        is_usage_limit,
        reset_time=parsed_timestamp(failure.get("resetAt")) if is_usage_limit else None,
    )


def send_outcome(
    returncode: int, output: ledger.JsonObject, stdout: str, stderr: str, watcher: ThreadWatcher
) -> common.RunOutcome:
    reply = output.get("reply")
    reply_text = reply if isinstance(reply, str) else None
    if returncode == 0:
        return common.RunOutcome(returncode, reply_text, is_usage_limit=False)
    if returncode == EXIT_WAITING_FOR_ANSWER:
        return waiting_outcome(reply_text)
    failure = watcher.last_failure()
    return failed_run_outcome(
        returncode,
        failure,
        output.get("error"),
        failure.get("message"),
        stderr.strip(),
        stdout.strip(),
    )


def has_active_run(run: ledger.JsonObject | None) -> bool:
    return run is not None and run.get("status") not in TERMINAL_RUN_STATUSES


def run_items(projection: ledger.JsonObject, run: ledger.JsonObject) -> list[ledger.JsonObject]:
    return [
        item
        for item in t3_code.json_objects(projection.get("turnItems"))
        if item.get("runId") == run.get("id")
    ]


def is_continuation_start_retried(projection: ledger.JsonObject, run: ledger.JsonObject) -> bool:
    if run.get("status") != "failed" or run.get("restartContinuationOfRunId") is None:
        return False
    if any(
        turn.get("runAttemptId") == run.get("activeAttemptId")
        for turn in t3_code.json_objects(projection.get("providerTurns"))
    ):
        return False
    failures = [ledger.json_object(item.get("failure")) for item in run_items(projection, run)]
    return not any(
        failure is not None and failure.get("class") in UNRETRIED_FAILURE_CLASSES
        for failure in failures
    )


def is_awaiting_restart_continuation(
    projection: ledger.JsonObject, run: ledger.JsonObject | None
) -> bool:
    thread = ledger.json_object(projection.get("thread")) or {}
    if run is None or thread.get("deletedAt") is not None:
        return False
    if run.get("status") == t3_code.CANCELLED_RUN_STATUS:
        return not any(
            item.get("type") == RUN_INTERRUPT_REQUEST_ITEM_TYPE
            for item in run_items(projection, run)
        )
    return is_continuation_start_retried(projection, run)


def has_unfinished_subagent_work(
    projection: ledger.JsonObject, run: ledger.JsonObject | None
) -> bool:
    if run is None:
        return False
    subagents = [
        item
        for item in t3_code.json_objects(projection.get("turnItems"))
        if item.get("type") == SUBAGENT_ITEM_TYPE
    ]
    if any(item.get("status") not in TERMINAL_ITEM_STATUSES for item in subagents):
        return True
    run_ended_at = parsed_timestamp(run.get("completedAt"))
    if run_ended_at is None:
        return False
    subagent_ended_times = [
        parsed_timestamp(item.get("completedAt") or item.get("updatedAt")) for item in subagents
    ]
    return any(
        ended_at is not None and ended_at > run_ended_at for ended_at in subagent_ended_times
    )


def is_session_ended(projection: ledger.JsonObject) -> bool:
    sessions = t3_code.json_objects(projection.get("providerSessions"))
    return all(session.get("status") in SESSION_ENDED_STATUSES for session in sessions)


def is_request_pending(projection: ledger.JsonObject) -> bool:
    return any(
        request.get("status") == "pending"
        for request in t3_code.json_objects(projection.get("runtimeRequests"))
    )


def is_agent_working(projection: ledger.JsonObject) -> bool:
    run = t3_code.latest_run_not_cancelled_before_start(projection)
    return not is_request_pending(projection) and (
        has_active_run(run) or has_unfinished_subagent_work(projection, run)
    )


def last_reply(projection: ledger.JsonObject, run: ledger.JsonObject | None) -> str | None:
    if run is None:
        return None
    replies = [
        turn_item_progress(item)
        for item in t3_code.json_objects(projection.get("turnItems"))
        if item.get("type") == "assistant_message" and item.get("runId") == run.get("id")
    ]
    return next((reply for reply in reversed(replies) if reply is not None), None)


def latest_run_outcome(
    outcome: common.RunOutcome | None,
    projection: ledger.JsonObject,
    run: ledger.JsonObject | None,
    watcher: ThreadWatcher,
) -> common.RunOutcome | None:
    if run is None:
        return outcome
    is_send_outcome_final = (
        run.get("id") == watcher.run_id
        if watcher.run_id is not None
        else not watcher.is_run_after_message(run)
    )
    if outcome is not None and is_send_outcome_final:
        return outcome
    watcher.run_id = cast("str | None", run.get("id"))
    if run.get("status") == COMPLETED_STATUS:
        fallback_result = None if outcome is None else outcome.result
        return common.RunOutcome(
            0, last_reply(projection, run) or fallback_result, is_usage_limit=False
        )
    failure = watcher.last_failure()
    return failed_run_outcome(1, failure, failure.get("message"), run.get("status"))


def is_sent_run_cancelled_before_start(
    projection: ledger.JsonObject, watcher: ThreadWatcher
) -> bool:
    return any(
        run.get("id") == watcher.run_id and t3_code.is_cancelled_before_start(run)
        for run in t3_code.json_objects(projection.get("runs"))
    )


@overload
def wait_for_quiet_thread(
    outcome: common.RunOutcome, watcher: ThreadWatcher, projection: ledger.JsonObject | None
) -> common.RunOutcome: ...


@overload
def wait_for_quiet_thread(
    outcome: None, watcher: ThreadWatcher, projection: ledger.JsonObject | None
) -> common.RunOutcome | None: ...


def wait_for_quiet_thread(
    outcome: common.RunOutcome | None,
    watcher: ThreadWatcher,
    projection: ledger.JsonObject | None,
) -> common.RunOutcome | None:
    # T3 Code runs a subagent's follow-up in a new run, which `thread send --wait` doesn't follow.
    # Without a send outcome, the latest run's outcome is the result.
    continuation_deadline: float | None = None
    while True:
        if projection is not None:
            if is_sent_run_cancelled_before_start(projection, watcher):
                return outcome
            run = t3_code.latest_run_not_cancelled_before_start(projection)
            if is_request_pending(projection):
                return waiting_outcome(last_reply(projection, run))
            is_active = has_active_run(run)
            # T3 Code cancels unfinished runs when its server stops or starts, then continues
            # them in a new run if its continue-after-restart setting is on, retrying failed starts.
            if not is_awaiting_restart_continuation(projection, run):
                continuation_deadline = None
            else:
                if continuation_deadline is None:
                    continuation_deadline = time.monotonic() + RESTART_CONTINUATION_WAIT_SECONDS
                is_active = time.monotonic() < continuation_deadline
            if not is_active and not has_unfinished_subagent_work(projection, run):
                return latest_run_outcome(outcome, projection, run, watcher)
            if not is_active and is_session_ended(projection):
                return failed_outcome(SESSION_STOPPED_REASON)
        if not t3_code.is_running() or (projection is None and watcher.is_origin_changed()):
            return LOST_WATCH_OUTCOME
        if not watcher.is_task_running():
            return outcome
        time.sleep(PROJECTION_POLL_SECONDS)
        projection = watcher.poll()


def usage_checked_outcome(outcome: common.RunOutcome, watcher: ThreadWatcher) -> common.RunOutcome:
    """Turn an Antigravity task's failure into a usage limit when its pool is used up."""
    if (
        outcome.returncode == 0
        or outcome.is_watch_lost
        or outcome.stop_reason is not None
        or outcome.reset_time is not None
    ):
        return outcome
    task = ledger.load_tasks().get(watcher.task_id)
    if task is None or not watcher.is_task_running() or not is_antigravity_task(task):
        return outcome
    try:
        pool = antigravity_usage_pool(task["agent_args"], task.get("model"))
        reset_time = pool.used_up_reset_time(os.environ.copy())
    except SystemExit as error:
        return replace(outcome, result="\n\n".join(filter(None, [outcome.result, str(error)])))
    if reset_time is None:
        return outcome
    return replace(
        outcome,
        result=outcome.result or USED_UP_REASON,
        is_usage_limit=True,
        reset_time=reset_time,
    )


def failed_outcome(message: str) -> common.RunOutcome:
    return common.RunOutcome(1, message, is_usage_limit=False)


def run(
    task_id: str, task: ledger.Task, lock_file_descriptors: tuple[int, ...]
) -> common.RunOutcome:
    session_id = task["session_id"]
    thread_id = conversation_id(task)
    is_new_thread = False
    with progress_log.progress_writer(session_id) as record_progress:
        if error := task_directories.prepare_worktree(task_id, task):
            return failed_outcome(error)
        cli_path = t3_code.t3_cli_path()
        if not cli_path.exists():
            return failed_outcome(f"golem: T3 Code is not installed: {cli_path} not found")
        instance = accounts.t3_claude_instance(task.get("account"))
        try:
            t3_code.ensure_app_running()
            origin = t3_code.server_origin()
            token = t3_code.issue_token()
            if instance is not None:
                t3_code.upsert_claude_instance(origin, token, instance)
            if not common.is_usage_limit_resume(task) and not t3_code.is_thread_present(thread_id):
                create_thread(task_id, task, thread_id, origin, token, instance)
                is_new_thread = True
        except t3_code.T3_CODE_ERRORS as error:
            return failed_outcome(
                f"golem: T3 Code {t3_code.version()} could not run thread {thread_id}: {error}"
            )
        watcher = task_thread_watcher(
            task_id,
            task,
            thread_id,
            origin,
            token,
            record_progress,
            is_title_request_pending=is_new_thread,
        )
        if is_new_thread:
            watcher.previous_run_ordinal = 0
        watcher.skip_previous_items()
        returncode, stdout, stderr = send_message(task, thread_id, watcher, lock_file_descriptors)
        if returncode not in {0, EXIT_WAITING_FOR_ANSWER} and not t3_code.is_running():
            return LOST_WATCH_OUTCOME
        output = send_output(stdout)
        run_id = output.get("runId")
        watcher.run_id = run_id if isinstance(run_id, str) else None
        first_projection = watcher.poll()
        outcome = send_outcome(returncode, output, stdout, stderr, watcher)
        is_thread_readable = first_projection is not None or t3_code.is_running()
        if is_thread_readable and returncode != EXIT_WAITING_FOR_ANSWER:
            outcome = wait_for_quiet_thread(outcome, watcher, first_projection)
        # A resumed task only tells the agent to continue, so T3 Code must have the prompt.
        if watcher.run_id is not None:
            outcome = usage_checked_outcome(outcome, watcher)
    if outcome.is_usage_limit:
        watcher.disable_auto_resume()
    return outcome


def mark_answered_task_running(task_id: str, session_id: str) -> bool:
    with ledger.locked_tasks() as tasks:
        if not is_session_waiting_for_answer(tasks, task_id, session_id):
            return False
        task = tasks[task_id]
        task["status"] = ledger.STATUS_RUNNING
        task.pop("gate_stop_reason", None)
        return True


def resumed_watch_outcome(
    task_id: str,
    task: ledger.Task,
    watch: Callable[[ThreadWatcher], common.RunOutcome | None],
    unwatchable_outcome: common.RunOutcome | None,
) -> common.RunOutcome | None:
    if not t3_code.is_running():
        return unwatchable_outcome
    try:
        origin = t3_code.server_origin()
        token = t3_code.issue_token()
    except t3_code.T3_CODE_ERRORS:
        return unwatchable_outcome
    session_id = task["session_id"]
    thread_id = task.get("t3_code_thread_id") or conversation_id(task)
    progress_path = progress_log.progress_path(session_id)
    progress_recorded_at = (
        datetime.fromtimestamp(progress_path.stat().st_mtime, UTC)
        if progress_path.exists()
        else None
    )
    with progress_log.progress_writer(session_id) as record_progress:
        watcher = task_thread_watcher(task_id, task, thread_id, origin, token, record_progress)
        if progress_recorded_at is not None:
            watcher.skip_previous_items(progress_recorded_at)
        outcome = watch(watcher)
    if outcome is not None and outcome.is_usage_limit:
        watcher.disable_auto_resume()
    return outcome


def answered_thread_outcome(watcher: ThreadWatcher) -> common.RunOutcome | None:
    projection = watcher.poll()
    while projection is not None and is_request_pending(projection):
        if not is_session_waiting_for_answer(
            ledger.load_tasks(), watcher.task_id, watcher.session_id
        ):
            return None
        time.sleep(ANSWER_POLL_SECONDS)
        projection = watcher.poll()
    if projection is None or not mark_answered_task_running(watcher.task_id, watcher.session_id):
        return None
    outcome = wait_for_quiet_thread(None, watcher, projection)
    return None if outcome is None else usage_checked_outcome(outcome, watcher)


def running_thread_outcome(watcher: ThreadWatcher) -> common.RunOutcome | None:
    projection = watcher.poll()
    if projection is None:
        if t3_code.is_thread_missing(watcher.thread_id):
            return failed_outcome(THREAD_MISSING_REASON)
        return LOST_WATCH_OUTCOME
    if t3_code.latest_run_not_cancelled_before_start(projection) is None:
        return failed_outcome(NO_RUN_REASON)
    outcome = wait_for_quiet_thread(None, watcher, projection)
    return None if outcome is None else usage_checked_outcome(outcome, watcher)


def watch_waiting_thread(task_id: str, task: ledger.Task) -> common.RunOutcome | None:
    return resumed_watch_outcome(task_id, task, answered_thread_outcome, None)


def watch_running_thread(task_id: str, task: ledger.Task) -> common.RunOutcome | None:
    """Return None when the task stopped running while watched."""
    return resumed_watch_outcome(task_id, task, running_thread_outcome, LOST_WATCH_OUTCOME)
