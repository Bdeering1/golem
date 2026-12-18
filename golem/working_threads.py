from typing import TYPE_CHECKING

from golem import ledger

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path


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
    result = ledger.recent_measurement(working_threads_path(), now)
    thread_ids_by_task_id = (
        None if result is None else ledger.json_object(result.get("working_threads"))
    )
    return set() if thread_ids_by_task_id is None else set(thread_ids_by_task_id)
