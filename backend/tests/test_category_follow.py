"""The topic follows the game the streamer puts on the stream. A live chat showed why: Kick said the stream had become "pop'n music Lively" while
the topic was still "GTA VI" from days before, so the bot kept talking about GTA VI's characters and news over a music game."""
from __future__ import annotations

import pytest

from app.chat.context import SessionContext
from app.config import Settings
from app.knowledge.topic import TopicBriefing, same_game
from app.platforms.kick.api import KickApi
from tests.test_streams import make_rig


# ---------------------------------------------------------------------------- is it the same game?
@pytest.mark.parametrize("a,b", [
    ("GTA VI", "GTA 6"), ("GTA VI", "Grand Theft Auto VI (GTA)"), ("Grand Theft Auto VI", "grand theft auto vi"), ("Bigg Boss 20", "Bigg Boss"),
    ("Minecraft", "Minecraft: Java Edition"),
])
def test_names_of_the_same_game_match(a, b):
    assert same_game(a, b)


@pytest.mark.parametrize("a,b", [
    ("GTA VI", "pop'n music Lively"), ("GTA VI", "Just Chatting"), ("Minecraft", "Terraria"), ("GTA V", "GTA VI"), ("", "GTA VI"),
])
def test_other_games_do_not_match(a, b):
    assert not same_game(a, b)


# ---------------------------------------------------------------------------- Kick's answer
def test_kicks_channel_row_carries_the_category_and_survives_its_absence():
    row = KickApi._channel_row({"slug": "x", "broadcaster_user_id": 1, "stream_title": "Radio pop", "stream": {"is_live": True, "viewer_count": 4},
                                "category": {"id": 5, "name": " pop'n   music Lively "}})
    assert row["category"] == "pop'n music Lively" and row["title"] == "Radio pop" and row["is_live"] is True
    assert KickApi._channel_row({"slug": "x", "broadcaster_user_id": 1})["category"] == ""
    assert KickApi._channel_row({"slug": "x", "broadcaster_user_id": 1, "category": "oops"})["category"] == ""  # not an object: ignored


# ---------------------------------------------------------------------------- the topic
def topic_for(game="GTA VI", hint="GTA 6", **kw):
    s = Settings(**kw)
    s.current_game, s.topic_search_hint = game, hint
    ctx = SessionContext("S", game)
    topic = TopicBriefing(s, ctx)
    topic.focus_id = "kick-own"
    return topic, s, ctx


async def test_the_first_sighting_only_shows_the_difference_and_a_change_switches_the_topic():
    topic, s, ctx = topic_for()
    assert await topic.category_seen("kick-own", "pop'n music Lively", None) is False  # the topic may have been set by hand for a reason
    snap = topic.snapshot()
    assert s.current_game == "GTA VI" and snap["category"] == "pop'n music Lively" and snap["category_differs"] is True
    assert await topic.category_seen("kick-own", "pop'n music Lively", "pop'n music Lively") is False
    assert await topic.category_seen("kick-own", "pop'n music Lively", "GTA VI") is True  # the streamer moved to another game: follow
    assert (s.current_game, s.topic_search_hint, ctx.game) == ("pop'n music Lively", "", "pop'n music Lively")  # the old search words are gone too
    assert topic.snapshot()["category_differs"] is False


async def test_the_same_game_under_another_name_and_a_missing_category_are_not_changes():
    topic, s, _ = topic_for()
    assert await topic.category_seen("kick-own", "Grand Theft Auto VI (GTA)", "GTA VI") is False and s.current_game == "GTA VI"
    assert topic.snapshot()["category_differs"] is False  # the long name is the same game: no warning either
    assert await topic.category_seen("kick-own", "   ", "GTA VI") is False


async def test_an_empty_topic_is_filled_in_from_the_category_at_once():
    topic, s, _ = topic_for(game="", hint="")
    assert await topic.category_seen("kick-own", "Just Chatting", None) is True and s.current_game == "Just Chatting"


async def test_a_stream_the_bot_is_not_in_and_a_switched_off_setting_change_nothing():
    topic, s, _ = topic_for()
    assert await topic.category_seen("kick-other", "Terraria", "Minecraft") is False and s.current_game == "GTA VI"
    assert "category" in topic.snapshot() and topic.categories["kick-other"] == "Terraria"  # remembered for when the bot goes there
    off, s2, _ = topic_for(topic_follow_category=False)
    assert await off.category_seen("kick-own", "Terraria", "Minecraft") is False and s2.current_game == "GTA VI"
    assert off.snapshot()["category_differs"] is True  # but the panel still says so


# ---------------------------------------------------------------------------- the director
async def test_the_director_reports_the_game_when_first_seen_and_when_it_changes_and_survives_a_failing_handler():
    rig = await make_rig(youtube=False)
    rig.kick.categories = {"defaultchan": "GTA VI"}
    seen: list[tuple] = []

    async def on_category(target_id, category, previous):
        seen.append((target_id, category, previous))

    rig.director.on_category = on_category
    await rig.director.tick()
    await rig.director.tick()
    assert seen == [("kick-own", "GTA VI", None)]  # once, not every minute
    rig.kick.categories["defaultchan"] = "pop'n music Lively"
    await rig.director.tick()
    assert seen[-1] == ("kick-own", "pop'n music Lively", "GTA VI") and len(seen) == 2
    rig.kick.categories["defaultchan"] = ""  # Kick says nothing this time: nothing changes
    await rig.director.tick()
    assert len(seen) == 2
    target = next(t for t in rig.director.snapshot()["targets"] if t["id"] == "kick-own")
    assert target["category"] == "pop'n music Lively"

    async def broken(target_id, category, previous):
        raise RuntimeError("boom")

    rig.director.on_category = broken
    rig.kick.categories["defaultchan"] = "Terraria"
    await rig.director.tick()  # must not raise
    assert rig.director.snapshot()["focus"]["id"] == "kick-own"


async def test_a_stream_that_is_not_live_reports_no_category():
    rig = await make_rig(youtube=False)
    rig.kick.categories = {"defaultchan": "GTA VI"}
    rig.kick.channels["defaultchan"] = False
    seen: list[tuple] = []

    async def on_category(target_id, category, previous):
        seen.append(category)

    rig.director.on_category = on_category
    await rig.director.tick()
    assert seen == []  # the category of a stream that is not on says nothing about now
