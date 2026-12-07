from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from golem import ledger

# Append only: a migration's index is the state version it upgrades from, so editing, removing or
# reordering one breaks state that has already run it.
MIGRATIONS: list[Callable[[ledger.StateFiles], None]] = []
