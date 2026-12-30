import ast
import graphlib
import re
from pathlib import Path

import pytest

from golem import cli

PACKAGE_ROOT = Path(__file__).parent.parent / "golem"
ALIAS_MODULE_PATH = PACKAGE_ROOT.parent / "app" / "src" / "alias.rs"
CAST_COUNTS = {
    "golem.accounts": 4,
    "golem.backends.claude": 10,
    "golem.backends.claude_hooks": 8,
    "golem.backends.codex": 20,
    "golem.backends.t3": 12,
    "golem.cli": 4,
    "golem.clients.codex_app": 1,
    "golem.delete": 2,
    "golem.ledger": 6,
    "golem.t3_code": 22,
    "golem.task_ids": 1,
    "golem.task_setup": 2,
    "golem.usage_windows": 5,
    "golem.worktrees.branch_pull_requests": 2,
    "golem.worktrees.task_directories": 2,
    "golem.worktrees.worktree_cleanup": 5,
}


def module_name(path: Path) -> str:
    return ".".join(path.relative_to(PACKAGE_ROOT.parent).with_suffix("").parts)


def is_type_checking_block(node: ast.AST) -> bool:
    return isinstance(node, ast.If) and ast.unparse(node.test).endswith("TYPE_CHECKING")


def runtime_imports(tree: ast.AST) -> list[ast.Import | ast.ImportFrom]:
    found: list[ast.Import | ast.ImportFrom] = []
    pending = [tree]
    while pending:
        node = pending.pop()
        if is_type_checking_block(node):
            continue
        if isinstance(node, ast.Import | ast.ImportFrom):
            found.append(node)
        pending.extend(ast.iter_child_nodes(node))
    return found


def imported_modules(node: ast.Import | ast.ImportFrom, modules: set[str]) -> set[str]:
    if isinstance(node, ast.Import):
        return {alias.name for alias in node.names} & modules
    base = node.module or ""
    submodules = {f"{base}.{alias.name}" for alias in node.names} & modules
    return submodules or ({base} & modules)


def import_graph() -> dict[str, set[str]]:
    paths = {module_name(path): path for path in PACKAGE_ROOT.rglob("*.py")}
    modules = set(paths)
    return {
        name: set().union(
            *(
                imported_modules(node, modules)
                for node in runtime_imports(ast.parse(path.read_text(encoding="utf-8")))
            )
        )
        for name, path in paths.items()
    }


def test_golem_modules_have_no_import_cycle():
    try:
        graphlib.TopologicalSorter(import_graph()).prepare()
    except graphlib.CycleError as error:
        cycle = " -> ".join(reversed(error.args[1]))
        pytest.fail(
            f"import cycle {cycle}: move the shared logic into the module the other already "
            "imports (ledger for task-record predicates, chains for chain predicates)"
        )


def test_backends_do_not_import_clients():
    violations = [
        f"{name} imports {imported}"
        for name, imports in import_graph().items()
        if name.startswith("golem.backends")
        for imported in imports
        if imported.startswith("golem.clients")
    ]

    assert not violations, f"{violations}: backends must not depend on pickup clients"


def cast_count(path: Path) -> int:
    return sum(
        isinstance(node, ast.Call) and ast.unparse(node.func) in {"cast", "typing.cast"}
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
    )


def test_cast_count_only_falls():
    counts = {
        module_name(path): count
        for path in PACKAGE_ROOT.rglob("*.py")
        if (count := cast_count(path))
    }
    risen = [name for name, count in counts.items() if count > CAST_COUNTS.get(name, 0)]

    assert not risen, (
        f"{risen} added cast() calls. cast() hides the shape of external JSON, which let T3 and "
        "Claude response changes break runs. Read JSON through ledger.parse_json and "
        "ledger.json_object, then check each field with isinstance instead of raising CAST_COUNTS."
    )
    assert counts == CAST_COUNTS, "cast() calls were removed: lower CAST_COUNTS to match"


def app_constant_names(constant_name: str) -> set[str]:
    source = ALIAS_MODULE_PATH.read_text(encoding="utf-8").replace("RUN_COMMAND,", '"run",')
    constant = re.search(rf"const {constant_name}: .*? = \[(.*?)\];", source, re.DOTALL)
    assert constant is not None
    return set(re.findall(r'"(.*?)"', constant[1]))


def test_app_knows_the_commands_and_options_aliases_can_use():
    _, commands = cli.build_parser()
    public_commands = {name for name in commands if not name.startswith("_")}
    value_options = {
        option
        for action in commands["run"]._actions
        if action.nargs is None
        for option in action.option_strings
    }

    assert app_constant_names("BUILT_IN_COMMANDS") == public_commands
    assert app_constant_names("VALUE_OPTIONS") == value_options
