"""Frog account transfer — move one member's whole frog progress to another.

The command edge (``/frog transfer``) is presentation; this service owns
the atomic ledger moves: every frog stack (species × state, plus Frog
Remains), the lifetime capture counter, and the capture log rows. Item ids
come from ``FrogItems`` (the immutable oracle), so this lives beside the
item definitions rather than in ``db.py`` — importing items from the db
layer would close the ``items -> thaw -> db`` cycle.

Depends on: ``core.inventory``, ``.db``, ``.items``.
"""

from __future__ import annotations

from dataclasses import dataclass

from core import inventory
from core.db import Database
from core.models import FrogItemKey, FrogState

from . import db as frog_db
from .items import FrogItems


@dataclass(slots=True)
class FrogTransfer:
    """What one whole-account frog move did (the command's report input)."""

    species: list[tuple[FrogItemKey, FrogState, int]]
    remains: int
    captures: int
    log_rows: int


async def transfer_account(
    db: Database, src_uid: int, dst_uid: int
) -> FrogTransfer:
    """Move a member's whole frog account onto another member.

    Frog stacks merge into the destination's matching species/state, Frog
    Remains moves too (it belongs to the frog economy, though it is not a
    frog), the lifetime capture totals sum, and every ``member_frog_log``
    row is re-attributed with its original timestamp — so the collection
    book and the seasonal ladder follow the transfer. The whole move is
    one transaction (``db.transaction``).
    """
    if src_uid == dst_uid:
        raise ValueError(
            "Cannot transfer a member's frogs onto themselves"
        )

    async with db.transaction():
        stacks = await frog_db.inventory_rows(db, src_uid)
        remains_id = FrogItems.REMAINS.value.item_id
        remains = await inventory.get(db, src_uid, remains_id)
        await inventory.move_member(db, src_uid, dst_uid, prefix="frog:")
        if remains > 0:
            await inventory.modify(db, dst_uid, remains_id, remains)
            await inventory.modify(db, src_uid, remains_id, -remains)
        captures = await frog_db.capture_count(db, src_uid)
        await frog_db.merge_capture(db, src_uid, dst_uid)
        log_rows = await frog_db.move_capture_log(db, src_uid, dst_uid)

    return FrogTransfer(
        species=stacks,
        remains=remains,
        captures=captures,
        log_rows=log_rows,
    )
