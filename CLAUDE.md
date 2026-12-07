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
| Don't add `cast()` calls. Read external JSON through `ledger.parse_json` and `ledger.json_object`, then check each field with `isinstance`. | `test_cast_count_only_falls` in `tests/test_architecture.py` |
| Change the format of a file read through `ledger.load_state_file`, including values such as statuses, only by appending a migration to `golem/migrations.py`. New optional fields need no migration. | `tests/test_state_schema.py`, except value changes (judgment) |
| Start task executors only through `spawn.start_task_executor`, which sends their output to the agent log, so a caller can capture golem's output with pipes. | `test_starting_an_executor_does_not_hold_the_callers_output` in `tests/test_spawn.py` |
