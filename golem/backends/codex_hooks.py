import sys
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

from golem import ledger, spawn
from golem.backends import claude_hooks, codex, registry, t3
from golem.worktrees import git

GIT_FOLDER = ".git"
CODEX_FOLDER = ".codex"
HOOKS_FILE = "hooks.json"
TRUSTED = "trusted"
REQUEST_ID = 2

# Each path golem added, mapped to the hooks file it was added for.
type AddedPaths = dict[str, str]


class CodexHooksError(Exception):
    pass


@dataclass(frozen=True)
class HooksLocation:
    project: Path
    hooks_path: Path
    worktree_folder: Path | None = None


def hooks_location(directory: str) -> HooksLocation:
    hooks_path = Path(directory, CODEX_FOLDER, HOOKS_FILE)
    result = git.run_git(
        directory,
        "rev-parse",
        "--path-format=absolute",
        "--git-dir",
        "--git-common-dir",
        "--show-toplevel",
    )
    if result.returncode:
        return HooksLocation(Path(directory), hooks_path)
    git_directory, common_directory, toplevel = result.stdout.splitlines()
    # Codex reads a linked worktree's hooks from the main checkout, which a bare repository lacks.
    if git_directory == common_directory or Path(common_directory).name != GIT_FOLDER:
        return HooksLocation(Path(toplevel), hooks_path)
    main_checkout = Path(common_directory).parent
    return HooksLocation(
        main_checkout,
        main_checkout / CODEX_FOLDER / HOOKS_FILE,
        worktree_folder=Path(toplevel, CODEX_FOLDER),
    )


def planned_hooks_location(cwd: str, *, is_no_worktree: bool) -> HooksLocation | None:
    """Return None when Codex would need to trust the task's new worktree by itself."""
    location = hooks_location(cwd)
    common_directory = git.git_common_directory(cwd)
    if is_no_worktree or common_directory is None:
        return location
    if Path(common_directory).name != GIT_FOLDER:
        return None
    return replace(location, hooks_path=location.project / CODEX_FOLDER / HOOKS_FILE)


def is_hooks_file_tracked(location: HooksLocation) -> bool:
    tracked_files = git.run_git(
        str(location.hooks_path.parent.parent), "ls-files", f"{CODEX_FOLDER}/{HOOKS_FILE}"
    )
    return bool(tracked_files.stdout)


def print_skipped_hooks_warning(reason: str) -> None:
    print(
        f"golem: warning: Codex hooks not added, so a stopped chain needs golem continue: {reason}",
        file=sys.stderr,
    )


def tracked_reason(location: HooksLocation) -> str:
    return f"the repository tracks {location.hooks_path}"


def untrusted_reason(location: HooksLocation) -> str:
    return f"{location.project} is not a trusted Codex project"


def app_server_result(
    environment: dict[str, str], method: str, params: ledger.JsonObject
) -> ledger.JsonObject:
    try:
        responses = codex.codex_app_server_responses(
            environment, [{"id": REQUEST_ID, "method": method, "params": params}]
        )
    except SystemExit as error:
        raise CodexHooksError(f"Codex app-server could not run {method}") from error
    return ledger.json_object(responses[REQUEST_ID]["result"]) or {}


def update_config(environment: dict[str, str], key_path: str, value: ledger.JsonObject) -> None:
    edit = {"keyPath": key_path, "mergeStrategy": "upsert", "value": value}
    app_server_result(environment, "config/batchWrite", {"edits": [edit]})


def is_project_trusted(environment: dict[str, str], project: Path) -> bool:
    config = ledger.json_object(app_server_result(environment, "config/read", {}).get("config"))
    projects = ledger.json_object((config or {}).get("projects")) or {}
    project_settings = ledger.json_object(projects.get(str(project))) or {}
    return project_settings.get("trust_level") == TRUSTED


def trust_project(environment: dict[str, str], project: Path) -> None:
    update_config(environment, "projects", {str(project): {"trust_level": TRUSTED}})


def trust_hooks(environment: dict[str, str], directory: str) -> None:
    listing = app_server_result(environment, "hooks/list", {"cwds": [directory]})
    golem_commands = {
        claude_hooks.hook_command_line(argument)
        for argument in claude_hooks.HOOK_EVENT_ARGUMENTS.values()
    }
    golem_hooks = [
        hook
        for entry in t3.json_objects(listing.get("data"))
        for hook in t3.json_objects(entry.get("hooks"))
        if hook.get("command") in golem_commands
    ]
    if not golem_hooks:
        raise CodexHooksError("Codex did not load them; golem needs Codex 0.131 or later")
    trusted_hashes: ledger.JsonObject = {
        str(hook["key"]): {"trusted_hash": hook["currentHash"]}
        for hook in golem_hooks
        if hook.get("trustStatus") != TRUSTED
    }
    if trusted_hashes:
        update_config(environment, "hooks.state", trusted_hashes)


def added_paths_path() -> Path:
    return ledger.state_directory() / "codex_hooks.json"


def load_added_paths() -> AddedPaths:
    return {
        path: hooks_path
        for path, hooks_path in ledger.load_state_file(added_paths_path()).items()
        if isinstance(hooks_path, str)
    }


def add_hooks(location: HooksLocation) -> None:
    hooks_path = str(location.hooks_path)
    folders = [location.hooks_path.parent]
    if location.worktree_folder is not None:
        folders.append(location.worktree_folder)
    added_paths = load_added_paths()
    added_paths[hooks_path] = hooks_path
    added_paths.update({str(folder): hooks_path for folder in folders if not folder.exists()})
    ledger.save_json(added_paths_path(), added_paths)
    try:
        for folder in folders:
            folder.mkdir(exist_ok=True)
    except OSError as error:
        raise CodexHooksError(str(error)) from error
    if not claude_hooks.add_hooks(location.hooks_path):
        raise CodexHooksError(f"could not update {hooks_path}")


def is_hook_needed(tasks: ledger.Tasks, task_id: str) -> bool:
    task = tasks.get(task_id)
    return (
        task is not None
        and "gate" in task
        and registry.agent_backend_id(task["backend"], task["agent_args"]) == ledger.BACKEND_CODEX
        and "started_at" in task
        and task["status"] not in {ledger.STATUS_FAILED, ledger.STATUS_CANCELLED}
        and claude_hooks.has_pending_follow_up(tasks, task_id)
    )


def install_hooks(task_id: str) -> None:
    tasks = ledger.load_tasks()
    if not is_hook_needed(tasks, task_id):
        return
    task = tasks[task_id]
    directory = ledger.task_directory(task)
    location = hooks_location(directory)
    environment = spawn.task_environment(task)
    if is_hooks_file_tracked(location):
        print_skipped_hooks_warning(tracked_reason(location))
        return
    try:
        if not is_project_trusted(environment, location.project):
            print_skipped_hooks_warning(untrusted_reason(location))
            return
        with ledger.locked_tasks() as locked_tasks_by_id:
            if not is_hook_needed(locked_tasks_by_id, task_id):
                return
            add_hooks(location)
        trust_hooks(environment, directory)
    except CodexHooksError as error:
        print_skipped_hooks_warning(str(error))


def install_nearest_hooks(task_id: str | None) -> None:
    """Install the hooks of the task, or of its closest ancestor that needs them."""
    tasks = ledger.load_tasks()
    while task_id is not None and task_id in tasks:
        if is_hook_needed(tasks, task_id):
            install_hooks(task_id)
            return
        task_id = tasks[task_id].get("after")


def remove_unneeded_hooks() -> None:
    with ledger.locked_tasks() as tasks:
        added_paths = load_added_paths()
        if not added_paths:
            return
        needed_hooks_paths = {
            str(hooks_location(ledger.task_directory(task)).hooks_path)
            for task_id, task in tasks.items()
            if is_hook_needed(tasks, task_id)
        }
        unneeded_hooks_paths = set(added_paths.values()) - needed_hooks_paths
        for hooks_path in unneeded_hooks_paths:
            claude_hooks.delete_hooks(Path(hooks_path))
        for path, hooks_path in added_paths.items():
            if hooks_path in unneeded_hooks_paths and path != hooks_path:
                with suppress(OSError):
                    Path(path).rmdir()
        ledger.save_json(
            added_paths_path(),
            {
                path: hooks_path
                for path, hooks_path in added_paths.items()
                if hooks_path not in unneeded_hooks_paths
            },
        )
