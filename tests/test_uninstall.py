import os

import pytest

from golem import app_install, board, cli, config, launch_agent, ledger
from tests import support

APP_BINARY_DIRECTORY = "Contents/MacOS"


@pytest.fixture
def uv_tools(monkeypatch, tmp_path, fake_commands):
    tool_directory = tmp_path / "uv-tools"
    (tool_directory / "golem").mkdir(parents=True)
    command_path = tmp_path / "uv-bin"
    command_path.mkdir()
    plist_path = launch_agent.launch_agent_plist_path()
    (command_path / "uv").write_text(
        f"""#!/bin/sh
case "$2" in
    dir) printf '%s\\n' "{tool_directory}" ;;
    uninstall)
        [ ! -e "{plist_path}" ] || {{ echo "the launch agent outlived golem" >&2; exit 1; }}
        rm -rf "{tool_directory}/$3" ;;
esac
""",
        encoding="utf-8",
    )
    (command_path / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{command_path}{os.pathsep}{os.environ['PATH']}")
    return tool_directory


def create_app_bundle(bundle):
    (bundle / APP_BINARY_DIRECTORY).mkdir(parents=True)
    return bundle


@pytest.mark.parametrize("app_install_kind", ["bundle", "symlink", None])
def test_uninstall_removes_golem_and_keeps_state(
    installed_launch_agent, applications, running_app, uv_tools, tmp_path, app_install_kind
):
    kept_files = [ledger.state_directory() / "kept", config.config_path().parent / "kept"]
    for path in kept_files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    if app_install_kind == "bundle":
        create_app_bundle(applications / app_install.APP_NAME)
    if app_install_kind == "symlink":
        (applications / app_install.APP_NAME).symlink_to(
            create_app_bundle(tmp_path / "build" / app_install.APP_NAME)
        )
    if app_install_kind is not None:
        running_app.touch()

    assert cli.main(["uninstall"]) == 0

    assert not launch_agent.launch_agent_plist_path().exists()
    assert not (applications / app_install.APP_NAME).is_symlink()
    assert not (applications / app_install.APP_NAME).exists()
    assert not running_app.exists()
    assert not (uv_tools / "golem").exists()
    assert all(path.exists() for path in kept_files)


def test_failed_step_stops_and_names_the_step(
    installed_launch_agent, applications, running_app, uv_tools
):
    (create_app_bundle(applications / app_install.APP_NAME) / APP_BINARY_DIRECTORY).chmod(0o555)
    running_app.touch()

    with pytest.raises(SystemExit, match="failed to remove the golem app"):
        cli.main(["uninstall"])

    assert running_app.exists()
    assert (uv_tools / "golem").exists()


@pytest.mark.parametrize(
    ("arguments", "is_terminal", "answer", "is_uninstalled"),
    [
        (["uninstall"], True, "y", True),
        (["uninstall"], True, "", False),
        (["uninstall"], False, "y", False),
        (["uninstall", "--yes"], False, "", True),
    ],
)
def test_uninstall_asks_before_stopping_unfinished_tasks(
    monkeypatch,
    ledger_path,
    installed_launch_agent,
    applications,
    uv_tools,
    arguments,
    is_terminal,
    answer,
    is_uninstalled,
):
    support.write_task(ledger_path, ledger.STATUS_RUNNING)
    monkeypatch.setattr(board, "is_terminal", lambda: is_terminal)
    monkeypatch.setattr("builtins.input", lambda _: answer)

    assert cli.main(arguments) == (0 if is_uninstalled else 1)

    assert launch_agent.launch_agent_plist_path().exists() != is_uninstalled
    assert (uv_tools / "golem").exists() != is_uninstalled
