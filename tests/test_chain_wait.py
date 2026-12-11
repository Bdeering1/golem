import pytest

from golem import chain_wait, cli, ledger
from golem.backends import t3
from tests import support

BRANCH = "feature"
PULL_REQUEST_URL = "https://github.com/owner/repository/pull/1"
REPOSITORY_BRANCHES = [{"repository": "owner/repository", "branch": BRANCH}]


def chain(parent_status, child_status, child_fields=None, **parent_fields: object):
    return {
        support.PARENT_ID: support.task_record(
            parent_status, task_id=support.PARENT_ID, label=support.LABEL, **parent_fields
        ),
        support.CHILD_ID: support.task_record(
            child_status, task_id=support.CHILD_ID, after=support.PARENT_ID, **(child_fields or {})
        ),
    }


@pytest.fixture
def sleeps(monkeypatch, ledger_path):
    sleep_count = 0

    def finish_chain(_seconds) -> None:
        nonlocal sleep_count
        sleep_count += 1
        support.write_tasks(ledger_path, chain(ledger.STATUS_FINISHED, ledger.STATUS_FINISHED))

    monkeypatch.setattr(chain_wait.time, "sleep", finish_chain)
    return lambda: sleep_count


@pytest.mark.parametrize(
    ("tasks", "exit_code", "reasons"),
    [
        pytest.param(
            chain(ledger.STATUS_FINISHED, ledger.STATUS_FINISHED), 0, ["", ""], id="finished"
        ),
        pytest.param(
            chain(ledger.STATUS_FAILED, ledger.STATUS_WAITING, result="agent crashed\ntrace"),
            1,
            ["agent crashed", ""],
            id="failed-parent-strands-child",
        ),
        pytest.param(
            chain(
                ledger.STATUS_BLOCKED,
                ledger.STATUS_WAITING,
                gate_stop_reason=support.GATE_STOP_REASON,
            ),
            1,
            [support.GATE_STOP_REASON, ""],
            id="gate-stopped",
        ),
        pytest.param(
            chain(ledger.STATUS_FINISHED, ledger.STATUS_CANCELLED), 1, ["", ""], id="cancelled"
        ),
        pytest.param(
            chain(
                ledger.STATUS_FINISHED,
                ledger.STATUS_BLOCKED,
                {"backend": ledger.BACKEND_T3, "gate_stop_reason": t3.WAITING_FOR_ANSWER_REASON},
            ),
            1,
            ["", t3.WAITING_FOR_ANSWER_REASON],
            id="t3-waiting-for-answer",
        ),
    ],
)
def test_wait_returns_once_chain_has_ended(ledger_path, capsys, sleeps, tasks, exit_code, reasons):
    support.write_tasks(ledger_path, tasks)

    assert cli.main(["wait", support.CHILD_ID]) == exit_code

    assert sleeps() == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[0] for line in lines] == [support.PARENT_ID, support.CHILD_ID]
    assert [" ".join(line.split(maxsplit=3)[3:]) for line in lines] == reasons


@pytest.mark.parametrize(
    "tasks",
    [
        pytest.param(chain(ledger.STATUS_SCHEDULED, ledger.STATUS_WAITING), id="not-started"),
        pytest.param(
            chain(ledger.STATUS_SCHEDULED, ledger.STATUS_WAITING, usage_limit_resume_count=1),
            id="usage-limit-pause",
        ),
        pytest.param(
            chain(
                ledger.STATUS_SCHEDULED,
                ledger.STATUS_WAITING,
                resource_hold=ledger.RESOURCE_HOLD_MEMORY,
            ),
            id="resource-hold",
        ),
        pytest.param(chain(ledger.STATUS_FINISHED, ledger.STATUS_RUNNING), id="running"),
        pytest.param(
            chain(ledger.STATUS_FINISHED, ledger.STATUS_WAITING, gate="make test"),
            id="gate-running",
        ),
    ],
)
def test_wait_keeps_waiting_while_a_task_will_run(ledger_path, capsys, sleeps, tasks):
    support.write_tasks(ledger_path, tasks)

    assert cli.main(["wait", support.LABEL]) == 0

    assert sleeps() == 1
    assert capsys.readouterr().out.split()[2] == ledger.STATUS_FINISHED


@pytest.mark.parametrize(
    ("is_gh_available", "printed_state"),
    [
        pytest.param(True, ledger.PULL_REQUEST_STATE_MERGED, id="looked-up"),
        pytest.param(False, ledger.PULL_REQUEST_STATE_OPEN, id="failed-lookup-uses-stored"),
    ],
)
def test_wait_prints_current_state_of_chain_pull_requests(
    ledger_path, capsys, write_pull_requests, monkeypatch, is_gh_available, printed_state
):
    if not is_gh_available:
        monkeypatch.setenv("PATH", "/nonexistent")
    stored = [{"url": PULL_REQUEST_URL, "state": ledger.PULL_REQUEST_STATE_OPEN}]
    support.write_tasks(
        ledger_path,
        chain(
            ledger.STATUS_FINISHED,
            ledger.STATUS_FINISHED,
            repository_branches=REPOSITORY_BRANCHES,
            pull_requests=stored,
        ),
    )
    write_pull_requests(BRANCH, [{"url": PULL_REQUEST_URL, "state": "MERGED"}])

    assert cli.main(["wait", support.PARENT_ID]) == 0

    assert capsys.readouterr().out.splitlines()[-1].split() == [
        PULL_REQUEST_URL,
        printed_state,
    ]
