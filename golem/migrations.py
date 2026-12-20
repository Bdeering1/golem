from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from golem import ledger


def allow_slot_resource_hold(_: ledger.StateFiles) -> None:
    pass


# Append only; never edit, remove or reorder an existing migration.
MIGRATIONS: list[Callable[[ledger.StateFiles], None]] = [allow_slot_resource_hold]
