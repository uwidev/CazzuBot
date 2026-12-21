"""Board plugin — weekly automation tests.

``run_weekly`` (the shared scrape → poll → grid flow), its done-guard,
the guild-side target selection, and the ``board_weekly`` scheduler
handler / cadence arming. ``seeded_bot`` provides the booted bot with
fake cache/rest wired in; ``weekly._download_url`` is stubbed.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io

import pendulum
from PIL import Image

from core import utils
from core.bot import CazzuBot
from plugins.board import (
    CADENCE,
    BoardPlugin,
    on_board_weekly_close,
    on_board_weekly_due,
)
from plugins.board import weekly
from plugins.board import db as board_db
from plugins.board.logic import (
    period_label,
    period_poll_label,
    period_window_key,
)
from plugins.board.weekly import (
    CLOSE_TAG,
    DONE_KEY,
    ENABLED_KEY,
    MESSAGE_OPEN,
    POLL_DESC,
    POLL_TITLE,
    POST_CHANNEL_DEV,
    POST_CHANNEL_PROD,
    SCRAPE_CHANNEL_DEV,
    SCRAPE_CHANNEL_PROD,
    VOTE_ROLE_ID,
    _attachment_id,
    once_weekly_lookback_weeks,
    run_weekly,
    set_once_weekly_lookback_weeks,
    set_weekly_enabled,
    set_weekly_lookback_weeks,
    weekly_lookback_weeks,
    weekly_targets,
)
from plugins.poll import db as poll_db
from tests.fakes import FakeAttachment, FakeMessage, rest_of


def _bytes_for(url: str) -> bytes:
    """Distinct PNG bytes per url (same-length urls must not collide)."""
    buf = io.BytesIO()
    color = (
        int(hashlib.sha256(url.encode()).hexdigest()[0:2], 16),
        int(hashlib.sha256(url.encode()).hexdigest()[2:4], 16),
        int(hashlib.sha256(url.encode()).hexdigest()[4:6], 16),
    )
    Image.new("RGB", (8, 8), color).save(buf, "PNG")
    return buf.getvalue()


async def _fake_download_url(url: str) -> bytes:
    return _bytes_for(url)


def _seed_week(
    bot: CazzuBot,
    *,
    channel_id: int,
    week: int = 1,
    count: int = 3,
) -> None:
    """Seed ``count`` image messages ``week`` weeks before this one
    (week=1 = last week, matching the production default)."""
    start = utils.week_start(pendulum.now("UTC")).subtract(days=7 * week)
    inside = start.add(hours=12)
    rest = rest_of(bot)
    for i in range(count):
        rest.messages[(channel_id, i + 1)] = FakeMessage(
            id=i + 1,
            channel_id=channel_id,
            created_at=inside.add(hours=i),
            attachments=[
                FakeAttachment(
                    id=i + 1,
                    filename=f"img{i}.png",
                    url=f"https://example.com/img{i}.png",
                )
            ],
        )


def test_weekly_targets_production() -> None:
    assert weekly_targets("production") == (
        SCRAPE_CHANNEL_PROD,
        POST_CHANNEL_PROD,
        False,
    )


def test_weekly_targets_development() -> None:
    assert weekly_targets("development") == (
        SCRAPE_CHANNEL_DEV,
        POST_CHANNEL_DEV,
        True,
    )


async def test_run_weekly_full_flow_dev(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """Scrape the current week → poll + grid + MESSAGE_OPEN in the dev
    post channel, poll open with n items and max_vote = n // 20 + 1."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    now = pendulum.now("UTC")
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=3)

    result = await run_weekly(bot)

    assert not result.aborted
    assert result.scraped == 3
    assert result.poll_id is not None
    week_no, year = utils.week_number(utils.week_start(now))
    assert result.week_label == f"{year}-W{week_no:02}"

    poll_row = await poll_db.get_poll(bot.db, result.poll_id)
    assert poll_row is not None
    assert poll_row.title == POLL_TITLE.format(
        label=period_poll_label(
            utils.week_start(now), utils.week_start(now).add(days=7)
        )
    )
    assert poll_row.description == POLL_DESC
    assert poll_row.max_vote == 1  # 3 // 20 + 1
    assert poll_row.open == 1
    assert len(await poll_db.get_items(bot.db, result.poll_id)) == 3

    created = rest_of(bot).created
    assert len(created) == 1  # announcement + grid + poll in one message
    msg = created[0]
    assert msg.channel_id == POST_CHANNEL_DEV
    assert msg.embeds  # the poll embed
    content = msg.content
    assert content.startswith(
        MESSAGE_OPEN.format(role_id=VOTE_ROLE_ID, label=f"Week {week_no}")
    )
    assert f"Week {week_no} — 3 image(s)" in content
    assert (
        f"[1](https://discord.com/channels/2/{SCRAPE_CHANNEL_DEV}/1)"
        in content
    )
    # the <@&VOTE_ROLE_ID> opener must actually ping — hikari's default
    # allowed_mentions is {"parse": []}
    assert msg.create_kwargs is not None
    assert msg.create_kwargs["role_mentions"] is True
    assert msg.create_kwargs["user_mentions"] is True
    assert poll_row.mid == msg.id
    assert poll_row.cid == POST_CHANNEL_DEV
    assert await bot.settings.get(DONE_KEY) == result.week_label


async def test_run_weekly_guard_skips_and_force_reruns(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=2)

    first = await run_weekly(bot)
    assert not first.aborted

    second = await run_weekly(bot)
    assert second.aborted
    assert "already done" in second.reason
    assert await bot.db.fetchval("SELECT COUNT(*) FROM poll") == 1
    assert len(rest_of(bot).created) == 1

    forced = await run_weekly(bot, force=True)
    assert not forced.aborted
    assert await bot.db.fetchval("SELECT COUNT(*) FROM poll") == 2


async def test_run_weekly_empty_week_aborts(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot

    result = await run_weekly(bot)

    assert result.aborted
    assert "No images" in result.reason
    assert await bot.db.fetchval("SELECT COUNT(*) FROM poll") == 0
    assert rest_of(bot).created == []
    assert await bot.settings.get(DONE_KEY, "") == ""


async def test_run_weekly_samples_over_max_images(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """A 60-image week samples down to MAX_IMAGES grid cells/poll items."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=60)

    result = await run_weekly(bot)

    assert not result.aborted
    assert result.scraped == 50
    assert result.poll_id is not None
    poll_row = await poll_db.get_poll(bot.db, result.poll_id)
    assert poll_row is not None
    assert poll_row.max_vote == 3  # 50 // 20 + 1
    assert len(await poll_db.get_items(bot.db, result.poll_id)) == 50
    assert "50 image(s)" in rest_of(bot).created[0].content


async def test_run_weekly_links_never_truncated_over_messages(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """The grid index is complete: a 50-cell week posts every numbered
    link, and the poll embed + vote button ride the LAST message."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=50)

    result = await run_weekly(bot)

    assert not result.aborted
    created = rest_of(bot).created
    assert created, "weekly run posted nothing"
    # every grid number is reachable from some message
    linked = "\n".join(m.content or "" for m in created)
    assert "…" not in linked  # nothing was tail-dropped
    for i in range(1, 51):
        assert f"[{i}](https://discord.com/channels/2/" in linked
    # the poll (embed + vote button) + grid upload are on the last message
    last = created[-1]
    assert last.embeds
    assert last.create_kwargs is not None
    assert last.create_kwargs.get("component") is not None
    assert last.create_kwargs.get("attachment") is not None
    assert result.poll_id is not None
    poll_row = await poll_db.get_poll(bot.db, result.poll_id)
    assert poll_row is not None
    assert poll_row.mid == last.id  # the poll lives on the final message


async def test_run_weekly_ignores_stray_channel_rows(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """Rows scraped from ANOTHER channel the same week never leak into the
    weekly board — reads are (week ∩ canonical channel) only."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=2)
    # a manual scrape of a different channel, same week window
    start = utils.week_start(pendulum.now("UTC"))
    await board_db.add_image(
        bot.db,
        start.add(days=2).isoformat(),
        "https://example.com/stray.png",
        "https://discord.com/channels/2/88/1",
        "hash-stray",
        88,
        1,
    )

    result = await run_weekly(bot)

    assert not result.aborted
    assert result.scraped == 2
    assert result.poll_id is not None
    content = rest_of(bot).created[0].content
    assert "2 image(s)" in content
    assert "https://discord.com/channels/2/88/" not in content
    assert (
        f"[1](https://discord.com/channels/2/{SCRAPE_CHANNEL_DEV}/1)"
        in content
    )
    poll_row = await poll_db.get_poll(bot.db, result.poll_id)
    assert poll_row is not None
    # poll items = the canonical channel's rows only (same scoped list)
    assert len(await poll_db.get_items(bot.db, result.poll_id)) == 2


async def test_run_weekly_drops_excluded_images(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """Excluded messages (reaction curation) never make the weekly grid —
    same filter as /board post, applied before sampling/poll."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=3)
    # a mod excluded message 2 during the week
    await board_db.add_exclusion(
        bot.db, 2, 1, pendulum.now("UTC").isoformat()
    )

    result = await run_weekly(bot)

    assert not result.aborted
    assert result.scraped == 2
    content = rest_of(bot).created[0].content
    assert "2 image(s)" in content
    assert (
        f"[1](https://discord.com/channels/2/{SCRAPE_CHANNEL_DEV}/1)"
        in content
    )
    assert (
        f"[2](https://discord.com/channels/2/{SCRAPE_CHANNEL_DEV}/3)"
        in content
    )
    assert f"channels/2/{SCRAPE_CHANNEL_DEV}/2" not in content
    assert result.poll_id is not None
    assert len(await poll_db.get_items(bot.db, result.poll_id)) == 2


async def test_run_weekly_close_winner_maps_posted_sample(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """A >MAX_IMAGES week: the close payload freezes the posted rows, so
    the winning iid resolves onto the SAME row the grid numbered at post
    time (the re-read can't reproduce the random sample on its own)."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=60)

    result = await run_weekly(bot)
    assert not result.aborted
    assert result.scraped == 50
    assert result.poll_id is not None

    tasks = await bot.scheduler.get(CLOSE_TAG)
    assert len(tasks) == 1
    payload = tasks[0].payload
    ids = [int(x) for x in payload["ids"]]
    assert len(ids) == 50
    assert len(set(ids)) == 50  # the posted rows, no duplicates

    # vote for grid cell 1 → its winner must be the first posted row
    await poll_db.add_votes(bot.db, result.poll_id, [1, 1, 1], 424242)
    rest = rest_of(bot)
    rest.created.clear()
    await on_board_weekly_close(bot, payload)

    winner = await bot.db.fetchone(
        "SELECT msg_url FROM board WHERE id = ?", ids[0]
    )
    assert winner is not None
    last = rest.created[-1].content or ""
    assert "https://discord.com/channels/2/" in last
    assert winner["msg_url"] in last


async def test_run_weekly_production_last_week_prod_channels(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """guild_kind=production → last week's window + the prod channels."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    bot.config = dataclasses.replace(bot.config, guild_kind="production")
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_PROD, week=1, count=2)

    result = await run_weekly(bot)

    assert not result.aborted
    week_no, year = utils.week_number(
        utils.week_start(pendulum.now("UTC")).subtract(days=7)
    )
    assert result.week_label == f"{year}-W{week_no:02}"
    assert [m.channel_id for m in rest_of(bot).created] == [
        POST_CHANNEL_PROD
    ]
    assert result.poll_id is not None
    poll_row = await poll_db.get_poll(bot.db, result.poll_id)
    assert poll_row is not None
    assert poll_row.title == POLL_TITLE.format(label=f"W{week_no}")


# -- scheduler wiring --------------------------------------------------------


async def test_on_board_weekly_due_rearms(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """Even an aborted fire (empty week) re-arms the next Sunday."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot

    await on_board_weekly_due(bot, {})

    rows = await bot.scheduler.get("board_weekly")
    assert len(rows) == 1
    assert rows[0].run_at > pendulum.now("UTC")
    assert rows[0].payload.get("retry") is True


async def test_board_on_load_arms_when_rowless(bot: CazzuBot) -> None:
    await BoardPlugin().on_load(bot)
    rows = await bot.scheduler.get("board_weekly")
    assert len(rows) == 1
    assert rows[0].run_at > pendulum.now("UTC")
    assert rows[0].payload.get("retry") is True


async def test_board_on_load_leaves_existing_row(bot: CazzuBot) -> None:
    run_at = pendulum.now("UTC").add(days=2)
    await bot.scheduler.add("board_weekly", run_at)
    await BoardPlugin().on_load(bot)
    rows = await bot.scheduler.get("board_weekly")
    assert len(rows) == 1
    assert rows[0].run_at == run_at


def test_cadence_is_sunday_midnight() -> None:
    now = pendulum.datetime(2026, 8, 13, 12, 0, tz="UTC")  # a Thursday
    nxt = CADENCE.next_run(now)
    assert nxt.day_of_week == pendulum.SUNDAY
    assert (nxt.hour, nxt.minute) == (0, 0)
    assert nxt > now


# -- close + winner ----------------------------------------------------------


async def test_run_weekly_schedules_monday_close(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """The open poll auto-closes 24h later (Monday 00:00 UTC)."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    now = pendulum.now("UTC")
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=2)

    result = await run_weekly(bot)

    rows = await bot.scheduler.get(CLOSE_TAG)
    assert len(rows) == 1
    task = rows[0]
    assert task.payload["pid"] == result.poll_id
    assert task.payload["cid"] == POST_CHANNEL_DEV
    assert task.payload["retry"] is True
    # the close payload freezes the posted row ids (the winner mapping)
    assert task.payload["ids"] == [1, 2]  # 2 seeded images, ids 1..2
    assert pendulum.parse(str(task.payload["start"])) is not None
    assert task.run_at >= now.add(days=1).start_of("minute")


async def test_board_weekly_close_resolves_winner(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """Close: poll flag off + button removed; winner → guild banner + msg."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=3)
    result = await run_weekly(bot)
    assert result.poll_id is not None
    await poll_db.add_votes(bot.db, result.poll_id, [1, 1, 1], 424242)
    rows = await bot.scheduler.get(CLOSE_TAG)
    assert len(rows) == 1

    rest = rest_of(bot)
    rest.created.clear()
    await on_board_weekly_close(bot, rows[0].payload)

    poll_row = await poll_db.get_poll(bot.db, result.poll_id)
    assert poll_row is not None and poll_row.open == 0
    # the vote button was removed from the poll message
    assert rest.edited and rest.edited[-1][1]["component"] is None
    # the winning image became the guild banner
    assert len(rest.guild_edits) == 1
    assert "banner" in rest.guild_edits[0][1]
    # winner announcement in the post channel, linking the original message
    assert rest.created and rest.created[-1].channel_id == POST_CHANNEL_DEV
    winner_msg = rest.created[-1].content or ""
    assert "# Week" in winner_msg
    assert "https://discord.com/channels/2/" in winner_msg


def test_attachment_id_parses_stored_cdn_url() -> None:
    """The attachment snowflake is readable from a stored CDN url, and a
    url without one (a test/placeholder) reports None."""
    url = (
        "https://cdn.discordapp.com/attachments/1002249390792122378/"
        "1553683132052537354/Big_Dawg..jpg?ex=6ac2b56c&is=6ac163ec"
        "&hm=e2e4a5517db45d2cb925987e138e850190ff5dcb4cb120c09b9b92bda"
    )
    assert _attachment_id(url) == 1553683132052537354
    assert _attachment_id("https://example.com/img0.png") is None


async def test_board_weekly_close_remints_the_expired_cdn_url(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """The banner must come from a url minted at close time.

    The close fires exactly 24h after the scrape, while the signed query
    Discord minted at scrape time only lives ~24h: the stored url 404s by
    then (production W39-W42 all failed this way). A close that still
    downloads the stored url leaves the banner unset; one that refetches
    the message sets it from the fresh signature.
    """
    requested: list[str] = []

    async def _expiry_aware(url: str) -> bytes:
        if "ex=" in url:  # a signed url is dead by close time
            raise RuntimeError("404: This content is no longer available.")
        requested.append(url)
        return _bytes_for(url)

    monkeypatch.setattr(weekly, "_download_url", _expiry_aware)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=3)
    result = await run_weekly(bot)
    assert result.poll_id is not None
    await poll_db.add_votes(bot.db, result.poll_id, [1, 1], 424242)
    rows = await bot.scheduler.get(CLOSE_TAG)
    assert len(rows) == 1
    ids = [int(x) for x in rows[0].payload["ids"]]
    # what the scrape stored: a signed url, already expired at close time
    cdn = "https://cdn.discordapp.com/attachments/584858037605498891/1/"
    await bot.db.execute(
        "UPDATE board SET image_url = ? WHERE id = ?",
        cdn + "img0.png?ex=6ac2b56c&is=6ac163ec&hm=dead",
        ids[0],
    )

    rest = rest_of(bot)
    requested.clear()
    await on_board_weekly_close(bot, rows[0].payload)

    assert rest.guild_edits, "banner was not set"
    assert requested == ["https://example.com/img0.png"]


async def test_board_weekly_close_deleted_source_still_announces(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """A deleted winning message costs the banner, never the announcement:
    the remint fetch 404s and only the log records it."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=2)
    result = await run_weekly(bot)
    assert result.poll_id is not None
    await poll_db.add_votes(bot.db, result.poll_id, [1], 424242)
    rows = await bot.scheduler.get(CLOSE_TAG)
    assert len(rows) == 1
    ids = [int(x) for x in rows[0].payload["ids"]]
    row = await bot.db.fetchone(
        "SELECT channel_id, message_id FROM board WHERE id = ?", ids[0]
    )
    assert row is not None
    rest = rest_of(bot)
    rest.messages.pop((row["channel_id"], row["message_id"]))

    await on_board_weekly_close(bot, rows[0].payload)

    assert rest.guild_edits == []  # no source image → no banner change
    winner_msg = rest.created[-1].content or ""
    assert "# Week" in winner_msg


async def test_board_weekly_close_no_votes(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """No votes → a no-votes message and no banner change."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=2)
    result = await run_weekly(bot)
    assert result.poll_id is not None
    rows = await bot.scheduler.get(CLOSE_TAG)
    assert len(rows) == 1

    rest = rest_of(bot)
    rest.created.clear()
    await on_board_weekly_close(bot, rows[0].payload)

    assert rest.guild_edits == []  # no winner → no banner change
    last = rest.created[-1].content or ""
    assert "no votes" in last


# -- generic windows, active control, stale tasks ---------------------------


async def test_run_weekly_explicit_date_range_gathers_range(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """A start/end range replaces the week window (labels, scrape, poll)."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    rest = rest_of(bot)
    start = pendulum.datetime(2025, 12, 1, tz="UTC")
    end = pendulum.datetime(2025, 12, 11, tz="UTC")

    for i, when in enumerate(
        (start.add(hours=2), start.add(days=5), end.add(days=1)),
        start=1,
    ):
        rest.messages[(SCRAPE_CHANNEL_DEV, i)] = FakeMessage(
            id=i,
            channel_id=SCRAPE_CHANNEL_DEV,
            created_at=when,
            attachments=[
                FakeAttachment(
                    id=i,
                    filename=f"r{i}.png",
                    url=f"https://example.com/range{i}.png",
                )
            ],
        )

    result = await run_weekly(bot, start=start, end=end)

    assert not result.aborted
    assert result.scraped == 2
    assert result.week_label == period_window_key(start, end)
    content = rest.created[0].content or ""
    assert "2025-12-01 to 2025-12-10" in content
    assert "2 image(s)" in content
    assert result.poll_id is not None
    poll_row = await poll_db.get_poll(bot.db, result.poll_id)
    assert poll_row is not None
    assert poll_row.title == POLL_TITLE.format(
        label=period_poll_label(start, end)
    )
    assert "2025-12-01 to 2025-12-10" in poll_row.description
    close = (await bot.scheduler.get(CLOSE_TAG))[0].payload
    assert close["start"] == start.isoformat()
    assert close["end"] == end.isoformat()


async def test_run_weekly_lookback_weeks_gathers_multiple_weeks(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """production with weeks=2 gathers the two weeks before the boundary."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    bot.config = dataclasses.replace(bot.config, guild_kind="production")
    boundary = utils.week_start(pendulum.now("UTC"))
    rest = rest_of(bot)
    mid = 1
    for weeks_ago, count in ((1, 2), (2, 2), (3, 1)):
        inside = boundary.subtract(days=7 * weeks_ago)
        for i in range(count):
            rest.messages[(SCRAPE_CHANNEL_PROD, mid)] = FakeMessage(
                id=mid,
                channel_id=SCRAPE_CHANNEL_PROD,
                created_at=inside.add(hours=12 + i),
                attachments=[
                    FakeAttachment(
                        id=mid,
                        filename=f"m{mid}.png",
                        url=f"https://example.com/m{mid}.png",
                    )
                ],
            )
            mid += 1
    await set_weekly_lookback_weeks(bot, 2)
    assert await weekly_lookback_weeks(bot) == 2

    result = await run_weekly(bot)

    assert not result.aborted
    assert result.scraped == 4
    start = boundary.subtract(days=14)
    assert result.week_label == period_window_key(start, boundary)
    content = rest.created[0].content or ""
    assert period_label(start, boundary) in content
    assert "4 image(s)" in content
    assert result.poll_id is not None
    poll_row = await poll_db.get_poll(bot.db, result.poll_id)
    assert poll_row is not None
    assert poll_row.title == POLL_TITLE.format(
        label=period_poll_label(start, boundary)
    )
    assert poll_row.description == (
        "Which image best represents the last 2 weeks?"
    )


async def test_once_weeks_is_one_shot_for_the_next_automatic_fire(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """An armed 2-week catch-up applies once, then weekly reverts to 1."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    bot.config = dataclasses.replace(bot.config, guild_kind="production")
    boundary = utils.week_start(pendulum.now("UTC"))
    rest = rest_of(bot)
    mid = 1
    for weeks_ago, count in ((1, 2), (2, 2)):
        inside = boundary.subtract(days=7 * weeks_ago)
        for i in range(count):
            rest.messages[(SCRAPE_CHANNEL_PROD, mid)] = FakeMessage(
                id=mid,
                channel_id=SCRAPE_CHANNEL_PROD,
                created_at=inside.add(hours=12 + i),
                attachments=[
                    FakeAttachment(
                        id=mid,
                        filename=f"n{mid}.png",
                        url=f"https://example.com/n{mid}.png",
                    )
                ],
            )
            mid += 1
    await set_weekly_lookback_weeks(bot, 1)
    await set_once_weekly_lookback_weeks(bot, 2)
    assert await once_weekly_lookback_weeks(bot) == 2

    await on_board_weekly_due(bot, {})

    assert await once_weekly_lookback_weeks(bot) is None
    two_week_start = boundary.subtract(days=14)
    assert await bot.settings.get(DONE_KEY) == period_window_key(
        two_week_start, boundary
    )
    assert await bot.db.fetchval("SELECT COUNT(*) FROM poll_item") == 4

    # the following fire uses the persistent single-week default again
    await on_board_weekly_due(bot, {})
    assert await bot.settings.get(DONE_KEY) == period_window_key(
        boundary.subtract(days=7), boundary
    )


async def test_run_weekly_aborts_when_already_running(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """A manual run cannot stack on an in-flight run (no double ping)."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=2)

    async with weekly._run_lock(bot):
        result = await run_weekly(bot, force=True)

    assert result.aborted
    assert "already running" in result.reason
    assert rest_of(bot).created == []
    assert await bot.db.fetchval("SELECT COUNT(*) FROM poll") == 0


async def test_force_rerun_supersedes_pending_close_task(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """Only one close task exists; a force rerun replaces the old poll's."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=2)

    first = await run_weekly(bot)
    second = await run_weekly(bot, force=True)

    assert first.poll_id != second.poll_id
    tasks = await bot.scheduler.get(CLOSE_TAG)
    assert len(tasks) == 1
    assert tasks[0].payload["pid"] == second.poll_id


async def test_board_weekly_close_deleted_poll_posts_nothing(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """A poll row deleted after posting must not leave a ghost close ping."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=2)
    result = await run_weekly(bot)
    assert result.poll_id is not None
    tasks = await bot.scheduler.get(CLOSE_TAG)
    assert len(tasks) == 1
    await bot.db.execute("DELETE FROM poll WHERE id = ?", result.poll_id)
    rest = rest_of(bot)
    rest.created.clear()

    await on_board_weekly_close(bot, tasks[0].payload)

    assert rest.created == []
    assert rest.guild_edits == []


async def test_board_weekly_close_deleted_poll_message_posts_nothing(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """Deleting the poll message in Discord cancels its pending close."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    _seed_week(bot, channel_id=SCRAPE_CHANNEL_DEV, week=0, count=2)
    result = await run_weekly(bot)
    assert result.poll_id is not None
    poll_row = await poll_db.get_poll(bot.db, result.poll_id)
    assert poll_row is not None and poll_row.mid is not None
    tasks = await bot.scheduler.get(CLOSE_TAG)
    rest = rest_of(bot)
    rest.messages.pop((POST_CHANNEL_DEV, poll_row.mid))
    rest.created.clear()

    await on_board_weekly_close(bot, tasks[0].payload)

    assert rest.created == []
    assert rest.guild_edits == []
    closed = await poll_db.get_poll(bot.db, result.poll_id)
    assert closed is not None and closed.open == 0


async def test_disable_drops_schedule_and_handler_skips(
    seeded_bot: CazzuBot, monkeypatch
) -> None:
    """Disabling removes the pending row; the due handler neither runs nor
    re-arms. Enabling arms the next Sunday occurrence again."""
    monkeypatch.setattr(weekly, "_download_url", _fake_download_url)
    bot = seeded_bot
    await bot.scheduler.arm("board_weekly", CADENCE)

    await set_weekly_enabled(bot, False)

    assert await bot.scheduler.get("board_weekly") == []
    await on_board_weekly_due(bot, {})
    assert rest_of(bot).created == []
    assert await bot.scheduler.get("board_weekly") == []

    await set_weekly_enabled(bot, True)
    rows = await bot.scheduler.get("board_weekly")
    assert len(rows) == 1
    assert rows[0].run_at > pendulum.now("UTC")


async def test_board_on_load_respects_disabled_setting(
    bot: CazzuBot,
) -> None:
    """A disabled flow drops any leftover row instead of arming at boot."""
    await bot.settings.set(ENABLED_KEY, False)
    await bot.scheduler.add(
        "board_weekly", pendulum.now("UTC").add(days=2)
    )

    await BoardPlugin().on_load(bot)

    assert await bot.scheduler.get("board_weekly") == []
