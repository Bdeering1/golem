import json

import pytest

from golem import ledger, migrations
from tests import support

GATE_REASON = "tests failed"


def rename_gate_reason(state_files: ledger.StateFiles) -> None:
    for value in state_files["tasks.json"].values():
        if (task := ledger.json_object(value)) and "gate_reason" in task:
            task["gate_stop_reason"] = task.pop("gate_reason")


def test_locked_ledger_applies_only_pending_migrations(monkeypatch, ledger_path):
    support.write_task(ledger_path, ledger.STATUS_BLOCKED, gate_reason=GATE_REASON)
    ledger.save_json(ledger.state_version_path(), 1)
    monkeypatch.setattr(
        migrations,
        "MIGRATIONS",
        [lambda _: pytest.fail("reran an applied migration"), rename_gate_reason],
    )

    with ledger.locked_tasks() as tasks:
        task = tasks[support.TASK_ID]

    assert task.get("gate_stop_reason") == GATE_REASON
    assert "gate_reason" not in support.read_task(ledger_path)
    backup_path = ledger_path.parent / "backup-v1" / ledger_path.name
    assert json.loads(backup_path.read_text(encoding="utf-8"))[support.TASK_ID]["gate_reason"]
    assert ledger.pending_migrations() == []


def test_state_newer_than_golem_is_refused(ledger_path):
    support.write_task(ledger_path, ledger.STATUS_BLOCKED)
    ledger.save_json(ledger.state_version_path(), len(migrations.MIGRATIONS) + 1)

    with pytest.raises(SystemExit):
        ledger.load_tasks()
