from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from golem import ledger

if TYPE_CHECKING:
    from pathlib import Path

MAX_RESULT_AGE = timedelta(seconds=90)


def working_threads_path() -> Path:
    return ledger.state_directory() / "measurements" / "working_threads.json"


def save_working_threads(thread_ids_by_task_id: dict[str, str], measured_at: datetime) -> None:
    path = working_threads_path()
    if not thread_ids_by_task_id:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(exist_ok=True)
    ledger.save_json(
        path, {"working_threads": thread_ids_by_task_id, "measured_at": measured_at.isoformat()}
    )


def recent_working_task_ids(now: datetime) -> set[str]:
    try:
        result = ledger.json_object(
            ledger.parse_json(working_threads_path().read_text(encoding="utf-8"))
        )
    except FileNotFoundError, ValueError:
        return set()
    if result is None:
        return set()
    thread_ids_by_task_id = ledger.json_object(result.get("working_threads"))
    measured_at = result.get("measured_at")
    if thread_ids_by_task_id is None or not isinstance(measured_at, str):
        return set()
    try:
        is_stale = abs(now - datetime.fromisoformat(measured_at)) > MAX_RESULT_AGE
    except ValueError:
        return set()
    return set() if is_stale else set(thread_ids_by_task_id)
