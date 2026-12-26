import json
import os
import shutil
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

from golem import ledger, t3_code

CONFIG_DIRECTORY_VARIABLE = "CLAUDE_CONFIG_DIR"
TOKEN_VARIABLES = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")
PRIVATE_ENTRY_PREFIXES = (
    ".claude.json",
    "backups",
    ".credentials.json",
    "rm-guard",
    ".last-update-result.json",
    "mcp-needs-auth-cache.json",
    "policy-limits.json",
    "remote-settings.json",
)
DEFAULT_ACCOUNT_NUMBER = 0
UNKNOWN = "unknown"
FOLDER_LINK = "folder"
LINK_SYNC_LOCK_NAME = "links.lock"
CLAUDE_AUTH_COMMAND = ("claude", "auth")
ACCOUNT_LABEL = "{email} ({org_name})"
LOGIN_FAILED_MESSAGE = "golem: Claude login failed"
T3_INSTANCE_ID_TEMPLATE = "golem-claude-{number}"


class Account(TypedDict):
    email: str
    org_id: str
    org_name: str


class AccountRecords(TypedDict):
    next_number: int
    accounts: dict[str, Account]


def accounts_directory() -> Path:
    return ledger.state_directory() / "accounts"


def account_directory(number: int) -> Path:
    return accounts_directory() / str(number)


def account_records_path() -> Path:
    return ledger.state_directory() / "accounts.json"


def load_account_records() -> AccountRecords:
    stored = ledger.load_state_file(account_records_path())
    return {
        "next_number": cast("int", stored.get("next_number", 1)),
        "accounts": cast("dict[str, Account]", stored.get("accounts", {})),
    }


def is_account_config_directory(path_text: str) -> bool:
    return Path(path_text).resolve().is_relative_to(accounts_directory().resolve())


def is_private_entry(name: str) -> bool:
    return name.startswith(PRIVATE_ENTRY_PREFIXES)


def folder_links_path(number: int) -> Path:
    return accounts_directory() / f"{number}.folder-links.json"


def recorded_folder_links(path: Path) -> set[str]:
    try:
        link_types = ledger.json_object(ledger.parse_json(path.read_text(encoding="utf-8")))
    except FileNotFoundError, ValueError:
        return set()
    return {name for name, link_type in (link_types or {}).items() if link_type == FOLDER_LINK}


def merge_folder(shadow_folder: Path, source_folder: Path) -> None:
    for shadow_path in shadow_folder.iterdir():
        source_path = source_folder / shadow_path.name
        if not source_path.exists(follow_symlinks=False):
            shutil.move(shadow_path, source_path)
        elif shadow_path.is_dir(follow_symlinks=False) and source_path.is_dir():
            merge_folder(shadow_path, source_path)
        elif shadow_path.is_dir(follow_symlinks=False):
            shutil.rmtree(shadow_path)
        else:
            shadow_path.unlink()
    shadow_folder.rmdir()


def link_shared_entries(source_directory: Path, number: int) -> None:
    if not source_directory.is_dir():
        return
    shadow_directory = account_directory(number)
    record_path = folder_links_path(number)
    recorded_names = recorded_folder_links(record_path)
    for shadow_path in shadow_directory.iterdir():
        source_path = source_directory / shadow_path.name
        if is_private_entry(shadow_path.name):
            if shadow_path.is_symlink():
                shadow_path.unlink()
        elif shadow_path.is_symlink():
            if shadow_path.name in recorded_names and not shadow_path.exists():
                with suppress(FileExistsError):
                    (shadow_directory / shadow_path.readlink()).mkdir()
        elif not source_path.exists(follow_symlinks=False):
            with suppress(FileNotFoundError):
                shutil.move(shadow_path, source_path)
        elif shadow_path.is_dir(follow_symlinks=False) and source_path.is_dir():
            merge_folder(shadow_path, source_path)
        else:
            raise SystemExit(f"golem: {shadow_path} and {source_path} both exist; remove one")
    for source_path in source_directory.iterdir():
        shadow_path = shadow_directory / source_path.name
        if is_private_entry(source_path.name) or shadow_path.exists(follow_symlinks=False):
            continue
        with suppress(FileExistsError):
            shadow_path.symlink_to(source_path)
    # A broken link can't show whether its target was a folder, so golem records folder links.
    folder_link_names = {
        path.name
        for path in shadow_directory.iterdir()
        if path.is_symlink() and (path.is_dir() or path.name in recorded_names)
    }
    if folder_link_names != recorded_names:
        ledger.save_json(record_path, dict.fromkeys(sorted(folder_link_names), FOLDER_LINK))


def account_environment_without_link_sync(
    environment: dict[str, str], account_number: int | None
) -> dict[str, str]:
    environment = dict(environment)
    config_directory = environment.get(CONFIG_DIRECTORY_VARIABLE)
    if not config_directory or is_account_config_directory(config_directory):
        environment.pop(CONFIG_DIRECTORY_VARIABLE, None)
    if account_number is None:
        return environment
    shadow_directory = account_directory(account_number)
    if not shadow_directory.is_dir():
        raise SystemExit(f"golem: account {account_number} was removed")
    for name in TOKEN_VARIABLES:
        environment.pop(name, None)
    environment[CONFIG_DIRECTORY_VARIABLE] = str(shadow_directory)
    return environment


def default_config_directory(environment: dict[str, str]) -> Path:
    default_environment = account_environment_without_link_sync(environment, None)
    return Path(default_environment.get(CONFIG_DIRECTORY_VARIABLE, str(Path.home() / ".claude")))


def account_environment(environment: dict[str, str], account_number: int | None) -> dict[str, str]:
    shadow_environment = account_environment_without_link_sync(environment, account_number)
    if account_number is None:
        return shadow_environment
    with ledger.file_lock(accounts_directory() / LINK_SYNC_LOCK_NAME):
        link_shared_entries(default_config_directory(environment), account_number)
    return shadow_environment


def t3_instance_id(number: int) -> str:
    return T3_INSTANCE_ID_TEMPLATE.format(number=number)


def t3_claude_instance(account_number: int | None) -> t3_code.ClaudeInstance | None:
    if account_number is None:
        return None
    environment = account_environment(os.environ.copy(), account_number)
    account = load_account_records()["accounts"][str(account_number)]
    return t3_code.ClaudeInstance(
        t3_instance_id(account_number),
        ACCOUNT_LABEL.format_map(account),
        environment[CONFIG_DIRECTORY_VARIABLE],
    )


def logged_in_account(environment: dict[str, str]) -> Account | None:
    try:
        result = subprocess.run(
            [*CLAUDE_AUTH_COMMAND, "status", "--json"],
            env=environment,
            capture_output=True,
            encoding="utf-8",
            check=False,
        )
        status = cast("object", json.loads(result.stdout))
    except OSError, json.JSONDecodeError:
        return None
    if result.returncode != 0 or not isinstance(status, dict):
        return None
    fields = cast("dict[str, object]", status)
    email, org_id, org_name = fields.get("email"), fields.get("orgId"), fields.get("orgName")
    if (
        fields.get("loggedIn") is not True
        or not isinstance(email, str)
        or not isinstance(org_id, str)
        or not isinstance(org_name, str)
    ):
        return None
    return {"email": email, "org_id": org_id, "org_name": org_name}


def logged_in_default_account(environment: dict[str, str]) -> Account | None:
    return logged_in_account(account_environment(environment, None))


def extra_accounts(records: AccountRecords) -> list[tuple[int, Account]]:
    return [(int(number), account) for number, account in records["accounts"].items()]


def known_accounts(
    records: AccountRecords, environment: dict[str, str]
) -> list[tuple[int, Account]]:
    default = logged_in_default_account(environment)
    accounts = extra_accounts(records)
    if default is None or any(is_same_account(default, account) for _, account in accounts):
        return accounts
    return [(DEFAULT_ACCOUNT_NUMBER, default), *accounts]


def account_lines(accounts: Sequence[tuple[int, Account | None]]) -> list[str]:
    columns = [
        (account["email"], account["org_name"]) if account else (UNKNOWN, UNKNOWN)
        for _, account in accounts
    ]
    email_width = max(len(email) for email, _ in columns)
    org_width = max(len(org_name) for _, org_name in columns)
    return [
        f"{email:<{email_width}}  {org_name:<{org_width}}  {number}"
        for (email, org_name), (number, _) in zip(columns, accounts, strict=True)
    ]


def matching_accounts(
    value: str,
    records: AccountRecords,
    load_known_accounts: Callable[[], list[tuple[int, Account]]],
    *,
    is_prefix_allowed: bool,
) -> list[tuple[int, Account | None]]:
    if value.isdecimal():
        number = int(value)
        if number == DEFAULT_ACCOUNT_NUMBER:
            return [(number, None)]
        account = records["accounts"].get(str(number))
        return [] if account is None else [(number, account)]
    candidates = load_known_accounts()
    lowered = value.lower()
    matches: list[tuple[int, Account | None]] = [
        item for item in candidates if item[1]["email"].lower() == lowered
    ]
    if matches or not is_prefix_allowed:
        return matches
    return [item for item in candidates if item[1]["email"].lower().startswith(lowered)]


def ambiguous_account_message(subject: str, matches: list[tuple[int, Account | None]]) -> str:
    lines = "\n".join(account_lines(matches))
    return f"{subject} matches more than one account; use its number:\n{lines}"


def resolved_account_number(value: str) -> int:
    records = load_account_records()
    matches = matching_accounts(
        value,
        records,
        lambda: known_accounts(records, os.environ.copy()),
        is_prefix_allowed=True,
    )
    if not matches:
        raise SystemExit(f"golem: unknown account: {value}")
    if len(matches) > 1:
        raise SystemExit(ambiguous_account_message(f"golem: {value}", matches))
    return matches[0][0]


def task_account_number(value: str | None) -> int | None:
    if value is None:
        return None
    number = resolved_account_number(value)
    return None if number == DEFAULT_ACCOUNT_NUMBER else number


def run_auth_logout(environment: dict[str, str]) -> int:
    return subprocess.run([*CLAUDE_AUTH_COMMAND, "logout"], env=environment, check=False).returncode


def run_auth_login(environment: dict[str, str]) -> None:
    try:
        result = subprocess.run([*CLAUDE_AUTH_COMMAND, "login"], env=environment, check=False)
    except KeyboardInterrupt:
        raise SystemExit(LOGIN_FAILED_MESSAGE) from None
    if result.returncode != 0:
        raise SystemExit(LOGIN_FAILED_MESSAGE)


def sign_in_extra_account(environment: dict[str, str]) -> Account:
    run_auth_login(environment)
    account = logged_in_account(environment)
    if account is None:
        run_auth_logout(environment)
        raise SystemExit(LOGIN_FAILED_MESSAGE)
    return account


def is_same_account(first: Account, second: Account) -> bool:
    return first["email"] == second["email"] and first["org_id"] == second["org_id"]


def sign_in_new_account(records: AccountRecords, environment: dict[str, str]) -> Account:
    account = sign_in_extra_account(environment)
    if any(
        is_same_account(account, other) for _, other in known_accounts(records, os.environ.copy())
    ):
        run_auth_logout(environment)
        raise SystemExit(f"golem: {ACCOUNT_LABEL.format_map(account)} is already signed in")
    return account


def add_account() -> int:
    records = load_account_records()
    number = records["next_number"]
    directory = account_directory(number)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        account = sign_in_new_account(records, account_environment(os.environ.copy(), number))
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        folder_links_path(number).unlink(missing_ok=True)
        raise
    records["accounts"][str(number)] = account
    records["next_number"] = number + 1
    ledger.save_json(account_records_path(), records)
    print(f"golem: added {ACCOUNT_LABEL.format_map(account)}")
    return 0


def list_accounts() -> int:
    records = load_account_records()
    accounts: list[tuple[int, Account | None]] = [
        (DEFAULT_ACCOUNT_NUMBER, logged_in_default_account(os.environ.copy())),
        *extra_accounts(records),
    ]
    print("\n".join(account_lines(accounts)))
    return 0


def print_account_directory(value: str) -> int:
    environment = account_environment(os.environ.copy(), task_account_number(value))
    config_directory = environment.get(CONFIG_DIRECTORY_VARIABLE)
    if config_directory:
        print(config_directory)
    return 0


def sign_in_account(value: str) -> int:
    number = task_account_number(value)
    environment = account_environment(os.environ.copy(), number)
    if number is None:
        run_auth_login(environment)
        return 0
    expected_account = load_account_records()["accounts"][str(number)]
    account = sign_in_extra_account(environment)
    if not is_same_account(account, expected_account):
        run_auth_logout(environment)
        raise SystemExit(
            f"golem: Claude signed in to {ACCOUNT_LABEL.format_map(account)}, "
            f"not {ACCOUNT_LABEL.format_map(expected_account)}"
        )
    return 0


def remove_account(value: str) -> tuple[int, Account]:
    number = resolved_account_number(value)
    if number == DEFAULT_ACCOUNT_NUMBER:
        raise SystemExit("golem: cannot remove the default Claude account")
    tasks = ledger.load_tasks()
    unfinished_task_ids = [
        task_id
        for task_id, task in tasks.items()
        if task.get("account") == number
        and (
            task.get("status") in ledger.UNFINISHED_STATUSES
            or (
                task.get("status") == ledger.STATUS_FINISHED
                and not ledger.is_counted_opened(tasks, task_id)
            )
        )
    ]
    if unfinished_task_ids:
        raise SystemExit(
            f"golem: account is used by unfinished tasks: {', '.join(unfinished_task_ids)}"
        )
    try:
        t3_code.remove_claude_instance(t3_instance_id(number))
    except t3_code.T3_CODE_ERRORS as error:
        raise SystemExit(
            f"golem: T3 Code could not remove the account: {error}; the account was not removed"
        ) from error
    if run_auth_logout(account_environment_without_link_sync(os.environ.copy(), number)) != 0:
        raise SystemExit("golem: Claude logout failed; the account was not removed")
    shutil.rmtree(account_directory(number))
    folder_links_path(number).unlink(missing_ok=True)
    records = load_account_records()
    account = records["accounts"].pop(str(number))
    ledger.save_json(account_records_path(), records)
    print(f"golem: removed {ACCOUNT_LABEL.format_map(account)}")
    return number, account
