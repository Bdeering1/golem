import os

import pytest

from golem import app_install, cli, launch_agent, ledger

APP_BINARY = "Contents/MacOS/golem-app"


@pytest.fixture
def uv_tools(monkeypatch, tmp_path, fake_commands, installed_launch_agent):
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


@pytest.fixture
def applications(monkeypatch, tmp_path):
    directory = tmp_path / "Applications"
    binary_directory = (directory / app_install.APP_NAME / APP_BINARY).parent
    binary_directory.mkdir(parents=True)
    monkeypatch.setattr(app_install, "SYSTEM_APPLICATIONS", directory)
    yield directory
    if binary_directory.exists():
        binary_directory.chmod(0o755)


@pytest.mark.parametrize("is_app_installed", [True, False])
def test_uninstall_removes_everything_and_keeps_state(
    applications, running_app, uv_tools, capsys, is_app_installed
):
    login_marker = ledger.state_directory() / app_install.LOGIN_ITEM_MARKER_NAME
    login_marker.touch()
    if is_app_installed:
        running_app.touch()
    else:
        (applications / app_install.APP_NAME).rename(applications.parent / "elsewhere.app")

    assert cli.main(["uninstall"]) == 0

    assert not launch_agent.launch_agent_plist_path().exists()
    assert not (applications / app_install.APP_NAME).exists()
    assert not running_app.exists()
    assert login_marker.exists() != is_app_installed
    assert not (uv_tools / "golem").exists()
    assert ledger.ledger_path().parent.is_dir()
    assert str(ledger.state_directory()) in capsys.readouterr().out


def test_failed_step_stops_and_names_the_step(applications, running_app, uv_tools):
    (applications / app_install.APP_NAME / APP_BINARY).parent.chmod(0o555)
    running_app.touch()

    with pytest.raises(SystemExit, match="failed to remove the golem app"):
        cli.main(["uninstall"])

    assert running_app.exists()
    assert (uv_tools / "golem").exists()
