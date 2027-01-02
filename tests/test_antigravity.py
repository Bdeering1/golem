import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from golem import cli, ledger, usage_windows
from golem.backends import antigravity, t3
from tests import support, test_t3

T3_ARGUMENTS = ["--backend", "t3"]
ANTIGRAVITY_ARGUMENTS = ["--provider", "antigravity"]
CLAUDE_MODEL_ARGUMENTS = [*ANTIGRAVITY_ARGUMENTS, "--model", "claude-opus-5-5"]
SHORT_RESET = datetime(2030, 1, 1, 10, tzinfo=UTC)
WEEKLY_RESET = datetime(2030, 1, 5, 10, tzinfo=UTC)
LATER_SHORT_RESET = SHORT_RESET + timedelta(hours=1)
TURN_ERROR = "Antigravity stopped this turn because of an error."
TRANSCRIPT_DIRECTORY = (
    f"userdata/providers/antigravity/instance/antigravity-acp/brain/{test_t3.NATIVE_SESSION_ID}"
    "/.system_generated/logs"
)


def bucket(bucket_id, remaining_fraction=None, reset_time=None):
    fields = {
        "id": bucket_id,
        "remaining_fraction": remaining_fraction,
        "reset_time": reset_time and reset_time.isoformat().replace("+00:00", "Z"),
    }
    return {name: value for name, value in fields.items() if value is not None}


GEMINI_IN_USE = [
    bucket("gemini-weekly", 0.9, WEEKLY_RESET),
    bucket("gemini-5h", 0.5, SHORT_RESET),
]
GEMINI_USED_UP = [
    bucket("gemini-weekly", 0, WEEKLY_RESET),
    bucket("gemini-5h", 0, SHORT_RESET),
]
CLAUDE_IN_USE = [
    bucket("3p-weekly", 0.9, WEEKLY_RESET),
    bucket("3p-5h", 0.5, LATER_SHORT_RESET),
]
CLAUDE_UNUSED = [bucket("3p-weekly", 1), bucket("3p-5h", 1)]


@pytest.fixture
def t3_server(server, installed_launch_agent):
    server.projections.append(test_t3.projection(test_t3.MESSAGE_ITEM))
    test_t3.write_send_result(server, 0, reply=test_t3.T3_REPLY)
    return server


@pytest.fixture
def write_usage(fake_commands):
    def write(gemini, claude) -> None:
        groups = [{"name": "Gemini Models", "buckets": gemini}, {"buckets": claude}]
        usage = {"command": {"name": "usage", "data": {"groups": groups}}}
        fake_commands["agy-usage"].write_text(json.dumps(usage), encoding="utf-8")

    return write


def write_model_cache(home):
    models = [
        {"slug": "gemini-4-neon", "aliases": ["antigravity-default"]},
        {"slug": "claude-opus-5-5", "isDefault": True},
    ]
    (home / "caches" / "antigravity.json").write_text(
        json.dumps({"models": models}), encoding="utf-8"
    )


def fail_turn(t3_server, **failure: object):
    item = {
        "id": "failure",
        "runId": test_t3.FIRST_RUN_ID,
        "status": "failed",
        "type": "error",
        "failure": {"class": "provider_error", "message": TURN_ERROR, "resetAt": None, **failure},
    }
    t3_server.projections[-1] = test_t3.projection(item)
    test_t3.write_send_result(t3_server, 1, error=TURN_ERROR)


@pytest.mark.parametrize(
    ("agent_args", "gemini", "claude", "expected_due_at"),
    [
        pytest.param(
            ["--model", "gemini-4-carbon"], GEMINI_IN_USE, CLAUDE_IN_USE, SHORT_RESET, id="gemini"
        ),
        pytest.param(
            ["--model", "antigravity-default"],
            GEMINI_IN_USE,
            CLAUDE_IN_USE,
            SHORT_RESET,
            id="gemini-alias",
        ),
        pytest.param(
            ["--model", "gemini-4-carbon"],
            GEMINI_USED_UP,
            CLAUDE_IN_USE,
            WEEKLY_RESET,
            id="latest-used-up",
        ),
        pytest.param([], GEMINI_USED_UP, CLAUDE_IN_USE, LATER_SHORT_RESET, id="default-model"),
        pytest.param([], GEMINI_USED_UP, CLAUDE_UNUSED, None, id="unused"),
    ],
)
def test_at_reset_uses_the_pool_of_the_model(
    server,
    installed_launch_agent,
    ledger_path,
    write_usage,
    agent_args,
    gemini,
    claude,
    expected_due_at,
):
    write_model_cache(server.home)
    write_usage(gemini, claude)

    command = ["run", support.PROMPT, *T3_ARGUMENTS, "--at", "reset"]
    assert cli.main([*command, "--", *ANTIGRAVITY_ARGUMENTS, *agent_args]) == 0

    due_at = datetime.fromisoformat(support.read_task(ledger_path)["due_at"])
    if expected_due_at is None:
        assert due_at <= datetime.now(UTC)
    else:
        assert due_at == expected_due_at


@pytest.mark.parametrize(
    ("failure", "gemini", "expected_due_at"),
    [
        pytest.param({"class": "usage_limit"}, GEMINI_IN_USE, SHORT_RESET, id="limit-no-reset"),
        pytest.param({}, GEMINI_USED_UP, WEEKLY_RESET, id="other-failure"),
        pytest.param(
            {},
            [bucket("gemini-weekly", 0.9, WEEKLY_RESET), bucket("gemini-5h", None, SHORT_RESET)],
            SHORT_RESET,
            id="zero-left-out",
        ),
    ],
)
def test_used_up_pool_pauses_task_until_reset(
    t3_server, ledger_path, write_usage, failure, gemini, expected_due_at
):
    write_usage(gemini, CLAUDE_UNUSED)
    fail_turn(t3_server, **failure)

    task = test_t3.run_t3_task(ledger_path, *ANTIGRAVITY_ARGUMENTS)

    assert task["status"] == ledger.STATUS_SCHEDULED
    assert datetime.fromisoformat(task["due_at"]) == expected_due_at
    # T3 Code only has a limit to recover from when it reported one.
    is_limit_reported = failure.get("class") == t3.USAGE_LIMIT_FAILURE_CLASS
    updates = [command for command in t3_server.commands if "limitRecovery" in command]
    assert bool(updates) == is_limit_reported


def test_failure_with_quota_left_in_the_tasks_pool_fails_the_task(
    t3_server, ledger_path, write_usage
):
    write_usage(GEMINI_USED_UP, CLAUDE_IN_USE)
    fail_turn(t3_server)

    task = test_t3.run_t3_task(ledger_path, *CLAUDE_MODEL_ARGUMENTS)

    assert task["status"] == ledger.STATUS_FAILED
    assert task["result"] == TURN_ERROR


def test_paused_task_keeps_its_pool_when_the_default_model_changes(
    t3_server, ledger_path, write_usage
):
    write_usage(GEMINI_USED_UP, CLAUDE_IN_USE)
    fail_turn(t3_server)
    task = test_t3.run_t3_task(ledger_path, *ANTIGRAVITY_ARGUMENTS)
    assert task["model"] == "gemini-4-neon"
    write_model_cache(t3_server.home)

    assert cli.main(["reschedule", support.TASK_ID, "--at", "reset"]) == 0

    due_at = support.read_task(ledger_path)["due_at"]
    assert datetime.fromisoformat(due_at) == WEEKLY_RESET


def test_missing_agy_fails_lookups_with_how_to_install_it(t3_server, ledger_path, monkeypatch):
    monkeypatch.setattr(antigravity, "CLI_NAME", "agy-not-installed")

    task = test_t3.run_t3_task(ledger_path, *ANTIGRAVITY_ARGUMENTS)
    assert task["status"] == ledger.STATUS_FINISHED

    command = ["run", support.PROMPT, *T3_ARGUMENTS, "--at", "reset", "--", *ANTIGRAVITY_ARGUMENTS]
    with pytest.raises(SystemExit, match="Install it from"):
        cli.main(command)
    with pytest.raises(SystemExit, match="Install it from"):
        cli.main(["window", "open", "--backend", "antigravity"])


def test_failed_task_keeps_its_error_when_agy_is_missing(t3_server, ledger_path, monkeypatch):
    monkeypatch.setattr(antigravity, "CLI_NAME", "agy-not-installed")
    fail_turn(t3_server, **{"class": "usage_limit"})

    task = test_t3.run_t3_task(ledger_path, *ANTIGRAVITY_ARGUMENTS)

    assert task["status"] == ledger.STATUS_FAILED
    assert task["result"].startswith(TURN_ERROR)
    assert antigravity.MISSING_CLI_ERROR in task["result"]


def test_windows_open_on_gemini_without_spending_credits(fake_commands):
    assert cli.main(["window", "open", "--backend", "antigravity"]) == 0
    support.write_config_table("usage_windows", {"antigravity": ["6am"]})
    entries = usage_windows.usage_window_entries({})
    now = datetime(2030, 1, 1, 6, 1).astimezone()
    usage_windows.open_due_usage_windows(entries, os.environ.copy(), now)

    calls = support.logged_calls(fake_commands, "agy")
    assert len(calls) == 2
    for call in calls:
        assert call[call.index("--model") + 1].startswith("gemini")
        assert json.loads(call[call.index("--settings") + 1]) == {"useG1Credits": False}
    work_directories = fake_commands["agy-cwd"].read_text(encoding="utf-8").splitlines()
    assert str(Path.cwd()) not in work_directories


@pytest.mark.parametrize("is_transcript_present", [True, False])
def test_gate_gets_the_transcript_when_there_is_one(
    t3_server, ledger_path, tmp_path, is_transcript_present
):
    transcript_path = t3_server.home / TRANSCRIPT_DIRECTORY / "transcript_full.jsonl"
    if is_transcript_present:
        support.write_idle_file(transcript_path, 0)
    support.schedule_gated_chain(
        ledger_path,
        support.gate_command(tmp_path),
        *T3_ARGUMENTS,
        then_arguments=("--", *ANTIGRAVITY_ARGUMENTS),
    )

    test_t3.execute(ledger_path, support.PARENT_ID)

    gate_input = json.loads((tmp_path / "gate-stdin").read_text(encoding="utf-8"))
    assert gate_input["transcript_path"] == (
        str(transcript_path) if is_transcript_present else None
    )
