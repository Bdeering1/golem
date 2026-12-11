import os
import select
from contextlib import ExitStack, closing, contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path


def watch_writes(changes: select.kqueue, descriptor: int) -> None:
    write_event = select.kevent(
        descriptor,
        filter=select.KQ_FILTER_VNODE,
        flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
        fflags=select.KQ_NOTE_WRITE,
    )
    changes.control([write_event], 0)


def watch_once_readable(changes: select.kqueue, descriptor: int) -> None:
    readable_event = select.kevent(
        descriptor,
        filter=select.KQ_FILTER_READ,
        flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
    )
    changes.control([readable_event], 0)


@contextmanager
def directory_changes(*directories: Path) -> Generator[select.kqueue]:
    # A directory reports a write when an entry in it is added, removed or renamed, which
    # includes golem replacing a file by renaming a temporary file over it.
    with ExitStack() as stack:
        changes = stack.enter_context(closing(select.kqueue()))
        for directory in directories:
            descriptor = os.open(directory, os.O_RDONLY)
            stack.callback(os.close, descriptor)
            watch_writes(changes, descriptor)
        yield changes


def wait_for_change(changes: select.kqueue, timeout_seconds: float | None = None) -> None:
    changes.control(None, 1, timeout_seconds)
