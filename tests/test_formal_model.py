import ast
import hashlib
from pathlib import Path

PACKAGE_ROOT = Path(__file__).parent.parent / "golem"
COVERED_FUNCTION_HASHES = {
    "backends/t3.py": {
        "has_active_run": "db07386424908184",
        "has_unfinished_subagent_work": "41f87c8b607baf7e",
        "is_awaiting_restart_continuation": "a74d357dd5b69f7b",
        "wait_for_quiet_thread": "b31dafd93d4592a0",
    },
    "t3_code.py": {
        "is_cancelled_before_start": "572fdbdb82d66528",
        "is_thread_settleable": "5055c970cf2b583e",
        "latest_run": "3bd5f869a0593b4e",
        "latest_run_not_cancelled_before_start": "ce3bd8e547372d5f",
        "settle_idle_thread": "fdcdbde3de0a73c3",
    },
}


def function_hashes(relative_path: str, names: set[str]) -> dict[str, str]:
    source = (PACKAGE_ROOT / relative_path).read_text(encoding="utf-8")
    return {
        node.name: hashlib.sha256(ast.unparse(node).encode()).hexdigest()[:16]
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef) and node.name in names
    }


def test_formal_model_matches_code():
    hashes = {
        relative_path: function_hashes(relative_path, set(expected))
        for relative_path, expected in COVERED_FUNCTION_HASHES.items()
    }

    assert hashes == COVERED_FUNCTION_HASHES, (
        "code covered by formal/T3ThreadWait.tla changed: follow "
        ".claude/skills/verify-t3-thread-wait/SKILL.md, then update COVERED_FUNCTION_HASHES"
    )
