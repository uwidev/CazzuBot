"""Board plugin package — weekly image scrape → numbered grid.

Core flow: ``/board scrape`` collects a week's image attachments (hash
dedup), ``/board post`` stitches them into a numbered grid and posts it in
the invoking channel. The weekly automation (scheduler tag
``board_weekly``, Sunday 00:00 UTC) scrapes the source channel, registers
+ opens a vote poll for the grid, and posts poll + grid + ``MESSAGE_OPEN``
(see ``plugins/board/weekly.py``); ``/board weekly`` runs the same flow
manually for testing.
"""

import logging

from core import Plugin
from core.bot import CazzuBot
from typing_extensions import override

from . import db
from .weekly import (
    CADENCE,
    is_weekly_enabled,
    once_weekly_lookback_weeks,
    on_board_weekly_close,
    run_weekly,
    set_once_weekly_lookback_weeks,
)

_log = logging.getLogger(__name__)


async def on_board_weekly_due(
    bot: CazzuBot, _payload: dict[str, object]
) -> None:
    """Scheduler handler for tag ``board_weekly`` — run, then re-arm.

    Every fire is a legitimate run: on-schedule, late (bot was down over
    Sunday), or a retry of a failed attempt. Re-arming last keeps the
    fired row live while the flow runs, so the scheduler's retry policy
    can bump it if the run raises.
    An armed one-shot lookback applies to this fire only and is cleared
    once the run returns; a raised run retries with it still armed.
    """
    if not await is_weekly_enabled(bot):
        _log.info("board_weekly fire skipped: automatic flow is disabled")
        return
    once_weeks = await once_weekly_lookback_weeks(bot)
    result = await run_weekly(bot, weeks=once_weeks)
    if once_weeks is not None:
        # consumed by this fire; a raised run retries before reaching here
        await set_once_weekly_lookback_weeks(bot, None)
    _log.info(
        "board_weekly fire: week=%s weeks=%s aborted=%s scraped=%d poll=%s",
        result.week_label,
        once_weeks,
        result.aborted,
        result.scraped,
        result.poll_id,
    )
    if await is_weekly_enabled(bot):
        await bot.scheduler.arm("board_weekly", CADENCE)


class BoardPlugin(Plugin):
    """Board plugin — weekly image scrape → numbered grid."""

    name = "board"
    schema = db.SCHEMA
    extensions = ["plugins.board.extension", "plugins.board.reactions"]
    scheduled = {
        "board_weekly": on_board_weekly_due,
        "board_weekly_close": on_board_weekly_close,
    }
    # the weekly flow registers polls and sends the poll message, and
    # renders the banner via plugins.misc.logic — both must be loaded
    depends_on = ("poll", "misc")

    @override
    async def on_load(self, bot: CazzuBot) -> None:
        """Arm the Sunday cadence unless the flow is disabled.

        An enabled flow never clobbers an existing row (a stale future or
        overdue row is the catch-up path); a disabled flow drops any
        leftover row so a later tick cannot run it.
        """
        if await is_weekly_enabled(bot):
            await bot.scheduler.arm_if_rowless("board_weekly", CADENCE)
        else:
            await bot.scheduler.drop_tag("board_weekly")


plugin = BoardPlugin()
