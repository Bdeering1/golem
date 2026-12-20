import ast
import hashlib
from pathlib import Path

PACKAGE_ROOT = Path(__file__).parent.parent / "golem"
COVERED_DEFINITION_HASHES = {
    "backends/t3.py": {
        "has_active_run": "db07386424908184",
        "has_unfinished_subagent_work": "41f87c8b607baf7e",
        "is_awaiting_restart_continuation": "a74d357dd5b69f7b",
        "is_continuation_start_retried": "4070ac7fc2f583f7",
        "latest_run_outcome": "712abeaacb3d9938",
        "run_items": "9cad0d9985f9166c",
        "TERMINAL_ITEM_STATUSES": "0d01aebdff2a738f",
        "TERMINAL_RUN_STATUSES": "b7239c9d4f80c702",
        "wait_for_quiet_thread": "b31dafd93d4592a0",
    },
    "t3_code.py": {
        "CANCELLED_RUN_STATUS": "2f09640b573200da",
        "is_cancelled_before_start": "572fdbdb82d66528",
        "is_thread_settleable": "5055c970cf2b583e",
        "latest_run": "3bd5f869a0593b4e",
        "latest_run_not_cancelled_before_start": "ce3bd8e547372d5f",
        "settle_idle_thread": "fdcdbde3de0a73c3",
    },
}


def definition_name(node: ast.stmt) -> str | None:
    if isinstance(node, ast.FunctionDef):
        return node.name
    if isinstance(node, ast.Assign) and isinstance(target := node.targets[0], ast.Name):
        return target.id
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    return None


def definition_hashes(relative_path: str, names: set[str]) -> dict[str, str]:
    source = (PACKAGE_ROOT / relative_path).read_text(encoding="utf-8")
    return {
        name: hashlib.sha256(ast.unparse(node).encode()).hexdigest()[:16]
        for node in ast.parse(source).body
        if (name := definition_name(node)) is not None and name in names
    }


def test_formal_model_matches_code():
    hashes = {
        relative_path: definition_hashes(relative_path, set(expected))
        for relative_path, expected in COVERED_DEFINITION_HASHES.items()
    }

    assert hashes == COVERED_DEFINITION_HASHES, (
        "code covered by formal/T3ThreadWait.tla changed: follow "
        ".claude/skills/verify-t3-thread-wait/SKILL.md, then update COVERED_DEFINITION_HASHES"
    )
