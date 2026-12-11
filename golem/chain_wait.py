import os
import select
from contextlib import closing

from golem import board, chains, display, ledger
from golem.worktrees import branch_pull_requests

REASON_STATUSES = {ledger.STATUS_FAILED, ledger.STATUS_BLOCKED}


def ended_chain_tasks(task_id: str) -> ledger.Tasks:
    # golem replaces the ledger by renaming a temporary file over it, so watch its directory.
    state_directory_descriptor = os.open(ledger.state_directory(), os.O_RDONLY)
    try:
        with closing(select.kqueue()) as state_changes:
            directory_write = select.kevent(
                state_directory_descriptor,
                filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                fflags=select.KQ_NOTE_WRITE,
            )
            state_changes.control([directory_write], 0)
            while True:
                tasks = ledger.load_tasks()
                ledger.existing_task(tasks, task_id)
                chain_ids = chains.chain_task_ids(tasks, task_id)
                if chains.has_chain_ended(tasks, chain_ids):
                    return {
                        chain_id: task for chain_id, task in tasks.items() if chain_id in chain_ids
                    }
                state_changes.control(None, 1)
    finally:
        os.close(state_directory_descriptor)


def task_reason(task: ledger.Task) -> str:
    if task["status"] not in REASON_STATUSES:
        return ""
    reason = task.get("gate_stop_reason") or task.get("setup_failure_reason") or task.get("result")
    return display.first_line(reason or "")


def current_pull_requests(chain_tasks: ledger.Tasks) -> list[ledger.PullRequest]:
    found_by_branches: dict[str, list[ledger.PullRequest] | None] = {}
    pull_requests_by_url: dict[str, ledger.PullRequest] = {}
    for task in chain_tasks.values():
        task_branches_key = branch_pull_requests.branches_key(task)
        if task_branches_key not in found_by_branches:
            found_by_branches[task_branches_key] = branch_pull_requests.task_pull_requests(task)
        found_pull_requests = found_by_branches[task_branches_key]
        if found_pull_requests is None:
            found_pull_requests = task.get("pull_requests", [])
        for pull_request in found_pull_requests:
            pull_requests_by_url[pull_request["url"]] = pull_request
    return list(pull_requests_by_url.values())


def print_ended_chain(task_id: str) -> int:
    chain_tasks = ended_chain_tasks(task_id)
    task_rows = [
        (chain_id, task.get("label") or "-", task["status"], task_reason(task))
        for chain_id, task in chain_tasks.items()
    ]
    pull_request_rows = [
        (pull_request["url"], pull_request["state"])
        for pull_request in current_pull_requests(chain_tasks)
    ]
    for line in display.aligned_lines(task_rows):
        print(line)
    if pull_request_rows:
        for line in display.aligned_lines(pull_request_rows):
            print(line)
    is_finished = all(task["status"] == ledger.STATUS_FINISHED for task in chain_tasks.values())
    return 0 if is_finished else 1


def wait_for_chain(task_id: str) -> int:
    try:
        return print_ended_chain(task_id)
    except KeyboardInterrupt:
        return board.INTERRUPTED_EXIT_STATUS
