from pathlib import Path

import pexpect
import pytest

from golem import spawn

SCRIPT = Path(__file__).resolve().parent.parent / "install.sh"
APP_INSTALL = "golem app install"
AGENT_INSTALL = "golem agent install"
TIMEOUT_SECONDS = 10
FAKES = {
    "uname": 'printf "%s\\n" "$INSTALL_UNAME"',
    "curl": 'case "$*" in *astral.sh*) printf "%s\\n" "$INSTALL_UV_INSTALLER" ;;'
    ' *) printf "%s" "$INSTALL_RELEASE_URL" ;; esac',
    "uv": 'case "$*" in "tool dir --bin") printf "%s\\n" "$INSTALL_TOOL_BIN" ;;'
    ' "tool update-shell") case ":$PATH:" in *":$INSTALL_TOOL_BIN:"*) ;;'
    ' *) printf "%s\\n" "$INSTALL_TOOL_BIN" >> "$HOME/.zshenv" ;; esac ;; esac',
    "golem": '[ "$1" = "$INSTALL_FAILING_GOLEM_COMMAND" ] && exit 1; exit 0',
}


@pytest.fixture
def install_environment(tmp_path):
    bin_path = tmp_path / "install-bin"
    bin_path.mkdir()
    for name, body in FAKES.items():
        fake_path = bin_path / name
        fake_path.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "{name} $*" >> "$INSTALL_LOG"\n{body}\n', encoding="utf-8"
        )
        fake_path.chmod(0o755)
    return {
        "PATH": str(bin_path),
        "HOME": str(tmp_path),
        "INSTALL_TOOL_BIN": str(tmp_path / "tool-bin"),
        "INSTALL_LOG": str(tmp_path / "install-log"),
        "INSTALL_UNAME": "Darwin",
        "INSTALL_RELEASE_URL": "https://github.com/Bdeering1/golem/releases/tag/v1.0.0",
        "INSTALL_FAILING_GOLEM_COMMAND": "",
        "INSTALL_UV_INSTALLER": "",
    }


def commands_run(environment: dict[str, str]) -> list[str]:
    log_path = Path(environment["INSTALL_LOG"])
    return log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []


def run_without_terminal(environment: dict[str, str], *arguments: str):
    return spawn.subprocess.run(
        ["/bin/sh", str(SCRIPT), *arguments],
        env=environment,
        capture_output=True,
        text=True,
        start_new_session=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )


@pytest.mark.parametrize(
    ("arguments", "is_app_installed"),
    [
        (("--app",), True),
        (("--yes",), True),
        (("--no-app",), False),
        (("--yes", "--no-app"), False),
        ((), False),
    ],
)
def test_app_question_without_terminal(install_environment, tmp_path, arguments, is_app_installed):
    result = run_without_terminal(install_environment, *arguments)

    assert result.returncode == 0, result.stderr
    assert AGENT_INSTALL in commands_run(install_environment)
    assert (APP_INSTALL in commands_run(install_environment)) is is_app_installed
    if not is_app_installed:
        assert APP_INSTALL in result.stdout


@pytest.mark.parametrize(("answer", "is_app_installed"), [("y", True), ("", False)])
def test_app_question_reads_terminal(install_environment, answer, is_app_installed):
    child = pexpect.spawn(
        "/bin/sh", [str(SCRIPT)], env=install_environment, timeout=TIMEOUT_SECONDS
    )
    child.expect(r"\[y/N\]")
    child.sendline(answer)
    child.expect(pexpect.EOF)
    child.close()

    assert child.exitstatus == 0
    assert (APP_INSTALL in commands_run(install_environment)) is is_app_installed


def test_other_systems_stop_before_changes(install_environment):
    install_environment["INSTALL_UNAME"] = "Linux"

    result = run_without_terminal(install_environment, "--app")

    assert result.returncode != 0
    assert commands_run(install_environment) == ["uname -s"]


def test_failed_step_stops_and_names_step(install_environment):
    install_environment["INSTALL_FAILING_GOLEM_COMMAND"] = "agent"

    result = run_without_terminal(install_environment, "--app")

    assert result.returncode != 0
    assert "launch agent" in result.stderr
    assert APP_INSTALL not in commands_run(install_environment)


def test_no_latest_release_stops_before_installing_golem(install_environment):
    install_environment["INSTALL_RELEASE_URL"] = "https://github.com/Bdeering1/golem/releases"

    result = run_without_terminal(install_environment, "--app")

    assert result.returncode != 0
    assert "no release" in result.stderr
    assert not any(command.startswith("uv") for command in commands_run(install_environment))


@pytest.mark.parametrize("is_uv_install_dir_set", [True, False])
def test_missing_uv_installs_uv_then_latest_golem_on_new_shell_path(
    install_environment, tmp_path, is_uv_install_dir_set
):
    uv_source = tmp_path / "uv-source"
    (tmp_path / "install-bin" / "uv").rename(uv_source)
    tool_bin = tmp_path / ".local" / "bin"
    uv_dir = tmp_path / "uv-dir" if is_uv_install_dir_set else tool_bin
    install_environment["PATH"] += ":/bin"
    install_environment["INSTALL_TOOL_BIN"] = str(tool_bin)
    install_environment["INSTALL_UV_INSTALLER"] = (
        f'mkdir -p "{uv_dir}" && mv "{uv_source}" "{uv_dir}/uv"'
    )
    if is_uv_install_dir_set:
        install_environment["UV_INSTALL_DIR"] = str(uv_dir)

    result = run_without_terminal(install_environment, "--no-app")

    assert result.returncode == 0, result.stderr
    assert (
        "uv tool install --reinstall git+https://github.com/Bdeering1/golem@v1.0.0"
        in commands_run(install_environment)
    )
    assert (tmp_path / ".zshenv").exists() is is_uv_install_dir_set
