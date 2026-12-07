from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from golem import ledger

# Never edit, remove or reorder a migration; append a new one. Its index is the state version it
# upgrades from, and state that already ran it never sees an edit.
MIGRATIONS: list[Callable[[ledger.StateFiles], None]] = []
