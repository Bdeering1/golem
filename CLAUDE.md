## Tooling

- Run every command through `uv run`.
- Verify changes with: `pytest`, `ruff check .`, `ruff format --check .`, `basedpyright`.
- Enable the pre-commit hook once per clone: `git config core.hooksPath .githooks`. It runs ruff
  check, ruff format --check and basedpyright on the working-tree copies of staged Python files;
  CI runs every check on each pull request.
- Never merge a PR with failing checks. GitHub Free cannot enforce required checks, so this rule is
  the gate.

## Issue tracker

Issues live in GitHub Issues (Bdeering1/golem).

## Rules

| Rule | Enforced by |
| --- | --- |
| No import cycles, and `golem.backends` never imports `golem.clients`. Put logic that two modules share in the one the other already imports (`ledger` for task-record predicates, `chains` for chain predicates). | `tests/test_architecture.py` |
| Don't `cast()` external JSON (T3 Code, Codex and Claude output) to the shape you expect; check its fields with `isinstance` where it enters golem. | `test_cast_count_only_falls` in `tests/test_architecture.py` |
| Don't add backward compatibility for old ledger or config records. | Judgment |
