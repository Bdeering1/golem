import os
import shutil
import subprocess
from pathlib import Path

from golem import app_install, config, launch_agent, ledger
from golem.worktrees import worktree_cleanup

UV_TOOL_NAME = "golem"


def remove_launch_agent() -> bool:
    if not launch_agent.launch_agent_plist_path().exists():
        return False
    launch_agent.uninstall_launch_agent()
    return True


def remove_app() -> bool:
    apps = [
        directory / app_install.APP_NAME
        for directory in app_install.application_directories()
        if (directory / app_install.APP_NAME).exists()
    ]
    (ledger.state_directory() / app_install.LOGIN_ITEM_MARKER_NAME).unlink(missing_ok=True)
    if not apps:
        return False
    for app in apps:
        if not app_install.is_removable(app) or not os.access(app.parent, os.W_OK):
            raise SystemExit(f"golem: can't delete {app}; delete it with sudo and try again")
    app_install.quit_app()
    for app in apps:
        if app.is_symlink():
            app.unlink()
        else:
            shutil.rmtree(app)
    return True


def uv_tool_output(arguments: list[str]) -> str:
    result = subprocess.run(["uv", "tool", *arguments], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise SystemExit(result.stderr.strip() or f"uv tool {arguments[0]} failed")
    return result.stdout


def remove_uv_tool() -> bool:
    if shutil.which("uv") is None:
        return False
    if not (Path(uv_tool_output(["dir"]).strip()) / UV_TOOL_NAME).exists():
        return False
    uv_tool_output(["uninstall", UV_TOOL_NAME])
    return True


def kept_files_message() -> str:
    worktree_paths = sorted(
        path
        for path in worktree_cleanup.known_worktree_paths(
            ledger.load_tasks(), ledger.load_worktrees()
        )
        if Path(path).is_dir()
    )
    lines = [
        f"golem: kept the config directory {config.config_path().parent}",
        (
            f"golem: kept the state directory {ledger.state_directory()}, with task history "
            "and Claude account logins"
        ),
    ]
    if worktree_paths:
        lines.append("golem: kept the worktrees golem created:")
        lines.extend(f"  {path}" for path in worktree_paths)
    return "\n".join(lines)


def uninstall() -> int:
    # Built before removing golem, which can delete the modules this process would import.
    message = kept_files_message()
    for name, remove in (
        ("the launch agent", remove_launch_agent),
        ("the golem app", remove_app),
        ("golem", remove_uv_tool),
    ):
        try:
            is_removed = remove()
        except SystemExit as error:
            raise SystemExit(
                f"golem: failed to remove {name}: {str(error.code).removeprefix('golem: ')}"
            ) from None
        except OSError as error:
            raise SystemExit(f"golem: failed to remove {name}: {error}") from None
        print(f"golem: removed {name}" if is_removed else f"golem: {name} is not installed")
    print(message)
    return 0
