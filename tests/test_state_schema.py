import json
import os
import typing
from pathlib import Path

from golem import accounts, ledger, migrations, task_ids, usage_windows
from golem.backends import codex_hooks

SNAPSHOT_PATH = Path(__file__).parent / "state_schema.json"
UPDATE_COMMAND = "UPDATE_STATE_SCHEMA=1 uv run pytest tests/test_state_schema.py"
STORED_TYPES: dict[str, object] = {
    "tasks.json": ledger.Tasks,
    "worktrees.json": ledger.Worktrees,
    "settings.json": ledger.Settings,
    "accounts.json": accounts.AccountRecords,
    "usage_windows.json": usage_windows.UsageWindowRecords,
    "task_counters.json": task_ids.TaskCounters,
    "codex_hooks.json": codex_hooks.AddedPaths,
}


def type_schema(hint) -> object:
    if isinstance(hint, typing.TypeAliasType):
        return type_schema(hint.__value__)
    if typing.is_typeddict(hint):
        return {
            name: [type_schema(field_hint), name in hint.__required_keys__]
            for name, field_hint in typing.get_type_hints(hint).items()
        }
    origin = typing.get_origin(hint)
    if origin is typing.Literal:
        return ["Literal", *typing.get_args(hint)]
    if origin is None:
        return hint.__name__
    return [origin.__name__, *map(type_schema, typing.get_args(hint))]


def breaking_changes(old, new, path: str) -> list[str]:
    if isinstance(old, dict) and isinstance(new, dict):
        changes = [
            f"{path}.{name} added as required" for name in new.keys() - old.keys() if new[name][1]
        ]
        for name, (old_hint, is_old_required) in old.items():
            if name not in new:
                changes.append(f"{path}.{name} removed")
                continue
            new_hint, is_new_required = new[name]
            if is_new_required != is_old_required:
                changes.append(
                    f"{path}.{name} became {'required' if is_new_required else 'optional'}"
                )
            changes += breaking_changes(old_hint, new_hint, f"{path}.{name}")
        return changes
    if (
        isinstance(old, list)
        and isinstance(new, list)
        and len(old) == len(new)
        and old[:1] == new[:1]
    ):
        return [
            change
            for pair in zip(old[1:], new[1:], strict=True)
            for change in breaking_changes(*pair, path)
        ]
    return [] if old == new else [f"{path} changed type"]


def test_stored_type_changes_have_migrations():
    snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    current_files = json.loads(
        json.dumps({name: type_schema(hint) for name, hint in STORED_TYPES.items()})
    )
    current = {"version": len(migrations.MIGRATIONS), "files": current_files}
    changes = [
        change
        for name, old_schema in snapshot["files"].items()
        for change in breaking_changes(old_schema, current_files.get(name), name)
    ]

    assert not changes or current["version"] > snapshot["version"], (
        f"{changes}: append a migration to golem/migrations.py that converts old state, or an "
        "empty one if old state still fits the new types."
    )
    if os.environ.get("UPDATE_STATE_SCHEMA"):
        SNAPSHOT_PATH.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        return
    assert current == snapshot, (
        f"stored types changed: run `{UPDATE_COMMAND}` and commit tests/state_schema.json"
    )
