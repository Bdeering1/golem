import json
import time
from datetime import datetime
from pathlib import Path

import pytest

from golem import cli, launch_agent, ledger, locks, progress_log, spawn, t3_code
from golem.backends import claude, common, t3
from tests import support, t3_support

T3_REPLY = "fixed the thing"
NATIVE_SESSION_ID = "native-session"
COMMAND_ITEM = {
    "id": "command",
    "runId": "run",
    "status": "completed",
    "type": "command_execution",
    "input": "make test",
}
MESSAGE_ITEM = {
    "id": "message",
    "runId": "run",
    "status": "completed",
    "type": "assistant_message",
    "text": T3_REPLY,
}
USAGE_LIMIT_RESET_AT = "2030-01-01T10:00:00.000Z"
USAGE_LIMIT_ITEM = {
    "id": "usage-limit",
    "runId": "run",
    "status": "failed",
    "type": "error",
    "failure": {
        "class": "usage_limit",
        "message": "usage limit reached",
        "resetAt": USAGE_LIMIT_RESET_AT,
    },
}
FIRST_RUN_ID = "run"
LATER_RUN_ID = "later-run"
LATER_REPLY = "finished after the subagent"
STARTED_AT = "2030-01-01T10:00:00.000Z"
FIRST_RUN_ENDED_AT = "2030-01-01T10:01:00.000Z"
SUBAGENT_ENDED_AT = "2030-01-01T10:02:00.000Z"
LATER_RUN_ENDED_AT = "2030-01-01T10:03:00.000Z"
READY_SESSION = {"id": "session", "status": "ready"}
FIRST_RUN_ENDED = {
    "id": FIRST_RUN_ID,
    "ordinal": 1,
    "status": "completed",
    "startedAt": STARTED_AT,
    "completedAt": FIRST_RUN_ENDED_AT,
}
LATER_RUN = {"id": LATER_RUN_ID, "ordinal": 2, "startedAt": SUBAGENT_ENDED_AT}
LATER_RUN_ENDED = {**LATER_RUN, "status": "completed", "completedAt": LATER_RUN_ENDED_AT}
CANCELLED_QUEUED_RUN = {"id": "queued-run", "ordinal": 3, "status": "cancelled", "startedAt": None}
RUNNING_SUBAGENT = {
    "id": "subagent",
    "runId": FIRST_RUN_ID,
    "type": "subagent",
    "status": "running",
    "startedAt": STARTED_AT,
    "updatedAt": FIRST_RUN_ENDED_AT,
}
ENDED_SUBAGENT = {
    **RUNNING_SUBAGENT,
    "status": "completed",
    "completedAt": SUBAGENT_ENDED_AT,
    "updatedAt": SUBAGENT_ENDED_AT,
}
USER_MESSAGE_ITEM = {"id": "prompt", "runId": FIRST_RUN_ID, "type": "user_message"}
MAX_FOLLOW_UP_SLEEPS = 20
QUESTION = "Which branch?"
ANSWERED_REPLY = "pushed to the branch you chose"
PENDING_REQUEST = {"id": "request", "status": "pending"}
QUESTION_RUN = {"id": FIRST_RUN_ID, "ordinal": 1, "status": "waiting", "startedAt": STARTED_AT}
QUESTION_ITEM = {
    "id": "question",
    "runId": FIRST_RUN_ID,
    "status": "completed",
    "type": "assistant_message",
    "text": QUESTION,
    "completedAt": "2020-01-01T10:00:00.000Z",
}
ANSWERED_ITEM = {
    "id": "answered",
    "runId": FIRST_RUN_ID,
    "status": "completed",
    "type": "assistant_message",
    "text": ANSWERED_REPLY,
    "completedAt": FIRST_RUN_ENDED_AT,
}
CLAUDE_TRANSCRIPT = f".claude/projects/project/{NATIVE_SESSION_ID}.jsonl"
CODEX_TRANSCRIPT = (
    f".codex/sessions/2030/01/01/rollout-2030-01-01T10-00-00-{NATIVE_SESSION_ID}.jsonl"
)


def projection(*items: object, runs=(), sessions=(), turns=()):
    return {
        "runs": list(runs),
        "providerSessions": list(sessions),
        "providerTurns": list(turns),
        "thread": {"activeProviderThreadId": "provider-thread"},
        "providerThreads": [
            {
                "id": "provider-thread",
                "nativeThreadRef": {
                    "driver": "x",
                    "nativeId": NATIVE_SESSION_ID,
                    "strength": "strong",
                },
            }
        ],
        "turnItems": list(items),
    }


def write_send_result(
    server, exit_code, *, reply=None, error=None, run_id: str | None = FIRST_RUN_ID
):
    output = {"threadId": "thread", "runId": run_id, "status": "", "reply": reply, "error": error}
    (server.home / "send-output").write_text(json.dumps(output), encoding="utf-8")
    (server.home / "send-exit").write_text(str(exit_code), encoding="utf-8")


def execute(ledger_path, task_id=support.TASK_ID):
    task = support.read_task(ledger_path, task_id)
    cli.main(["_execute", task_id, task["session_id"]])
    return support.read_task(ledger_path, task_id)


def run_t3_task(ledger_path, *agent_args: str):
    command = ["run", support.PROMPT, "--backend", "t3", "--now"]
    assert cli.main([*command, "--", *agent_args]) == 0
    return execute(ledger_path)


@pytest.fixture
def t3_server(server, installed_launch_agent):
    server.projections.append(projection(COMMAND_ITEM, MESSAGE_ITEM))
    write_send_result(server, 0, reply=T3_REPLY)
    return server


def test_run_records_the_model_t3_code_ran(t3_server, ledger_path):
    turns = [{"model": "claude-opus-5"}, {"model": None}, {"model": "claude-opus-5-5"}]
    t3_server.projections[-1] = projection(COMMAND_ITEM, MESSAGE_ITEM, turns=turns)

    task = run_t3_task(ledger_path, "--model", "opus")

    assert task["model"] == "claude-opus-5-5"


def test_run_ignores_the_model_of_turns_before_its_message(t3_server, ledger_path):
    previous_turns = [{"model": "claude-sonnet-5-5"}]
    t3_server.projections[:] = [
        projection(turns=previous_turns),
        projection(COMMAND_ITEM, MESSAGE_ITEM, turns=previous_turns),
    ]

    task = run_t3_task(ledger_path)

    assert "model" not in task


@pytest.fixture
def follow_ups(t3_server, monkeypatch):
    sleep_count = 0

    def bounded_sleep(seconds: float) -> None:
        if seconds not in {t3.PROJECTION_POLL_SECONDS, t3.ANSWER_POLL_SECONDS}:
            return
        nonlocal sleep_count
        sleep_count += 1
        assert sleep_count < MAX_FOLLOW_UP_SLEEPS, "golem kept waiting on a quiet thread"

    monkeypatch.setattr(time, "sleep", bounded_sleep)
    return t3_server.follow_up_projections


@pytest.mark.parametrize(
    ("agent_args", "instance_id", "model", "options"),
    [
        pytest.param([], "claudeAgent", t3_support.CACHED_CLAUDE_MODEL, None, id="claude-default"),
        pytest.param(
            ["--provider", "codex"],
            "codex",
            t3_code.DEFAULT_MODELS["codex"],
            None,
            id="codex-default",
        ),
        pytest.param(
            ["--provider=codex", "--model=gpt-x"], "codex", "gpt-x", None, id="codex-model"
        ),
        pytest.param(
            ["--effort", "high"],
            "claudeAgent",
            t3_support.CACHED_CLAUDE_MODEL,
            [{"id": "effort", "value": "high"}],
            id="claude-effort",
        ),
        pytest.param(
            ["--provider", "codex", "--effort=high"],
            "codex",
            t3_code.DEFAULT_MODELS["codex"],
            [{"id": "reasoningEffort", "value": "high"}],
            id="codex-effort",
        ),
        pytest.param(
            ["--provider", "antigravity", "--effort", "low"],
            "antigravity",
            t3_code.DEFAULT_MODELS["antigravity"],
            [{"id": "thinking_level", "value": "low"}],
            id="antigravity-effort",
        ),
        pytest.param(
            ["--model", "claude-uncached", "--effort", "max"],
            "claudeAgent",
            "claude-uncached",
            [{"id": "effort", "value": "max"}],
            id="uncached-model-effort",
        ),
        pytest.param(
            ["--permission-mode", "auto"],
            "claudeAgent",
            t3_support.CACHED_CLAUDE_MODEL,
            None,
            id="permission-mode-ignored",
        ),
    ],
)
def test_run_creates_thread_in_worktree_and_records_reply(
    t3_server, ledger_path, git_repository, monkeypatch, agent_args, instance_id, model, options
):
    monkeypatch.chdir(git_repository)
    t3_server.project_root = str(git_repository)
    t3_support.write_claude_model_cache(t3_server.home)

    task = run_t3_task(ledger_path, *agent_args)

    worktree = task["worktree"]
    assert t3_support.created_thread(t3_server) == {
        "type": "thread.create",
        "createdBy": "user",
        "creationSource": "web",
        "threadId": t3.conversation_id(task),
        "projectId": t3_support.PROJECT_ID,
        "title": support.PROMPT,
        "modelSelection": {
            "instanceId": instance_id,
            "model": model,
            **({"options": options} if options else {}),
        },
        "runtimeMode": "full-access",
        "interactionMode": "default",
        "branch": f"worktree-{Path(worktree).name}",
        "worktreePath": worktree,
    }
    assert t3_server.settings_mutations == []
    assert f"thread send {t3.conversation_id(task)} - --wait --json" in t3_server.t3_calls()
    assert (t3_server.home / "sent-message").read_text(encoding="utf-8") == support.PROMPT
    send_cwd = (t3_server.home / "send-cwd").read_text(encoding="utf-8").strip()
    assert Path(send_cwd).resolve() == Path(worktree).resolve()
    assert task["status"] == ledger.STATUS_FINISHED
    assert task["result"] == T3_REPLY
    assert task["t3_code_thread_id"] == t3.conversation_id(task)
    assert task["native_session_id"] == NATIVE_SESSION_ID
    progress = progress_log.progress_path(task["session_id"]).read_text(encoding="utf-8")
    assert common.tool_call_progress("command", "make test") in progress
    assert T3_REPLY in progress


@pytest.mark.parametrize(
    ("instance_id", "agent_args", "model", "effort"),
    [
        pytest.param("claudeAgent", [], t3_support.CACHED_CLAUDE_MODEL, "max", id="default"),
        pytest.param(
            "golem-claude-2", [], t3_support.CACHED_CLAUDE_MODEL, "max", id="added-account"
        ),
        pytest.param(
            "claudeAgent",
            ["--effort", "high"],
            t3_support.CACHED_CLAUDE_MODEL,
            "high",
            id="picked-effort",
        ),
        pytest.param("claudeAgent", ["--model", "cached"], "cached", "max", id="default-by-alias"),
        pytest.param(
            "claudeAgent", ["--model", "claude-other"], "claude-other", None, id="other-model"
        ),
        pytest.param(
            "claudeAgent",
            ["--provider", "codex"],
            t3_code.DEFAULT_MODELS["codex"],
            None,
            id="other-provider",
        ),
    ],
)
def test_run_uses_t3_codes_default_model_and_effort(
    t3_server, ledger_path, instance_id, agent_args, model, effort
):
    t3_support.write_claude_model_cache(t3_server.home)
    t3_support.write_default_selection(
        t3_server.home,
        instance_id,
        t3_support.CACHED_CLAUDE_MODEL,
        [{"id": "effort", "value": "max"}],
    )

    run_t3_task(ledger_path, *agent_args)

    selection = t3_support.created_thread(t3_server)["modelSelection"]
    assert selection["model"] == model
    assert selection.get("options") == ([{"id": "effort", "value": effort}] if effort else None)


@pytest.mark.parametrize(
    "model",
    [
        pytest.param(t3_support.CACHED_CLAUDE_MODEL, id="slug"),
        pytest.param("cached", id="alias"),
        pytest.param("claude-other", id="no-levels"),
    ],
)
def test_run_refuses_unoffered_effort_without_changing_ledger(
    server, installed_launch_agent, ledger_path, model
):
    t3_support.write_claude_model_cache(server.home)
    support.write_task(ledger_path, ledger.STATUS_SCHEDULED)
    tasks = support.read_tasks(ledger_path)
    command = ["run", support.PROMPT, "--backend", "t3", "--now"]

    with pytest.raises(SystemExit, match=f"{model} does not offer --effort"):
        cli.main([*command, "--", "--model", model, "--effort", "max"])

    assert support.read_tasks(ledger_path) == tasks


def test_retry_creates_new_thread_with_same_effort(t3_server, ledger_path):
    support.write_task(
        ledger_path, ledger.STATUS_FAILED, backend=ledger.BACKEND_T3, agent_args=["--effort=high"]
    )

    assert cli.main(["retry", support.TASK_ID, "--now"]) == 0
    execute(ledger_path)

    assert t3_support.created_thread(t3_server)["modelSelection"]["options"] == [
        {"id": "effort", "value": "high"}
    ]


def test_failed_run_fails_task_with_t3_code_error(t3_server, ledger_path):
    write_send_result(t3_server, 1, error="Claude Agent CLI was not found on PATH")

    task = run_t3_task(ledger_path)

    assert task["status"] == ledger.STATUS_FAILED
    assert task["result"] == "Claude Agent CLI was not found on PATH"


UNREACHABLE_SERVER_ERROR = "Could not reach the T3 Code server. fetch failed"


@pytest.mark.parametrize(
    ("previous_projection", "runs", "expected_status", "expected_result"),
    [
        pytest.param(
            projection(), [FIRST_RUN_ENDED], ledger.STATUS_FINISHED, T3_REPLY, id="message-run"
        ),
        pytest.param(
            projection(runs=[FIRST_RUN_ENDED]),
            [FIRST_RUN_ENDED],
            ledger.STATUS_FAILED,
            UNREACHABLE_SERVER_ERROR,
            id="only-earlier-run",
        ),
        pytest.param(projection(), [], ledger.STATUS_FAILED, UNREACHABLE_SERVER_ERROR, id="no-run"),
        pytest.param(
            t3_code.T3CodeError("projection read failed"),
            [FIRST_RUN_ENDED],
            ledger.STATUS_FINISHED,
            T3_REPLY,
            id="new-thread-unread-before-send",
        ),
    ],
)
def test_send_failing_without_run_id_takes_outcome_from_message_run(
    t3_server, ledger_path, previous_projection, runs, expected_status, expected_result
):
    t3_server.projections[:] = [
        previous_projection,
        projection(MESSAGE_ITEM, runs=runs, sessions=[READY_SESSION]),
    ]
    write_send_result(t3_server, 1, error=UNREACHABLE_SERVER_ERROR, run_id=None)

    task = run_t3_task(ledger_path)

    assert task["status"] == expected_status
    assert task["result"] == expected_result


def question_projection(*items: object, run_status="waiting", is_pending=True):
    run = {**QUESTION_RUN, "status": run_status}
    if run_status == "completed":
        run["completedAt"] = FIRST_RUN_ENDED_AT
    return projection(QUESTION_ITEM, *items, runs=[run], sessions=[READY_SESSION]) | {
        "runtimeRequests": [{**PENDING_REQUEST, "status": "pending" if is_pending else "resolved"}]
    }


ANSWERED_PROJECTIONS = [
    question_projection(run_status="running", is_pending=False),
    question_projection(ANSWERED_ITEM, run_status="completed", is_pending=False),
]


def write_waiting_task(ledger_path):
    support.write_task(
        ledger_path,
        ledger.STATUS_BLOCKED,
        backend=ledger.BACKEND_T3,
        gate_stop_reason=t3.WAITING_FOR_ANSWER_REASON,
        t3_code_thread_id=f"golem:t3:{support.TASK_ID}-session",
    )


def write_orphaned_running_task(ledger_path):
    support.write_task(
        ledger_path,
        ledger.STATUS_RUNNING,
        backend=ledger.BACKEND_T3,
        t3_code_thread_id=f"golem:t3:{support.TASK_ID}-session",
    )


def record_started_executors(monkeypatch):
    started_task_ids = []
    monkeypatch.setattr(
        spawn, "start_task_executor", lambda task_id, _task, **_: started_task_ids.append(task_id)
    )
    return started_task_ids


def test_question_answered_before_run_completes_finishes_task_and_starts_follow_ups(
    t3_server, follow_ups, ledger_path, fake_commands, monkeypatch
):
    write_send_result(t3_server, t3.EXIT_WAITING_FOR_ANSWER, reply=QUESTION)
    follow_ups[:] = [question_projection()]
    (t3_server.home / "thread-present").touch()
    cli.main(
        [
            *["run", support.PARENT_PROMPT, "--backend", "t3", "--now", "--auto-pickup"],
            *["--then", support.CHILD_PROMPT],
        ]
    )
    sleeps = []
    blocked_open_args = []

    def answer_question() -> None:
        parent = support.read_task(ledger_path, support.PARENT_ID)
        sleeps.append((parent["status"], parent.get("gate_stop_reason")))
        if parent["status"] == ledger.STATUS_BLOCKED:
            blocked_open_args.append(fake_commands["open-args"].read_text(encoding="utf-8"))
            write_send_result(t3_server, 0, reply=T3_REPLY)
            follow_ups[:] = ANSWERED_PROJECTIONS

    act_after_each_poll(monkeypatch, answer_question)

    parent = execute(ledger_path, support.PARENT_ID)

    blocked_index = sleeps.index((ledger.STATUS_BLOCKED, t3.WAITING_FOR_ANSWER_REASON))
    assert (ledger.STATUS_RUNNING, None) in sleeps[blocked_index:]
    assert [f"golem: {support.PARENT_ID} blocked", t3.WAITING_FOR_ANSWER_REASON] in [
        call[-2:] for call in support.logged_osascript_calls(fake_commands)
    ]
    assert t3_support.thread_link(t3.conversation_id(parent)) in blocked_open_args[0]
    assert parent["status"] == ledger.STATUS_FINISHED
    assert parent["result"] == ANSWERED_REPLY
    assert "gate_stop_reason" not in parent
    assert support.read_task(ledger_path, support.CHILD_ID)["status"] == ledger.STATUS_FINISHED
    progress = progress_log.progress_path(parent["session_id"]).read_text(encoding="utf-8")
    assert progress.count(QUESTION) == 1
    assert ANSWERED_REPLY in progress


def test_launch_agent_resumes_lost_watch_on_waiting_task(
    server, installed_launch_agent, ledger_path, monkeypatch
):
    write_waiting_task(ledger_path)
    progress_path = progress_log.progress_path(support.read_task(ledger_path)["session_id"])
    progress_path.parent.mkdir(parents=True, exist_ok=True)
    progress_path.write_text(f"{QUESTION}\n", encoding="utf-8")
    in_progress_item = {
        **ANSWERED_ITEM,
        "status": "running",
        "completedAt": None,
        "updatedAt": QUESTION_ITEM["completedAt"],
    }
    server.projections[:] = [
        question_projection(in_progress_item, run_status="running", is_pending=False)
    ]
    started_task_ids = []
    monkeypatch.setattr(
        spawn, "start_task_executor", lambda task_id, _task: started_task_ids.append(task_id)
    )
    act_after_each_poll(
        monkeypatch, lambda: server.projections.__setitem__(0, ANSWERED_PROJECTIONS[-1])
    )

    launch_agent.run_launch_agent_pass()

    assert started_task_ids == [support.TASK_ID]
    task = execute(ledger_path)
    assert task["status"] == ledger.STATUS_FINISHED
    assert task["result"] == ANSWERED_REPLY
    assert progress_path.read_text(encoding="utf-8") == f"{QUESTION}\n{ANSWERED_REPLY}\n"


def test_launch_agent_resumes_running_task_after_reboot_once_t3_code_runs(
    server, installed_launch_agent, ledger_path, monkeypatch
):
    write_orphaned_running_task(ledger_path)
    server.runtime_path.unlink()
    started_task_ids = record_started_executors(monkeypatch)

    launch_agent.run_launch_agent_pass()

    assert started_task_ids == []
    assert support.read_task(ledger_path)["status"] == ledger.STATUS_RUNNING
    assert not launch_agent.has_pending_tasks(support.read_tasks(ledger_path))

    server.mark_running()
    server.projections[:] = [
        projection(MESSAGE_ITEM, runs=[FIRST_RUN_ENDED], sessions=[READY_SESSION])
    ]
    launch_agent.run_launch_agent_pass()

    assert started_task_ids == [support.TASK_ID]
    task = execute(ledger_path)
    assert task["status"] == ledger.STATUS_FINISHED
    assert task["result"] == T3_REPLY


def test_sibling_of_dependent_waiting_for_t3_code_does_not_keep_launch_agent_running(server):
    server.runtime_path.unlink()
    tasks: ledger.Tasks = {
        support.PARENT_ID: support.task_record(ledger.STATUS_FINISHED, task_id=support.PARENT_ID),
        support.CHILD_ID: support.task_record(
            ledger.STATUS_RUNNING,
            task_id=support.CHILD_ID,
            after=support.PARENT_ID,
            backend=ledger.BACKEND_T3,
            t3_code_thread_id="thread",
        ),
        support.SIBLING_ID: support.task_record(
            ledger.STATUS_WAITING, task_id=support.SIBLING_ID, after=support.PARENT_ID
        ),
    }

    assert not launch_agent.has_pending_tasks(tasks)


def test_resumed_task_fails_when_its_thread_no_longer_exists(
    server, installed_launch_agent, ledger_path, monkeypatch
):
    write_orphaned_running_task(ledger_path)

    def missing_thread_projection(_origin, _token, _thread_id) -> ledger.JsonObject:
        raise t3_code.T3CodeError("thread not found")

    monkeypatch.setattr(t3_code, "thread_projection", missing_thread_projection)

    task = execute(ledger_path)

    assert task["status"] == ledger.STATUS_FAILED
    assert task["result"] == t3.THREAD_MISSING_REASON


def test_continue_refuses_task_waiting_for_answer(ledger_path):
    write_waiting_task(ledger_path)
    tasks = support.read_tasks(ledger_path)

    with pytest.raises(SystemExit, match="waiting for an answer in T3 Code"):
        cli.main(["continue", support.TASK_ID, "--force"])

    assert support.read_tasks(ledger_path) == tasks


def test_cancel_while_question_pending_stops_watch(t3_server, follow_ups, ledger_path, monkeypatch):
    write_send_result(t3_server, t3.EXIT_WAITING_FOR_ANSWER, reply=QUESTION)
    follow_ups[:] = [question_projection()]

    def cancel_when_blocked() -> None:
        if support.read_task(ledger_path)["status"] == ledger.STATUS_BLOCKED:
            assert cli.main(["cancel", support.TASK_ID]) == 0

    act_after_each_poll(monkeypatch, cancel_when_blocked)

    task = run_t3_task(ledger_path)

    assert task["status"] == ledger.STATUS_CANCELLED


def test_unreadable_thread_while_question_pending_stops_watch(
    t3_server, follow_ups, ledger_path, monkeypatch
):
    write_send_result(t3_server, t3.EXIT_WAITING_FOR_ANSWER, reply=QUESTION)
    follow_ups[:] = [question_projection()]

    def lose_thread_when_blocked() -> None:
        if support.read_task(ledger_path)["status"] == ledger.STATUS_BLOCKED:
            follow_ups[:] = [t3_code.T3CodeError("thread not found")]

    act_after_each_poll(monkeypatch, lose_thread_when_blocked)

    task = run_t3_task(ledger_path)

    assert task["gate_stop_reason"] == t3.WAITING_FOR_ANSWER_REASON
    directory_lock_file = locks.acquire_task_directory_lock(task)
    assert directory_lock_file is not None
    locks.release_lock(directory_lock_file)


def test_usage_limit_resumes_same_thread_at_reported_reset(t3_server, ledger_path, monkeypatch):
    monkeypatch.setattr(
        claude, "next_reset_time", lambda _environment: pytest.fail("usage lookup ran")
    )
    t3_server.projections[1:] = [
        projection(COMMAND_ITEM, USAGE_LIMIT_ITEM),
        projection(COMMAND_ITEM, USAGE_LIMIT_ITEM, MESSAGE_ITEM),
    ]
    write_send_result(t3_server, 1, error="usage limit reached")

    task = run_t3_task(ledger_path)

    assert task["status"] == ledger.STATUS_SCHEDULED
    assert datetime.fromisoformat(task["due_at"]) == support.RESET_TIME
    assert t3_support.sent_commands(t3_server)[-1] == {
        "type": "thread.metadata.update",
        "threadId": t3.conversation_id(task),
        "limitRecovery": {
            "runId": USAGE_LIMIT_ITEM["runId"],
            "resetAt": USAGE_LIMIT_RESET_AT,
            "autoResume": False,
        },
    }
    write_send_result(t3_server, 0, reply=T3_REPLY)
    support.set_task_due_now(ledger_path)
    task = execute(ledger_path)
    assert task["status"] == ledger.STATUS_FINISHED
    assert (t3_server.home / "sent-message").read_text(
        encoding="utf-8"
    ) == common.USAGE_LIMIT_RESUME_PROMPT
    assert [command["type"] for command in t3_server.commands] == [
        "thread.create",
        "thread.metadata.update",
    ]
    progress = progress_log.progress_path(task["session_id"]).read_text(encoding="utf-8")
    assert progress.count(common.tool_call_progress("command", "make test")) == 1


@pytest.mark.parametrize(
    ("backend_id", "agent_args", "transcript_name"),
    [
        pytest.param("t3", [], CLAUDE_TRANSCRIPT, id="t3-claude"),
        pytest.param("t3", ["--provider", "codex"], CODEX_TRANSCRIPT, id="t3-codex"),
        pytest.param("codex", [], None, id="codex"),
    ],
)
def test_gate_stops_chain_and_hooks_only_claude_tasks(
    t3_server, ledger_path, tmp_path, backend_id, agent_args, transcript_name
):
    for name in (CLAUDE_TRANSCRIPT, CODEX_TRANSCRIPT):
        support.write_idle_file(Path.home() / name, 0)
    support.schedule_gated_chain(
        ledger_path,
        support.gate_command(tmp_path, exit_code=1, stderr=support.GATE_STOP_REASON),
        "--backend",
        backend_id,
        then_arguments=("--", *agent_args),
    )

    parent = execute(ledger_path, support.PARENT_ID)

    assert parent["gate_stop_reason"] == support.GATE_STOP_REASON
    assert support.read_task(ledger_path, support.CHILD_ID)["status"] == ledger.STATUS_WAITING
    gate_input = json.loads((tmp_path / "gate-stdin").read_text(encoding="utf-8"))
    assert gate_input["transcript_path"] == (
        str(Path.home() / transcript_name) if transcript_name else None
    )
    is_claude = transcript_name == CLAUDE_TRANSCRIPT
    assert (Path.cwd() / ".claude" / "settings.local.json").exists() == is_claude


def test_pickup_opens_t3_task_in_t3_code_without_client(server, ledger_path, fake_commands):
    support.write_task(ledger_path, ledger.STATUS_FINISHED, backend=ledger.BACKEND_T3)
    (server.home / "thread-present").touch()

    assert cli.main(["pickup", support.TASK_ID]) == 0

    task = support.read_task(ledger_path)
    assert fake_commands["open-args"].read_text(encoding="utf-8") == (
        f"{t3_support.thread_link(t3.conversation_id(task))}\n"
    )
    assert task["status"] == ledger.STATUS_FINISHED


def test_pickup_refuses_t3_task_without_thread(server, ledger_path, fake_commands):
    support.write_task(ledger_path, ledger.STATUS_FINISHED, backend=ledger.BACKEND_T3)

    with pytest.raises(SystemExit, match="thread does not exist in T3 Code"):
        cli.main(["pickup", support.TASK_ID])


def test_run_does_not_store_configured_environment(installed_launch_agent, ledger_path):
    support.write_config_table("env", {"NAME": "value"})

    assert cli.main(["run", support.PROMPT, "--backend", "t3", "--now"]) == 0

    assert "NAME" not in support.read_task(ledger_path)["environment"]


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["delete", support.TASK_ID], id="delete"),
        pytest.param(["retry", support.TASK_ID, "--now"], id="retry"),
    ],
)
def test_delete_and_retry_delete_previous_thread(
    server, installed_launch_agent, ledger_path, command
):
    previous_thread_id = f"golem:t3:{support.TASK_ID}-session"
    support.write_task(
        ledger_path,
        ledger.STATUS_FAILED,
        backend=ledger.BACKEND_T3,
        t3_code_thread_id=previous_thread_id,
        native_session_id=NATIVE_SESSION_ID,
    )

    assert cli.main(command) == 0

    assert t3_support.sent_commands(server) == [
        {"type": "thread.delete", "threadId": previous_thread_id}
    ]
    retried_task = support.read_tasks(ledger_path).get(support.TASK_ID, {})
    assert "t3_code_thread_id" not in retried_task
    assert "native_session_id" not in retried_task


def test_run_starts_t3_code_when_it_is_not_running(
    t3_server, ledger_path, fake_commands, monkeypatch
):
    t3_server.runtime_path.unlink()
    monkeypatch.setattr(t3_code, "wait_for_server", t3_server.mark_running)

    task = run_t3_task(ledger_path)

    assert fake_commands["open-args"].read_text(encoding="utf-8").splitlines() == [
        f"-b {t3_code.APP_BUNDLE_ID}"
    ]
    assert task["status"] == ledger.STATUS_FINISHED


def later_run_message(text):
    return {
        "id": "later-message",
        "runId": LATER_RUN_ID,
        "status": "completed",
        "type": "assistant_message",
        "text": text,
    }


def test_background_subagent_keeps_task_running_until_the_later_run_ends(
    t3_server, follow_ups, ledger_path
):
    follow_ups[:] = [
        # A failed first read doesn't end the wait while T3 Code is running.
        t3_code.T3CodeError("projection read failed"),
        projection(RUNNING_SUBAGENT, runs=[FIRST_RUN_ENDED], sessions=[READY_SESSION]),
        projection(ENDED_SUBAGENT, runs=[FIRST_RUN_ENDED], sessions=[READY_SESSION]),
        # A session list without a live session doesn't end the wait while a run is active.
        projection(ENDED_SUBAGENT, runs=[FIRST_RUN_ENDED, {**LATER_RUN, "status": "running"}]),
        # A queued run cancelled before it started doesn't end the wait or stand in for the result.
        projection(
            ENDED_SUBAGENT,
            runs=[FIRST_RUN_ENDED, {**LATER_RUN, "status": "running"}, CANCELLED_QUEUED_RUN],
            sessions=[READY_SESSION],
        ),
        projection(
            ENDED_SUBAGENT,
            later_run_message(LATER_REPLY),
            runs=[FIRST_RUN_ENDED, LATER_RUN_ENDED, CANCELLED_QUEUED_RUN],
            sessions=[READY_SESSION],
        ),
    ]

    task = run_t3_task(ledger_path)

    assert task["status"] == ledger.STATUS_FINISHED
    assert task["result"] == LATER_REPLY


def hold_thread_open_across_polls(follow_ups):
    follow_ups[:] = [
        projection(RUNNING_SUBAGENT, runs=[FIRST_RUN_ENDED], sessions=[READY_SESSION]),
        projection(
            USER_MESSAGE_ITEM, RUNNING_SUBAGENT, runs=[FIRST_RUN_ENDED], sessions=[READY_SESSION]
        ),
        projection(
            USER_MESSAGE_ITEM,
            ENDED_SUBAGENT,
            later_run_message(LATER_REPLY),
            runs=[FIRST_RUN_ENDED, LATER_RUN_ENDED],
            sessions=[READY_SESSION],
        ),
    ]


def test_new_thread_gets_one_generated_title_request(
    t3_server, follow_ups, ledger_path, monkeypatch
):
    hold_thread_open_across_polls(follow_ups)
    served_projections = []
    requested_after = []

    def record_projection(origin, token, thread_id) -> dict:
        served_projections.append(t3_server.thread_projection(origin, token, thread_id))
        return served_projections[-1]

    def record_title_request(origin, token, command) -> dict:
        if command.get("regenerateTitle"):
            requested_after.append(served_projections[-1])
        return t3_server.dispatch_command_exit(origin, token, command)

    monkeypatch.setattr(t3_code, "thread_projection", record_projection)
    monkeypatch.setattr(t3_code, "dispatch_command_exit", record_title_request)

    task = run_t3_task(ledger_path)

    assert task["status"] == ledger.STATUS_FINISHED
    assert t3_support.sent_commands(t3_server)[-1] == {
        "type": "thread.metadata.update",
        "threadId": t3.conversation_id(task),
        "regenerateTitle": True,
    }
    assert len(requested_after) == 1
    assert USER_MESSAGE_ITEM in requested_after[0]["turnItems"]


def test_reused_thread_keeps_its_title(t3_server, follow_ups, ledger_path):
    (t3_server.home / "thread-present").touch()
    hold_thread_open_across_polls(follow_ups)

    task = run_t3_task(ledger_path)

    assert task["status"] == ledger.STATUS_FINISHED
    assert t3_server.commands == []


def test_send_cancelled_before_it_starts_fails_task(t3_server, follow_ups, ledger_path):
    write_send_result(t3_server, 1, error="cancelled")
    previous_run = {**FIRST_RUN_ENDED, "id": "previous-run"}
    sent_run = {**CANCELLED_QUEUED_RUN, "id": FIRST_RUN_ID, "ordinal": 2}
    # A subagent from the earlier run wakes the thread in a run after golem's cancelled send.
    follow_ups[:] = [
        projection(
            {**RUNNING_SUBAGENT, "runId": previous_run["id"]},
            runs=[previous_run, sent_run],
            sessions=[READY_SESSION],
        ),
        projection(
            {**ENDED_SUBAGENT, "runId": previous_run["id"]},
            later_run_message(LATER_REPLY),
            runs=[previous_run, sent_run, {**LATER_RUN_ENDED, "ordinal": 3}],
            sessions=[READY_SESSION],
        ),
    ]

    task = run_t3_task(ledger_path)

    assert task["status"] == ledger.STATUS_FAILED


def test_question_in_later_run_blocks_task(t3_server, follow_ups, ledger_path, monkeypatch):
    follow_ups[:] = [
        projection(
            ENDED_SUBAGENT,
            later_run_message(LATER_REPLY),
            runs=[FIRST_RUN_ENDED, {**LATER_RUN, "status": "waiting"}],
            sessions=[READY_SESSION],
        )
        | {"runtimeRequests": [PENDING_REQUEST]}
    ]
    blocked_tasks = []

    def cancel_blocked_task() -> None:
        task = support.read_task(ledger_path)
        if task["status"] == ledger.STATUS_BLOCKED:
            blocked_tasks.append(task)
            assert cli.main(["cancel", support.TASK_ID]) == 0

    act_after_each_poll(monkeypatch, cancel_blocked_task)

    run_t3_task(ledger_path)

    assert blocked_tasks[0]["gate_stop_reason"] == t3.WAITING_FOR_ANSWER_REASON
    assert blocked_tasks[0]["result"] == LATER_REPLY


def act_after_each_poll(monkeypatch, action):
    fixture_sleep = time.sleep

    def sleep_then_act(seconds: float) -> None:
        fixture_sleep(seconds)
        if seconds in {t3.PROJECTION_POLL_SECONDS, t3.ANSWER_POLL_SECONDS}:
            action()

    monkeypatch.setattr(time, "sleep", sleep_then_act)


@pytest.mark.parametrize(
    "sessions",
    [
        pytest.param([{"id": "session", "status": "stopped"}], id="session-stopped"),
        pytest.param([], id="no-sessions"),
    ],
)
def test_ended_session_fails_task_with_subagent_running(
    t3_server, follow_ups, ledger_path, sessions
):
    follow_ups[:] = [projection(RUNNING_SUBAGENT, runs=[FIRST_RUN_ENDED], sessions=sessions)]

    task = run_t3_task(ledger_path)

    assert task["status"] == ledger.STATUS_FAILED
    assert task["result"] == t3.SESSION_STOPPED_REASON


@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        pytest.param(USAGE_LIMIT_ITEM["failure"], ledger.STATUS_SCHEDULED, id="usage-limit"),
        pytest.param(None, ledger.STATUS_FAILED, id="no-error-item"),
    ],
)
def test_failure_in_later_run_fails_or_reschedules_task(
    t3_server, follow_ups, ledger_path, failure, expected_status
):
    # The first run's usage limit must not stand in for the later run's failure.
    later_error = {"id": "later-error", "runId": LATER_RUN_ID, "status": "failed", "type": "error"}
    later_errors = [] if failure is None else [{**later_error, "failure": failure}]
    later_run_failed = {**LATER_RUN, "status": "failed", "completedAt": LATER_RUN_ENDED_AT}
    follow_ups[:] = [
        projection(
            RUNNING_SUBAGENT, USAGE_LIMIT_ITEM, runs=[FIRST_RUN_ENDED], sessions=[READY_SESSION]
        ),
        projection(
            ENDED_SUBAGENT,
            USAGE_LIMIT_ITEM,
            *later_errors,
            runs=[FIRST_RUN_ENDED, later_run_failed],
            sessions=[READY_SESSION],
        ),
    ]

    task = run_t3_task(ledger_path)

    assert task["status"] == expected_status
    if expected_status == ledger.STATUS_SCHEDULED:
        assert datetime.fromisoformat(task["due_at"]) == support.RESET_TIME
        assert t3_support.sent_commands(t3_server)[-1]["limitRecovery"]["runId"] == LATER_RUN_ID


def test_cancelled_task_stops_waiting_for_subagents(
    t3_server, follow_ups, ledger_path, monkeypatch
):
    follow_ups[:] = [projection(RUNNING_SUBAGENT, runs=[FIRST_RUN_ENDED], sessions=[READY_SESSION])]

    def cancel_task() -> None:
        with ledger.locked_tasks() as tasks:
            tasks[support.TASK_ID]["status"] = ledger.STATUS_CANCELLED

    act_after_each_poll(monkeypatch, cancel_task)

    task = run_t3_task(ledger_path)

    assert task["status"] == ledger.STATUS_CANCELLED


@pytest.mark.parametrize(
    "is_quitting_during_send",
    [pytest.param(True, id="during-send"), pytest.param(False, id="after-send")],
)
def test_t3_code_quitting_during_run_keeps_task_running_until_resumed(
    t3_server, follow_ups, ledger_path, monkeypatch, is_quitting_during_send
):
    follow_ups[:] = [projection(RUNNING_SUBAGENT, runs=[FIRST_RUN_ENDED], sessions=[READY_SESSION])]
    is_quitting = [True]

    def quit_t3_code() -> None:
        if is_quitting[0]:
            t3_server.runtime_path.unlink(missing_ok=True)

    if is_quitting_during_send:
        (t3_server.home / "send-quits").touch()
        write_send_result(t3_server, 1, error="connection closed")
        follow_ups.insert(0, t3_code.T3CodeError("connection refused"))
    else:
        act_after_each_poll(monkeypatch, quit_t3_code)

    task = run_t3_task(ledger_path)

    assert task["status"] == ledger.STATUS_RUNNING
    is_quitting[0] = False
    t3_server.mark_running()
    follow_ups[:] = [
        projection(
            ENDED_SUBAGENT,
            later_run_message(LATER_REPLY),
            runs=[FIRST_RUN_ENDED, LATER_RUN_ENDED],
            sessions=[READY_SESSION],
        )
    ]
    started_task_ids = record_started_executors(monkeypatch)
    launch_agent.run_launch_agent_pass()
    assert started_task_ids == [support.TASK_ID]
    task = execute(ledger_path)
    assert task["status"] == ledger.STATUS_FINISHED
    assert task["result"] == LATER_REPLY


SERVER_STOP_CANCELLED_RUN = {**FIRST_RUN_ENDED, "status": "cancelled"}


FAILED_CONTINUATION_START = {
    "id": "failed-continuation",
    "ordinal": 2,
    "status": "failed",
    "activeAttemptId": "attempt",
    "restartContinuationOfRunId": FIRST_RUN_ID,
}


@pytest.mark.parametrize(
    "interrupted_runs",
    [
        pytest.param([SERVER_STOP_CANCELLED_RUN], id="continued"),
        pytest.param(
            [SERVER_STOP_CANCELLED_RUN, FAILED_CONTINUATION_START], id="continuation-start-retried"
        ),
    ],
)
def test_run_cancelled_by_t3_code_restart_finishes_with_continuation_run(
    t3_server, follow_ups, ledger_path, interrupted_runs
):
    write_send_result(t3_server, 1, error="cancelled")
    continuation_run = {
        **LATER_RUN_ENDED,
        "ordinal": len(interrupted_runs) + 1,
        "restartContinuationOfRunId": interrupted_runs[-1]["id"],
    }
    follow_ups[:] = [
        projection(runs=interrupted_runs, sessions=[READY_SESSION]),
        projection(
            later_run_message(LATER_REPLY),
            runs=[*interrupted_runs, continuation_run],
            sessions=[READY_SESSION],
        ),
    ]

    task = run_t3_task(ledger_path)

    assert task["status"] == ledger.STATUS_FINISHED
    assert task["result"] == LATER_REPLY
