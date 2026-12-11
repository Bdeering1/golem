import json
import time

from golem import chains, display, ledger
from golem.worktrees import branch_pull_requests

WAIT_POLL_SECONDS = 5
REASON_STATUSES = {ledger.STATUS_FAILED, ledger.STATUS_BLOCKED}


def ended_chain_tasks(task_id: str) -> ledger.Tasks:
    while True:
        tasks = ledger.load_tasks()
        ledger.existing_task(tasks, task_id)
        chain_ids = chains.chain_task_ids(tasks, task_id)
        if chains.has_chain_ended(tasks, chain_ids):
            return {chain_id: task for chain_id, task in tasks.items() if chain_id in chain_ids}
        time.sleep(WAIT_POLL_SECONDS)


def task_reason(task: ledger.Task) -> str:
    if task["status"] not in REASON_STATUSES:
        return ""
    reason = task.get("gate_stop_reason") or task.get("setup_failure_reason") or task.get("result")
    return display.first_line(reason or "")


def current_pull_requests(chain_tasks: ledger.Tasks) -> list[ledger.PullRequest]:
    pull_requests_by_url: dict[str, ledger.PullRequest] = {}
    looked_up_branches: set[str] = set()
    for task in chain_tasks.values():
        branches_key = json.dumps(task.get("repository_branches", []), sort_keys=True)
        if branches_key in looked_up_branches:
            continue
        looked_up_branches.add(branches_key)
        found_pull_requests = branch_pull_requests.task_pull_requests(task)
        if found_pull_requests is None:
            found_pull_requests = task.get("pull_requests", [])
        for pull_request in found_pull_requests:
            pull_requests_by_url[pull_request["url"]] = pull_request
    return list(pull_requests_by_url.values())


def wait_for_chain(task_id: str) -> int:
    try:
        chain_tasks = ended_chain_tasks(task_id)
    except KeyboardInterrupt:
        return 130
    task_rows = [
        (chain_id, task.get("label", ""), task["status"], task_reason(task))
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
