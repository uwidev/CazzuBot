"""Weekly board automation — Sunday 00:00 scrape → poll → grid → open.

The ``board_weekly`` scheduler tag fires at ``At(weekday=(6,), time="00:00")``
(Sunday 00:00 UTC): scrape the just-ended week from the source channel,
register + open a vote poll (items = grid cells, ``max_vote = n // 20 + 1``),
then post the week — the role-ping "voting has opened" announcement with the
numbered grid links, followed by the stitched grid image(s) with the poll
embed + vote button riding the LAST message. A week too big for one image
posts as several grid images (``MAX_IMAGES`` cells each); links that outgrow
one message's content limit spill onto extra messages first, so nothing is
ever dropped and every grid number stays reachable. ``/board weekly`` runs
the same flow manually (``force=True``, bypassing the done-guard) for
testing.

Targets are selected by ``bot.config.guild_kind`` (loaded from
``GUILD_ID_PROD``/``GUILD_ID_DEV`` in ``.env``): production ends at the
just-ended week with the production channels, development uses the
current week with the development channels. The window is generic: an
explicit half-open ``start``/``end`` overrides the week math, and
``weeks`` (or the persisted ``board.weekly.weeks`` setting) widens the
default backwards. ``board.weekly.once_weeks`` is a one-shot override
consumed by the next automatic fire. ``board.weekly.enabled`` gates
automatic fires and ``/board auto`` is the switch. A manual run in
flight blocks another run, so a command cannot stack a duplicate
poll/ping on the scheduler.
"""

import asyncio
import logging
import random
from dataclasses import dataclass

import hikari
import pendulum

from core import utils
from core.bot import CazzuBot
from core.errors import UserInputError
from core.scheduler import At

from . import db as board_db
from .logic import (
    MAX_IMAGES,
    build_grid,
    period_description,
    period_label,
    period_poll_label,
    period_window_key,
    scrape_week,
)
from plugins.misc.logic import prepare_banner
from plugins.poll import db as poll_db
from plugins.poll.extension import build_send_payload, set_poll_open

_log = logging.getLogger(__name__)

# -- channel ids (common noun first, variant suffix last) -----------------
SCRAPE_CHANNEL_PROD = 1002249390792122378
SCRAPE_CHANNEL_DEV = 584858037605498891
POST_CHANNEL_PROD = 327160579624009729
POST_CHANNEL_DEV = 460208165070307328

# poll copy + the voting-opened announcement (role ping + week header)
POLL_TITLE = "#just-cirno Voting {label}"
POLL_DESC = "Which image best represents last week?"
VOTE_ROLE_ID = 325859646512431104
MESSAGE_OPEN = "<@&{role_id}> {label} of #just-cirno voting is now open!"

# grid geometry for the weekly board post
GRID_COLUMNS = 5
GRID_CELL_SIZE = 768

# poll items per vote (the poll plugin's per-message item cap)
ITEMS_PER_VOTE = 20

# settings key recording which week was already run (the claim guard)
DONE_KEY = "board.weekly.done"

# automatic-run controls: whether the cadence fires, how many whole weeks
# each fire gathers by default (1 = the previous week), and an optional
# one-shot lookback for the next automatic fire only
ENABLED_KEY = "board.weekly.enabled"
WEEKS_KEY = "board.weekly.weeks"
ONCE_WEEKS_KEY = "board.weekly.once_weeks"
DEFAULT_LOOKBACK_WEEKS = 1
MAX_LOOKBACK_WEEKS = 52

# Sunday 00:00 UTC — re-armed by on_board_weekly_due and on_load
CADENCE = At(weekday=(6,), time="00:00")

# the Monday-00:00 close task (payload: pid, cid, start, retry)
CLOSE_TAG = "board_weekly_close"
WINNER_MSG = "# {label} of just-cirno voting — winner:\n{msg_url}"
NO_VOTES_MSG = "# {label} of just-cirno voting — no votes!"


def _max_vote(items: int) -> int:
    """Votes allowed per member: one per 20 grid cells, at least one."""
    return max(1, items // ITEMS_PER_VOTE + 1)


def weekly_targets(guild_kind: str) -> tuple[int, int, bool]:
    """(scrape_channel, post_channel, current_week) for the guild side.

    production → the production channels, scraping last week (the
    ``/board scrape`` default); development → the development channels,
    scraping the current week.
    """
    if guild_kind == "production":
        return SCRAPE_CHANNEL_PROD, POST_CHANNEL_PROD, False
    return SCRAPE_CHANNEL_DEV, POST_CHANNEL_DEV, True


@dataclass(slots=True)
class WeeklyResult:
    """Outcome of one weekly run; aborted runs carry a reason."""

    aborted: bool = False
    reason: str = ""
    week_label: str = ""
    scraped: int = 0
    poll_id: int | None = None


async def is_weekly_enabled(bot: CazzuBot) -> bool:
    """Whether automatic weekly runs are active (default: enabled)."""
    return bool(await bot.settings.get(ENABLED_KEY, True))


async def weekly_lookback_weeks(bot: CazzuBot) -> int:
    """How many whole weeks an automatic run gathers (clamped 1..52)."""
    raw = await bot.settings.get(WEEKS_KEY, DEFAULT_LOOKBACK_WEEKS)
    try:
        weeks = int(raw)
    except TypeError, ValueError:
        weeks = DEFAULT_LOOKBACK_WEEKS
    return min(max(weeks, 1), MAX_LOOKBACK_WEEKS)


async def set_weekly_lookback_weeks(bot: CazzuBot, weeks: int) -> None:
    """Persist the automatic-run lookback window."""
    if not 1 <= weeks <= MAX_LOOKBACK_WEEKS:
        raise UserInputError(
            f"weeks must be between 1 and {MAX_LOOKBACK_WEEKS}"
        )
    await bot.settings.set(WEEKS_KEY, weeks)


async def once_weekly_lookback_weeks(bot: CazzuBot) -> int | None:
    """The one-shot lookback for the next automatic fire, if armed."""
    raw = await bot.settings.get(ONCE_WEEKS_KEY)
    if raw is None:
        return None
    try:
        weeks = int(raw)
    except TypeError, ValueError:
        return None
    if not 1 <= weeks <= MAX_LOOKBACK_WEEKS:
        return None
    return weeks


async def set_once_weekly_lookback_weeks(
    bot: CazzuBot, weeks: int | None
) -> None:
    """Arm (or clear with None) the one-shot automatic lookback."""
    if weeks is None:
        await bot.settings.delete(ONCE_WEEKS_KEY)
        return
    if not 1 <= weeks <= MAX_LOOKBACK_WEEKS:
        raise UserInputError(
            f"once_weeks must be between 1 and {MAX_LOOKBACK_WEEKS}"
        )
    await bot.settings.set(ONCE_WEEKS_KEY, weeks)


async def set_weekly_enabled(bot: CazzuBot, enabled: bool) -> None:
    """Persist the automatic-run switch and sync the scheduled row.

    Disabling removes any pending ``board_weekly`` row (including an
    overdue one), so a boot or tick cannot still fire it; enabling arms
    the next Sunday occurrence fresh.
    """
    await bot.settings.set(ENABLED_KEY, enabled)
    if enabled:
        await bot.scheduler.arm("board_weekly", CADENCE)
    else:
        await bot.scheduler.drop_tag("board_weekly")


def _run_lock(bot: CazzuBot) -> asyncio.Lock:
    """The per-bot single-flight lock for weekly runs."""
    lock = getattr(bot, "_board_weekly_run_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        setattr(bot, "_board_weekly_run_lock", lock)
    return lock


async def _resolve_window(
    bot: CazzuBot,
    now: pendulum.DateTime,
    *,
    start: pendulum.DateTime | None,
    end: pendulum.DateTime | None,
    weeks: int | None,
) -> tuple[int, int, pendulum.DateTime, pendulum.DateTime]:
    """(scrape_channel, post_channel, window_start, window_end).

    An explicit [start, end) range wins; otherwise the guild side picks
    the production week-ending boundary or the development current week,
    and ``weeks`` (or the persisted default) widens it backwards.
    """
    scrape_channel, post_channel, current_week = weekly_targets(
        bot.config.guild_kind
    )
    if (start is None) != (end is None):
        raise UserInputError("start and end must be given together")
    if start is not None and end is not None:
        if weeks is not None:
            raise UserInputError("use either weeks or start/end, not both")
        if end <= start:
            raise UserInputError("end must be after start")
        return scrape_channel, post_channel, start, end
    count = (
        weeks if weeks is not None else await weekly_lookback_weeks(bot)
    )
    if not 1 <= count <= MAX_LOOKBACK_WEEKS:
        raise UserInputError(
            f"weeks must be between 1 and {MAX_LOOKBACK_WEEKS}"
        )
    base = utils.week_start(now)
    window_end = base.add(days=7) if current_week else base
    window_start = window_end.subtract(days=7 * count)
    return scrape_channel, post_channel, window_start, window_end


async def _download_url(url: str) -> bytes:
    """Fetch raw bytes from a URL (module-level for test stubbing)."""
    return await hikari.files.URL(url).read()


def _attachment_id(image_url: str) -> int | None:
    """The attachment snowflake in a stored CDN url (None if unparsable)."""
    parts = image_url.split("?", 1)[0].split("/")
    if len(parts) < 2:
        return None
    try:
        return int(parts[-2])
    except ValueError:
        return None


async def _winner_image(bot: CazzuBot, winner: board_db.BoardRow) -> bytes:
    """Download the winning image from a FRESHLY minted CDN url.

    The stored ``image_url`` still carries the signed query
    (``?ex=&is=&hm=``) Discord minted at scrape time, and that signature
    lives roughly 24h. The close runs exactly 24h after the scrape
    (``now.add(days=1)``), so the stored url is already dead by then
    (404, "This content is no longer available") and the banner silently
    never changes. Fetching the message again mints a new signature; the
    attachment is matched by the snowflake in the stored url because a
    message can hold several images.
    """
    message = await bot.rest.fetch_message(
        winner.channel_id, winner.message_id
    )
    wanted = _attachment_id(winner.image_url)
    attachment = next(
        (a for a in message.attachments if a.id == wanted), None
    )
    if attachment is None and message.attachments:
        attachment = message.attachments[0]
    if attachment is None:
        raise RuntimeError("winning message has no attachments")
    return await _download_url(str(attachment.url))


async def run_weekly(
    bot: CazzuBot,
    *,
    force: bool = False,
    start: pendulum.DateTime | None = None,
    end: pendulum.DateTime | None = None,
    weeks: int | None = None,
) -> WeeklyResult:
    """The full weekly flow: targets → guard → scrape → claim → select →
    poll → one combined message (announcement + grid + poll embed/button).

    Re-arming the scheduler cadence is the scheduler handler's job, not
    this function's. ``force=True`` bypasses the done-guard so weeks can
    be re-run (the manual ``/board weekly`` test command). ``start``/``end``
    override the gathering window (half-open UTC); ``weeks`` widens the
    default window backwards. A run already in flight aborts instead of
    posting a duplicate poll/ping.
    """
    lock = _run_lock(bot)
    if lock.locked():
        _log.info(
            "weekly run requested while another is in flight; skipping"
        )
        return WeeklyResult(
            aborted=True, reason="weekly flow already running"
        )
    async with lock:
        return await _run_weekly(
            bot, force=force, start=start, end=end, weeks=weeks
        )


async def _run_weekly(
    bot: CazzuBot,
    *,
    force: bool,
    start: pendulum.DateTime | None,
    end: pendulum.DateTime | None,
    weeks: int | None,
) -> WeeklyResult:
    """The locked body of :func:`run_weekly`."""
    now = pendulum.now("UTC")
    (
        scrape_channel,
        post_channel,
        window_start,
        window_end,
    ) = await _resolve_window(bot, now, start=start, end=end, weeks=weeks)
    week_label = period_window_key(window_start, window_end)
    label = period_label(window_start, window_end)
    day = window_start.format("YYYY-MM-DD")

    if not force:
        done = await bot.settings.get(DONE_KEY, "")
        if done == week_label:
            _log.info(
                "weekly run for %s already done; skipping", week_label
            )
            return WeeklyResult(
                aborted=True,
                reason=f"{week_label} already done",
                week_label=week_label,
            )

    # the scrape is incremental (re-scrapes add nothing), so the abort
    # decision keys on whether the week HAS rows — a force re-run of an
    # already-scraped week proceeds from the stored rows
    await scrape_week(
        bot.rest,
        bot.db,
        bot.config.guild_id,
        scrape_channel,
        window_start,
        window_end,
        download=_download_url,
    )
    rows = await board_db.get_week_images(
        bot.db,
        window_start.isoformat(),
        window_end.isoformat(),
        scrape_channel,
    )
    # curation: excluded messages (reaction toggle) never make the board
    rows = await board_db.drop_excluded(bot.db, rows)
    if not rows:
        _log.warning(
            "weekly scrape for %s found no images; aborting", week_label
        )
        return WeeklyResult(
            aborted=True,
            reason=f"No images scraped for {week_label}",
            week_label=week_label,
        )
    # claim the week — a failure from here on must never duplicate the
    # poll/board on retry; the owner re-runs via /board weekly or by
    # clearing the key
    await bot.settings.set(DONE_KEY, week_label)

    if len(rows) > MAX_IMAGES:
        # the grid holds MAX_IMAGES cells — sample so the poll items
        # always match the grid numbers
        rows = sorted(
            random.sample(rows, MAX_IMAGES), key=lambda r: (r.ts, r.id)
        )

    # one combined message: the role-ping announcement + grid header/links
    # in the content, the grid as the attachment, the poll embed + vote
    # button as the embed/component
    announcement = MESSAGE_OPEN.format(role_id=VOTE_ROLE_ID, label=label)
    try:
        grid = await build_grid(
            bot.db,
            rows,
            download=_download_url,
            label=label,
            columns=GRID_COLUMNS,
            cell_size=GRID_CELL_SIZE,
            header_prefix=announcement + "\n",
        )
    except UserInputError as err:
        raise RuntimeError(f"grid stitch failed: {err}") from err
    if not grid.survivors:
        raise RuntimeError("all scraped images vanished before posting")

    # poll items = the stitched survivors (the IDENTICAL list the grid's
    # numbers and message links came from), so poll iids always match the
    # numbered grid
    n = len(grid.survivors)
    pid = await poll_db.add_poll(
        bot.db,
        POLL_TITLE.format(
            label=period_poll_label(window_start, window_end)
        ),
        period_description(window_start, window_end),
        _max_vote(n),
    )
    if pid is None:
        raise RuntimeError("poll registration returned no id")
    await poll_db.add_items_dummy(bot.db, pid, n)
    await poll_db.set_open(bot.db, pid, True)

    poll_row = await poll_db.get_poll(bot.db, pid)
    if poll_row is None:
        raise RuntimeError(f"poll #{pid} missing right after registration")
    embed, row = build_send_payload(poll_row)
    # link pages first (nothing dropped), then the grid image(s) with the
    # poll embed + vote button riding the LAST one
    for page in grid.pages[:-1]:
        await bot.rest.create_message(
            post_channel,
            content=page.content,
            # the first page opens with a <@&VOTE_ROLE_ID> ping — hikari's
            # default allowed_mentions is {"parse": []} (no pings), so
            # enable them
            user_mentions=True,
            role_mentions=True,
        )
    last = grid.pages[-1]
    poll_message = await bot.rest.create_message(
        post_channel,
        content=last.content,
        embed=embed,
        component=row,
        attachment=hikari.Bytes(last.data, f"board-{day}.webp"),
        user_mentions=True,
        role_mentions=True,
    )
    await poll_db.set_mid(bot.db, pid, poll_message.id, post_channel)
    # auto-close 24h after the open (Monday 00:00 UTC for a Sunday open);
    # the payload freezes the posted row ids so the close-time winner
    # resolution reads the IDENTICAL scoped list (sampling excluded)
    # and the source channel/window so a generic range resolves the same
    # rows. Only the newest flow keeps a close task: a force re-run
    # supersedes a still-pending close from the poll it replaced.
    await bot.scheduler.drop_tag(CLOSE_TAG)
    await bot.scheduler.add(
        CLOSE_TAG,
        now.add(days=1),
        {
            "pid": pid,
            "cid": post_channel,
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "scrape": scrape_channel,
            "retry": True,
            "ids": [r.id for r in grid.survivors],
        },
    )

    _log.info(
        "weekly board done: %s, %d image(s), poll #%d", week_label, n, pid
    )
    return WeeklyResult(week_label=week_label, scraped=n, poll_id=pid)


async def on_board_weekly_close(
    bot: CazzuBot, payload: dict[str, object]
) -> None:
    """Scheduler handler for ``board_weekly_close`` — close the weekly
    poll (button removed) and resolve the winner: highest-voted image →
    guild banner + winner announcement in the poll channel.
    """
    pid = int(str(payload["pid"]))
    cid = int(str(payload["cid"]))
    start = pendulum.parse(str(payload["start"]))
    if not isinstance(start, pendulum.DateTime):
        raise UserInputError("invalid week start in close payload")
    raw_end = payload.get("end")
    if raw_end is None:
        end = start.add(days=7)
    else:
        parsed_end = pendulum.parse(str(raw_end))
        if not isinstance(parsed_end, pendulum.DateTime):
            raise UserInputError("invalid window end in close payload")
        end = parsed_end
    scrape_raw = payload.get("scrape")
    scrape_channel = (
        int(str(scrape_raw))
        if scrape_raw is not None
        else weekly_targets(bot.config.guild_kind)[0]
    )
    raw_ids = payload.get("ids")
    ids = [int(x) for x in raw_ids] if isinstance(raw_ids, list) else None

    # a deleted poll (row removed, or its message gone) has nothing left to
    # close or announce; the leftover scheduler row must not post a ghost
    # result (a force re-run also drops this row when it schedules its own)
    poll_row = await poll_db.get_poll(bot.db, pid)
    if poll_row is None:
        _log.info(
            "board_weekly_close: poll #%d no longer exists; skipping", pid
        )
        return
    if poll_row.mid is not None and poll_row.cid is not None:
        try:
            await bot.rest.fetch_message(poll_row.cid, poll_row.mid)
        except hikari.NotFoundError:
            _log.info(
                "board_weekly_close: poll #%d message was deleted; skipping",
                pid,
            )
            await poll_db.set_open(bot.db, pid, False)
            return

    err = await set_poll_open(bot, pid, open=False)
    if err:
        _log.warning("board_weekly_close: %s", err)
    await _announce_winner(
        bot,
        pid,
        cid,
        start,
        end,
        ids=ids,
        scrape_channel=scrape_channel,
    )


async def _announce_winner(
    bot: CazzuBot,
    pid: int,
    cid: int,
    start: pendulum.DateTime,
    end: pendulum.DateTime,
    *,
    ids: list[int] | None = None,
    scrape_channel: int | None = None,
) -> None:
    """The highest-voted grid cell → guild banner + winner message.

    Poll items are the grid numbers in row order, so the winning iid maps
    straight onto the posted rows. ``ids`` is the frozen list of posted
    row ids (run_weekly stores it in the close payload): the winner is
    resolved BY that id against the current (week ∩ canonical channel,
    exclusions applied) rows, so the mapping always matches the posted
    grid even when a week was sampled down to MAX_IMAGES or a row was
    excluded after posting. A poll with no votes just gets the no-votes
    message (no banner change). The banner image is re-downloaded from a
    url minted at close time, never the week-old signed one (see
    ``_winner_image``).
    """
    label = period_label(start, end)
    results = await poll_db.get_results(bot.db, pid)
    if not results:
        _log.info("board_weekly_close: poll #%d had no votes", pid)
        await bot.rest.create_message(
            cid, content=NO_VOTES_MSG.format(label=label)
        )
        return

    # the rows a weekly run posts are scoped to the canonical scrape
    # channel, minus anything excluded since (the same filter the post
    # used) — winner resolution reads the IDENTICAL scoped list
    rows = await board_db.get_week_images(
        bot.db,
        start.isoformat(),
        end.isoformat(),
        scrape_channel
        if scrape_channel is not None
        else weekly_targets(bot.config.guild_kind)[0],
    )
    rows = await board_db.drop_excluded(bot.db, rows)
    index = results[0].iid - 1  # ORDER BY count DESC
    if ids is not None:
        # resolve strictly by the frozen posted row id — positional index
        # into the re-read would shift if a row was excluded after posting
        if not 0 <= index < len(ids):
            _log.warning(
                "board_weekly_close: winner iid %d out of range (%d rows)",
                results[0].iid,
                len(ids),
            )
            return
        winner = next((r for r in rows if r.id == ids[index]), None)
        if winner is None:
            _log.warning(
                "board_weekly_close: winner row %d was excluded or "
                "deleted after posting",
                ids[index],
            )
            return
    else:  # legacy payload without frozen ids (defensive)
        if not 0 <= index < len(rows):
            _log.warning(
                "board_weekly_close: winner iid %d out of range (%d rows)",
                results[0].iid,
                len(rows),
            )
            return
        winner = rows[index]

    try:
        data = await _winner_image(bot, winner)
        banner = prepare_banner(data)
        await bot.rest.edit_guild(
            bot.config.guild_id, banner=hikari.Bytes(banner, "banner.jpg")
        )
    except Exception:
        # a failed banner must not lose the winner announcement
        _log.exception(
            "board_weekly_close: failed to set guild banner from %s",
            winner.msg_url,
        )
    await bot.rest.create_message(
        cid,
        content=WINNER_MSG.format(label=label, msg_url=winner.msg_url),
    )
