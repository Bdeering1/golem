import json
import shlex
from pathlib import Path

import pytest

from golem import board, cli, launch_agent, ledger, spawn
from golem.backends import claude_hooks, codex_hooks
from tests import support, t3_support

CODEX_ARGUMENTS = ("--backend", "codex")
T3_CODEX_ARGUMENTS = ("--backend", "t3")
WARNING = "golem: warning: Codex hooks not added"
STARTED_AT = "2030-01-01T00:00:00+00:00"
USER_HOOKS = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo user-stop"}]}]}}


def codex_config_path(codex_home=None):
    return (codex_home or Path.home() / ".codex") / "fake-config.json"


def trust_project(project, codex_home=None):
    path = codex_config_path(codex_home)
    path.parent.mkdir(parents=True)
    projects = {str(project): {"trust_level": "trusted"}}
    path.write_text(json.dumps({"projects": projects, "hooks.state": {}}), encoding="utf-8")


def golem_commands():
    return {
        claude_hooks.hook_command_line(argument)
        for argument in claude_hooks.HOOK_EVENT_ARGUMENTS.values()
    }


def trusted_session_hooks(fake_commands):
    lines = fake_commands["codex-session-hooks"].read_text(encoding="utf-8").splitlines()
    return [set(json.loads(line)) for line in lines]


def hooks_file(checkout):
    return checkout / ".codex" / "hooks.json"


def stop_codex_chain(ledger_path, tmp_path, *arguments: str):
    gate = support.gate_command(tmp_path, exit_code=1, stderr=support.GATE_STOP_REASON)
    return support.run_gated_chain(ledger_path, gate, *CODEX_ARGUMENTS, *arguments)


def write_codex_chain(ledger_path, parent_status=ledger.STATUS_BLOCKED, **parent_fields: object):
    fields = {
        "backend": ledger.BACKEND_CODEX,
        "gate": "true",
        "started_at": STARTED_AT,
        "thread_id": t3_support.CODEX_THREAD,
        **parent_fields,
    }
    support.write_parent_with_waiting_child(ledger_path, parent_status, **fields)


@pytest.fixture
def repository(git_repository, monkeypatch):
    monkeypatch.chdir(git_repository)
    return git_repository


@pytest.mark.parametrize(
    ("original_hooks", "is_in_place", "action"),
    [
        pytest.param(None, False, "continue", id="worktree-continued"),
        pytest.param(USER_HOOKS, False, "cancel", id="worktree-with-user-hooks-cancelled"),
        pytest.param(None, True, "delete", id="in-place-deleted"),
    ],
)
def test_hooks_load_in_gated_session_and_leave_when_chain_ends(
    installed_launch_agent,
    fake_commands,
    repository,
    ledger_path,
    tmp_path,
    monkeypatch,
    original_hooks,
    is_in_place,
    action,
):
    trust_project(repository)
    if original_hooks is not None:
        hooks_file(repository).parent.mkdir()
        hooks_file(repository).write_text(json.dumps(original_hooks), encoding="utf-8")

    stop_codex_chain(ledger_path, tmp_path, *(["--no-worktree"] if is_in_place else []))

    assert trusted_session_hooks(fake_commands) == [golem_commands()]
    directory = Path(ledger.task_directory(support.read_task(ledger_path, support.PARENT_ID)))
    assert (directory == repository) == is_in_place
    assert support.git_output(repository, "status", "--porcelain", "--untracked-files=all") == ""
    if original_hooks is not None:
        stop_groups = json.loads(hooks_file(repository).read_text(encoding="utf-8"))["hooks"]
        assert stop_groups["Stop"][0] == original_hooks["hooks"]["Stop"][0]

    if action == "continue":
        monkeypatch.setattr(spawn, "start_task_executor", lambda *_: None)
        parent = support.read_task(ledger_path, support.PARENT_ID)
        assert cli.main(["continue", support.PARENT_ID, "--force"]) == 0
        assert cli.main(["_execute", support.PARENT_ID, parent["session_id"]]) == 0
    else:
        assert cli.main([action, support.CHILD_ID]) == 0

    if not is_in_place:
        assert not (directory / ".codex").exists()
    if original_hooks is None:
        assert not hooks_file(repository).parent.exists()
    else:
        assert json.loads(hooks_file(repository).read_text(encoding="utf-8")) == original_hooks


def test_hooks_are_trusted_in_the_codex_home_of_a_t3_task_before_its_thread_starts(
    installed_launch_agent, server, ledger_path, tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex-home-directory"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    trust_project(Path.cwd(), codex_home)
    trusted_hooks_at_dispatch: list[int] = []
    dispatch = server.dispatch_command_exit

    def record_trusted_hooks(origin: str, token: str, command: ledger.JsonObject) -> object:
        config = json.loads(codex_config_path(codex_home).read_text(encoding="utf-8"))
        trusted_hooks_at_dispatch.append(len(config["hooks.state"]))
        return dispatch(origin, token, command)

    monkeypatch.setattr("golem.t3_code.dispatch_command_exit", record_trusted_hooks)
    cli.main(
        [
            *["run", support.PARENT_PROMPT, *T3_CODEX_ARGUMENTS, "--gate", "false"],
            *["--then", support.CHILD_PROMPT, "--", "--provider", "codex"],
        ]
    )
    parent = support.read_task(ledger_path, support.PARENT_ID)

    cli.main(["_execute", support.PARENT_ID, parent["session_id"]])

    assert trusted_hooks_at_dispatch
    assert trusted_hooks_at_dispatch[0] == len(golem_commands())


@pytest.mark.parametrize("arguments", [[], ["--gate", "true"]], ids=["ungated", "no-follow-up"])
def test_codex_task_without_gated_follow_up_gets_no_hooks(
    installed_launch_agent, fake_commands, repository, ledger_path, arguments
):
    trust_project(repository)
    then_arguments = [] if arguments else ["--then", support.CHILD_PROMPT]
    cli.main(["run", support.PROMPT, *CODEX_ARGUMENTS, *arguments, *then_arguments])
    task = support.read_task(ledger_path)

    assert cli.main(["_execute", support.TASK_ID, task["session_id"]]) == 0

    assert not hooks_file(repository).exists()
    assert not any(trusted_session_hooks(fake_commands))


@pytest.mark.parametrize("parent_status", [ledger.STATUS_RUNNING, ledger.STATUS_BLOCKED])
@pytest.mark.parametrize(
    "requeue_arguments",
    [
        ["run", support.CHILD_PROMPT, "--after", support.PARENT_ID],
        ["retry", support.CHILD_ID],
    ],
    ids=["run-after", "retry"],
)
def test_follow_up_added_later_adds_hooks(
    installed_launch_agent, repository, ledger_path, parent_status, requeue_arguments
):
    trust_project(repository)
    write_codex_chain(ledger_path, parent_status, gate_stop_reason=support.GATE_STOP_REASON)
    assert cli.main(["cancel", support.CHILD_ID]) == 0
    assert not hooks_file(repository).exists()

    assert cli.main(requeue_arguments) == 0

    assert hooks_file(repository).exists()
    state = json.loads(codex_config_path().read_text(encoding="utf-8"))["hooks.state"]
    assert len(state) == len(golem_commands())


@pytest.mark.parametrize(
    ("answer", "is_trusted"), [("y", True), ("", False), (None, False)], ids=["yes", "no", "no-tty"]
)
def test_untrusted_project_is_trusted_only_after_a_yes(
    installed_launch_agent,
    fake_commands,
    repository,
    ledger_path,
    monkeypatch,
    capsys,
    answer,
    is_trusted,
):
    monkeypatch.setattr(board, "is_terminal", lambda: answer is not None)
    monkeypatch.setattr("builtins.input", lambda _prompt: answer)

    support.schedule_gated_chain(ledger_path, "false", *CODEX_ARGUMENTS)
    creation_warnings = capsys.readouterr().err
    parent = support.read_task(ledger_path, support.PARENT_ID)
    assert cli.main(["_execute", support.PARENT_ID, parent["session_id"]]) == 0

    assert (WARNING in creation_warnings) != is_trusted
    assert (WARNING in capsys.readouterr().err) != is_trusted
    assert hooks_file(repository).exists() == is_trusted
    assert trusted_session_hooks(fake_commands) == [golem_commands() if is_trusted else set()]


def test_tracked_hooks_file_is_left_alone(
    installed_launch_agent, fake_commands, repository, ledger_path, capsys
):
    trust_project(repository)
    hooks_file(repository).parent.mkdir()
    hooks_file(repository).write_text(json.dumps(USER_HOOKS), encoding="utf-8")
    support.git_output(repository, "add", ".codex/hooks.json")
    support.git_output(repository, "commit", "-qm", "hooks")

    support.schedule_gated_chain(ledger_path, "false", *CODEX_ARGUMENTS)

    assert WARNING in capsys.readouterr().err
    parent = support.read_task(ledger_path, support.PARENT_ID)
    assert cli.main(["_execute", support.PARENT_ID, parent["session_id"]]) == 0
    assert json.loads(hooks_file(repository).read_text(encoding="utf-8")) == USER_HOOKS
    assert trusted_session_hooks(fake_commands) == [set()]


def test_codex_failure_does_not_fail_the_task(
    installed_launch_agent, repository, ledger_path, monkeypatch, capsys
):
    def fail_request(*_arguments: object) -> None:
        raise codex_hooks.CodexHooksError("unavailable")

    monkeypatch.setattr(codex_hooks, "app_server_result", fail_request)

    support.run_gated_chain(ledger_path, "true", *CODEX_ARGUMENTS)

    assert WARNING in capsys.readouterr().err
    statuses = {task["status"] for task in support.read_tasks(ledger_path).values()}
    assert statuses == {ledger.STATUS_FINISHED}


def test_bare_repository_worktree_warns_without_asking_for_trust(
    installed_launch_agent, git_repository, tmp_path, monkeypatch, capsys
):
    bare_path = tmp_path / "workspace.git"
    worktree = tmp_path / "bare-worktree"
    support.git_output(tmp_path, "clone", "-q", "--bare", str(git_repository), str(bare_path))
    support.git_output(bare_path, "worktree", "add", "-q", "-b", "bare", str(worktree))
    monkeypatch.chdir(worktree)
    monkeypatch.setattr(board, "is_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: pytest.fail("asked for trust"))

    assert cli.main(["run", support.PROMPT, *CODEX_ARGUMENTS, "--gate", "true"]) == 0

    assert WARNING in capsys.readouterr().err


def test_follow_up_of_ungated_task_adds_hooks_of_its_gated_ancestor(
    installed_launch_agent, repository, ledger_path
):
    trust_project(repository)
    write_codex_chain(ledger_path, ledger.STATUS_FINISHED)
    tasks = support.read_tasks(ledger_path)
    tasks[support.CHILD_ID]["status"] = ledger.STATUS_FINISHED
    support.write_tasks(ledger_path, tasks)

    assert cli.main(["run", support.GRANDCHILD_PROMPT, "--after", support.CHILD_ID]) == 0

    assert hooks_file(repository).exists()


def test_hooks_and_folders_stay_until_every_chain_in_the_repository_ends(repository, ledger_path):
    trust_project(repository)
    worktree = support.git_worktree(repository)
    (worktree / ".codex").mkdir()
    write_codex_chain(ledger_path)
    other_parent_id, other_child_id = "wor2", "wor2-2"
    tasks = support.read_tasks(ledger_path)
    tasks[other_parent_id] = tasks[support.PARENT_ID] | {"worktree": str(worktree)}
    tasks[other_child_id] = tasks[support.CHILD_ID] | {"after": other_parent_id}
    support.write_tasks(ledger_path, tasks)
    codex_hooks.install_hooks(support.PARENT_ID)
    codex_hooks.install_hooks(other_parent_id)

    assert cli.main(["cancel", support.CHILD_ID]) == 0
    assert hooks_file(repository).exists()

    assert cli.main(["cancel", other_child_id]) == 0
    assert not hooks_file(repository).parent.exists()
    assert (worktree / ".codex").is_dir()


def test_launch_agent_pass_removes_hooks_of_abandoned_follow_up(repository, ledger_path):
    trust_project(repository)
    write_codex_chain(ledger_path, ledger.STATUS_FINISHED)
    codex_hooks.install_hooks(support.PARENT_ID)
    tasks = support.read_tasks(ledger_path)
    tasks[support.CHILD_ID]["status"] = ledger.STATUS_RUNNING
    support.write_tasks(ledger_path, tasks)
    assert hooks_file(repository).exists()

    launch_agent.run_launch_agent_pass()

    assert not hooks_file(repository).exists()


@pytest.mark.parametrize(
    ("session_id", "child_status", "is_golem_started"),
    [
        (t3_support.CODEX_THREAD, ledger.STATUS_RUNNING, True),
        (t3_support.CODEX_THREAD, ledger.STATUS_WAITING, False),
        (f"{support.CHILD_ID}-session", ledger.STATUS_RUNNING, False),
        ("unknown-session", ledger.STATUS_RUNNING, False),
    ],
    ids=["stopped-session", "follow-up-waiting", "follow-up-session", "unknown-session"],
)
def test_pre_tool_use_command_starts_golem_only_for_a_session_with_a_running_follow_up(
    ledger_path, tmp_path, monkeypatch, session_id, child_status, is_golem_started
):
    golem_input_path = tmp_path / "golem-input"
    monkeypatch.setattr(
        spawn,
        "golem_command",
        lambda: ["/bin/sh", "-c", f"cat > {shlex.quote(str(golem_input_path))}"],
    )
    write_codex_chain(ledger_path, ledger.STATUS_FINISHED)
    with ledger.locked_tasks() as tasks:
        tasks[support.CHILD_ID]["status"] = child_status
        tasks[support.CHILD_ID]["prompt"] = "changed"
    hook_input = json.dumps({"session_id": session_id, "tool_input": {"command": "printf '%s\\n'"}})

    result = spawn.subprocess.run(
        [
            "/bin/sh",
            "-c",
            claude_hooks.hook_command_line(claude_hooks.HOOK_ARGUMENT_PRE_TOOL_USE),
        ],
        input=hook_input,
        capture_output=True,
        text=True,
        check=True,
    )

    assert (result.stdout, result.stderr) == ("", "")
    assert golem_input_path.exists() == is_golem_started
    if is_golem_started:
        assert golem_input_path.read_text(encoding="utf-8") == hook_input
