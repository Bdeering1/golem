from golem import ledger


def can_start_dependents(task: ledger.Task) -> bool:
    return task.get("status") == ledger.STATUS_FINISHED and "gate_stop_reason" not in task


def waiting_dependent_ids(tasks: ledger.Tasks, parent_id: str) -> list[str]:
    return [
        dependent_id
        for dependent_id, dependent in tasks.items()
        if dependent["status"] == ledger.STATUS_WAITING and dependent.get("after") == parent_id
    ]


def dependent_task_ids(tasks: ledger.Tasks, parent_id: str) -> list[str]:
    return sorted(
        dependent_id
        for dependent_id, dependent in tasks.items()
        if dependent.get("after") == parent_id
    )


def descendant_ids_with_status(tasks: ledger.Tasks, task_id: str, statuses: set[str]) -> list[str]:
    matching_ids: list[str] = []
    pending_ids = [task_id]
    while pending_ids:
        for dependent_id in dependent_task_ids(tasks, pending_ids.pop()):
            pending_ids.append(dependent_id)
            if tasks[dependent_id]["status"] in statuses:
                matching_ids.append(dependent_id)
    return matching_ids


def has_running_dependent(tasks: ledger.Tasks, parent_id: str) -> bool:
    return any(
        dependent["status"] == ledger.STATUS_RUNNING and dependent.get("after") == parent_id
        for dependent in tasks.values()
    )


def is_ready_to_open(tasks: ledger.Tasks, task_id: str) -> bool:
    task = tasks[task_id]
    if ledger.is_counted_opened(tasks, task_id):
        return False
    if task.get("status") == ledger.STATUS_BLOCKED:
        return True
    return task.get("status") == ledger.STATUS_FINISHED and all(
        tasks[dependent_id]["status"] in {ledger.STATUS_FAILED, ledger.STATUS_CANCELLED}
        for dependent_id in dependent_task_ids(tasks, task_id)
    )


def is_chain_finished(tasks: ledger.Tasks, chain_ids: set[str]) -> bool:
    statuses = {tasks[chain_id]["status"] for chain_id in chain_ids} - {ledger.STATUS_CANCELLED}
    return statuses == {ledger.STATUS_FINISHED}


def is_startable_dependent(tasks: ledger.Tasks, task: ledger.Task) -> bool:
    parent = tasks.get(task.get("after", ""))
    return (
        task["status"] == ledger.STATUS_WAITING
        and parent is not None
        and can_start_dependents(parent)
    )


def has_chain_ended(tasks: ledger.Tasks, chain_ids: set[str]) -> bool:
    return not any(
        tasks[chain_id]["status"] in {ledger.STATUS_RUNNING, ledger.STATUS_SCHEDULED}
        or is_startable_dependent(tasks, tasks[chain_id])
        for chain_id in chain_ids
    )


def is_dependent_reservable(tasks: ledger.Tasks, parent_id: str) -> bool:
    if parent_id not in tasks:
        raise SystemExit(f"golem: task not found: {parent_id}")
    parent_status = tasks[parent_id]["status"]
    if parent_status == ledger.STATUS_CANCELLED:
        raise SystemExit(f"golem: parent task is cancelled: {parent_id}")
    if ledger.has_closed_chain(tasks, parent_id):
        raise SystemExit(f"golem: parent chain is closed: {parent_id}")
    return not can_start_dependents(tasks[parent_id]) or is_gate_pending(tasks, parent_id)


def add_parent_auto_pickup(
    tasks: ledger.Tasks, records: list[ledger.Task], parent_id: str, default_clients: dict[str, str]
) -> None:
    if "auto_pickup_client" not in tasks[parent_id]:
        return
    for record in records:
        record["auto_pickup_client"] = default_clients[record["backend"]]


def is_gate_pending(tasks: ledger.Tasks, task_id: str) -> bool:
    task = tasks.get(task_id)
    if task is None:
        return False
    return (
        task.get("status") == ledger.STATUS_FINISHED
        and "gate" in task
        and "gate_stop_reason" not in task
        and not task.get("gate_released")
        and bool(waiting_dependent_ids(tasks, task_id))
    )


def chain_task_ids(tasks: ledger.Tasks, task_id: str) -> set[str]:
    chain_ids = {task_id}
    pending_ids = [task_id]
    while pending_ids:
        current_id = pending_ids.pop()
        current_task = tasks[current_id]
        adjacent_ids = dependent_task_ids(tasks, current_id)
        parent_id = current_task.get("after")
        if parent_id is not None and parent_id in tasks:
            adjacent_ids.append(parent_id)
        for adjacent_id in adjacent_ids:
            if adjacent_id not in chain_ids:
                chain_ids.add(adjacent_id)
                pending_ids.append(adjacent_id)
    return chain_ids


def chain_id_sets(tasks: ledger.Tasks) -> list[set[str]]:
    id_sets: list[set[str]] = []
    listed_ids: set[str] = set()
    for task_id in tasks:
        if task_id in listed_ids:
            continue
        chain_ids = chain_task_ids(tasks, task_id)
        listed_ids |= chain_ids
        id_sets.append(chain_ids)
    return id_sets


def dependents_first_task_ids(tasks: ledger.Tasks, task_ids: list[str]) -> list[str]:
    ordered_task_ids: list[str] = []
    for task_id in task_ids:
        ordered_task_ids += dependents_first_task_ids(tasks, dependent_task_ids(tasks, task_id))
        ordered_task_ids.append(task_id)
    return ordered_task_ids


def task_depth(tasks: ledger.Tasks, task_id: str) -> int:
    depth = 1
    parent_id = tasks[task_id].get("after")
    while parent_id is not None and parent_id in tasks:
        depth += 1
        parent_id = tasks[parent_id].get("after")
    return depth
