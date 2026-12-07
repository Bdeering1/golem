from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from golem import ledger

# Append only: a migration's index is the state version it upgrades from. Removing or reordering one
# shifts every later version, and an edit never reaches state that already ran it.
MIGRATIONS: list[Callable[[ledger.StateFiles], None]] = []
