"""Board plugin extension — scrape images, post a numbered grid.

Core board flow (v1's ``board scrape`` plus the stitching half that was
TODO in v1): ``/board scrape`` walks a week's message history and records
each valid (static, within-week-unique) image as a ``board`` row —
timestamp, CDN attachment url, message link, content hash. ``/board post``
downloads the most recent week's rows fresh (rows whose image no longer
downloads are pruned — the message was deleted), stitches them into a
numbered grid, and posts the grid with per-image message links in the
message content (text renders above the attachment). The weekly
automation (``board_weekly`` scheduler tag, see ``weekly.py``) runs the
scrape → poll → grid flow every Sunday 00:00 UTC; ``/board weekly``
triggers it manually for testing. Both accept a strict ``start``/``end``
date range (inclusive UTC days) instead of a named week, and
``/board auto`` shows or changes whether the automatic run is active and
how many whole weeks it gathers. A winner banner (voted best image) is
announced by the weekly flow when the poll closes.
"""

import logging

import hikari
import lightbulb
import pendulum

from core import utils
from core.errors import UserInputError
from core.window import command_window, window_error, window_success

from . import db
from .logic import (
    MAX_IMAGES,
    build_grid,
    parse_date_range,
    period_label,
    period_phrase,
    scrape_week,
)
from .weekly import (
    CLOSE_TAG,
    MAX_LOOKBACK_WEEKS,
    is_weekly_enabled,
    once_weekly_lookback_weeks,
    run_weekly,
    set_once_weekly_lookback_weeks,
    set_weekly_enabled,
    set_weekly_lookback_weeks,
    weekly_lookback_weeks,
)

_log = logging.getLogger(__name__)

loader = lightbulb.Loader()


async def _download_url(url: str) -> bytes:
    """Fetch raw bytes from a URL (module-level for test stubbing)."""
    return await hikari.files.URL(url).read()


board = lightbulb.Group(
    "board",
    "Weekly image board.",
    default_member_permissions=hikari.Permissions.ADMINISTRATOR,
)


@board.register
class Scrape(
    lightbulb.SlashCommand,
    name="scrape",
    description="Scrape image attachments from a channel (week or range).",
    hooks=[utils.OWNER_ONLY],
):
    channel = lightbulb.channel(
        "channel",
        "Channel to scrape (default: this one)",
        default=None,
        channel_types=[hikari.ChannelType.GUILD_TEXT],
    )
    week = lightbulb.integer(
        "week",
        "Week of the year to scrape (default: last week)",
        default=None,
        min_value=1,
        max_value=53,
    )
    start = lightbulb.string(
        "start",
        "First day to gather (YYYY-MM-DD, UTC, inclusive)",
        default=None,
    )
    end = lightbulb.string(
        "end",
        "Last day to gather (YYYY-MM-DD, UTC, inclusive)",
        default=None,
    )

    @lightbulb.invoke
    async def invoke(self, ctx: lightbulb.Context) -> None:
        bot = utils.bot_from(ctx)
        now = pendulum.now("UTC")
        if (self.start is None) != (self.end is None):
            raise UserInputError("start and end must be given together")
        if self.start is not None and self.week is not None:
            raise UserInputError("use either week or start/end, not both")
        if self.start is not None and self.end is not None:
            start, end = parse_date_range(self.start, self.end)
        elif self.week is None:
            start = utils.week_start(now).subtract(days=7)  # last week
            end = start.add(days=7)
        else:
            start = utils.week_start_of(now.year, self.week)
            end = start.add(days=7)
        span = period_phrase(start, end)
        cid = (
            self.channel.id if self.channel is not None else ctx.channel_id
        )
        guild_id = bot.config.guild_id

        async with command_window(ctx) as window:
            window.info(f"Scraping <#{cid}> for {span}...")
            await window.flush()  # ack before the long history walk

            result = await scrape_week(
                bot.rest,
                bot.db,
                guild_id,
                cid,
                start,
                end,
                download=_download_url,
            )
            if result.skipped_animated:
                window.info(
                    f"Skipped {result.skipped_animated} animated image(s) — "
                    "the grid is static-only."
                )
            if result.skipped_duplicates:
                window.info(
                    f"Skipped {result.skipped_duplicates} duplicate "
                    "image(s) — already scraped this week."
                )
            window.success(
                "Scraped "
                f"{result.scraped} new image(s) from <#{cid}> for "
                f"{span}."
            )


@board.register
class Post(
    lightbulb.SlashCommand,
    name="post",
    description="Stitch a scraped week or range into a numbered grid.",
    hooks=[utils.OWNER_ONLY],
):
    columns = lightbulb.integer(
        "columns",
        "Images per row (default 9)",
        default=9,
        min_value=1,
        max_value=20,
    )
    cell_size = lightbulb.integer(
        "cell_size",
        "Square cell size in px (default 768)",
        default=768,
        min_value=64,
        max_value=1024,
    )
    week = lightbulb.integer(
        "week",
        "Week of the year to post (default: most recent scraped)",
        default=None,
        min_value=1,
        max_value=53,
    )
    start = lightbulb.string(
        "start",
        "First day to gather (YYYY-MM-DD, UTC, inclusive)",
        default=None,
    )
    end = lightbulb.string(
        "end",
        "Last day to gather (YYYY-MM-DD, UTC, inclusive)",
        default=None,
    )
    channel = lightbulb.channel(
        "channel",
        "Channel to post (default: newest scraped row's channel)",
        default=None,
        channel_types=[hikari.ChannelType.GUILD_TEXT],
    )

    @lightbulb.invoke
    async def invoke(self, ctx: lightbulb.Context) -> None:
        bot = utils.bot_from(ctx)
        now = pendulum.now("UTC")
        if (self.start is None) != (self.end is None):
            raise UserInputError("start and end must be given together")
        if self.start is not None and self.week is not None:
            raise UserInputError("use either week or start/end, not both")
        # the read scope is a single week × channel — the board never
        # aggregates. Default (the "pointer"): the newest scraped row's
        # week + channel; both are overridable (week/start+end, channel).
        latest = await db.latest_row(bot.db)
        if self.start is not None and self.end is not None:
            start, end = parse_date_range(self.start, self.end)
        else:
            if self.week is None:
                if latest is None:
                    await window_error(
                        ctx,
                        "Nothing scraped yet — run /board scrape first.",
                    )
                    return
                latest_dt = pendulum.parse(latest.ts)
                if not isinstance(latest_dt, pendulum.DateTime):
                    raise UserInputError(
                        "invalid timestamp in board table"
                    )
                week_no, year = utils.week_number(latest_dt)
            else:
                week_no, year = self.week, now.year
            start = utils.week_start_of(year, week_no)
            end = start.add(days=7)
        span = period_phrase(start, end)
        window_label = period_label(start, end)
        day = start.format("YYYY-MM-DD")
        channel_id = (
            self.channel.id
            if self.channel is not None
            else (latest.channel_id if latest is not None else 0)
        )

        async with command_window(ctx) as window:
            rows = await db.get_week_images(
                bot.db, start.isoformat(), end.isoformat(), channel_id
            )
            rows = await db.drop_excluded(bot.db, rows)
            window.info(
                f"Stitching {len(rows)} image(s) for {span} of "
                f"<#{channel_id}>..."
            )
            await window.flush()  # ack before downloads + CPU-bound stitch

            selected = rows[:MAX_IMAGES]
            if len(selected) < len(rows):
                window.warn(f"Truncated to the first {MAX_IMAGES} images.")

            try:
                grid = await build_grid(
                    bot.db,
                    selected,
                    download=_download_url,
                    label=window_label,
                    columns=self.columns,
                    cell_size=self.cell_size,
                )
            except UserInputError as err:
                window.error(str(err))
                return
            if grid.pruned:
                window.warn(
                    f"Deleted {grid.pruned} row(s) — image no longer "
                    "downloads (message deleted)."
                )
            if not grid.survivors:
                window.error(
                    "No images left — their messages are gone. "
                    "Re-run /board scrape."
                )
                return

            # the pages already carry their own content + image (the last
            # link page rides the first grid image); send them in order so
            # the attachment always lands on the final message
            for page in grid.pages:
                await ctx.respond(
                    content=page.content,
                    attachment=(
                        hikari.Bytes(page.data, f"board-{day}.webp")
                        if page.data
                        else hikari.UNDEFINED
                    ),
                )


@board.register
class Weekly(
    lightbulb.SlashCommand,
    name="weekly",
    description="Run the weekly board scrape + poll flow now (testing).",
    hooks=[utils.OWNER_ONLY],
):
    start = lightbulb.string(
        "start",
        "First day to gather (YYYY-MM-DD, UTC, inclusive)",
        default=None,
    )
    end = lightbulb.string(
        "end",
        "Last day to gather (YYYY-MM-DD, UTC, inclusive)",
        default=None,
    )
    weeks = lightbulb.integer(
        "weeks",
        "Whole weeks back to gather (default: schedule setting)",
        default=None,
        min_value=1,
        max_value=MAX_LOOKBACK_WEEKS,
    )

    @lightbulb.invoke
    async def invoke(self, ctx: lightbulb.Context) -> None:
        bot = utils.bot_from(ctx)
        if (self.start is None) != (self.end is None):
            raise UserInputError("start and end must be given together")
        if self.start is not None and self.weeks is not None:
            raise UserInputError("use either weeks or start/end, not both")
        window_start: pendulum.DateTime | None = None
        window_end: pendulum.DateTime | None = None
        if self.start is not None and self.end is not None:
            window_start, window_end = parse_date_range(
                self.start, self.end
            )
        async with command_window(ctx) as window:
            window.info("Running weekly board flow...")
            await window.flush()  # ack before the long scrape
            result = await run_weekly(
                bot,
                force=True,
                start=window_start,
                end=window_end,
                weeks=self.weeks,
            )
            if result.aborted:
                window.error(result.reason)
                return
            window.success(
                f"Weekly board done: {result.week_label} · "
                f"{result.scraped} image(s) · poll ID#{result.poll_id}"
            )


@board.register
class Auto(
    lightbulb.SlashCommand,
    name="auto",
    description="Show or change the automatic weekly board schedule.",
    hooks=[utils.OWNER_ONLY],
):
    """Show status or toggle the automatic run and its lookback window."""

    enabled = lightbulb.boolean(
        "enabled",
        "Whether the weekly board runs automatically",
        default=None,
    )
    weeks = lightbulb.integer(
        "weeks",
        "Whole weeks each automatic run gathers (1-52)",
        default=None,
        min_value=1,
        max_value=MAX_LOOKBACK_WEEKS,
    )
    once_weeks = lightbulb.integer(
        "once_weeks",
        "Weeks for one automatic run only, then cleared (1-52)",
        default=None,
        min_value=1,
        max_value=MAX_LOOKBACK_WEEKS,
    )

    @lightbulb.invoke
    async def invoke(self, ctx: lightbulb.Context) -> None:
        """Apply enabled/weeks changes, then report the schedule state."""
        bot = utils.bot_from(ctx)
        if self.enabled is not None:
            await set_weekly_enabled(bot, self.enabled)
        if self.weeks is not None:
            await set_weekly_lookback_weeks(bot, self.weeks)
        if self.once_weeks is not None:
            await set_once_weekly_lookback_weeks(bot, self.once_weeks)
        enabled = await is_weekly_enabled(bot)
        weeks = await weekly_lookback_weeks(bot)
        once = await once_weekly_lookback_weeks(bot)
        tasks = await bot.scheduler.get("board_weekly")
        closes = await bot.scheduler.get(CLOSE_TAG)
        parts = [
            f"Automatic weekly board is {'on' if enabled else 'off'}",
            f"gathering {weeks} week(s) per run",
        ]
        if once is not None:
            parts.append(f"one-time catch-up on next run: {once} week(s)")
        if tasks:
            nxt = min(task.run_at for task in tasks)
            parts.append(f"next run {nxt.format('YYYY-MM-DD HH:mm')} UTC")
        elif not enabled:
            parts.append("scheduled run removed")
        if closes:
            parts.append(f"{len(closes)} poll close task(s) pending")
        await window_success(ctx, " · ".join(parts))


loader.command(board)
