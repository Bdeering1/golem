from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from golem import ledger

# Append only; never edit, remove or reorder an existing migration.
MIGRATIONS: list[Callable[[ledger.StateFiles], None]] = []
