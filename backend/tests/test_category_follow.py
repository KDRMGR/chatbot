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


# ---------------------------------------------------------------------------- a new game wipes what was learned about the old one
async def test_the_topic_tells_main_when_the_game_really_changes_and_not_when_it_is_only_renamed():
    topic, s, _ = topic_for(game="GTA VI", hint="")
    calls: list[int] = []
    topic.on_game_changed = lambda: calls.append(1)
    await topic.set_game("GTA 6")  # the same game under another name
    await topic.set_game("Grand Theft Auto VI (GTA)")
    assert calls == []
    await topic.set_game("Terraria")
    assert calls == [1]
    empty, _, _ = topic_for(game="", hint="")
    empty.on_game_changed = lambda: calls.append(2)
    await empty.set_game("Terraria")  # the first topic ever set: nothing to forget
    assert calls == [1]


async def test_another_game_drops_the_stream_notes_the_bots_old_lines_and_what_was_said_about_the_old_game(make_app_client):
    """A summary of the chat and the picture ("Lucia's fast driving, a speed record") kept bringing the old game back an hour after the stream changed."""
    client, app = await make_app_client()
    c = app.state.container
    c.topic.focus_id = "kick-own"
    c.learning.focus_id = "kick-own"
    c.learning.streams["kick-own"] = {"summary": "Lucia drives a yellow truck fast; chat talks about a speed record.", "updated": 0}
    c.context.memory_note = c.learning.streams["kick-own"]["summary"]
    c.context.add_chat("StealthModeGG", "hello chat")
    c.context.add_chat("GUY", "Lucia is fast", is_bot=True)
    c.generator._recent.add("kick", "Lucia is fast")
    c.social.items = [{"source": "Reddit", "text": "GTA VI soundtrack is number one"}]
    c.context.buzz = ["Reddit: GTA VI soundtrack is number one"]
    await client.post("/api/topic", json={"game": "GTA VI", "hint": ""})  # the first topic: nothing was learned about another game
    assert c.learning.streams["kick-own"]["summary"]
    await client.post("/api/topic", json={"game": "GTA 6", "hint": ""})  # renamed, same game: everything stays
    assert c.learning.streams["kick-own"]["summary"] and c.context.memory_note and c.context.buzz and c.generator._recent.all()
    out = await client.post("/api/topic", json={"game": "pop'n music Lively", "hint": ""})
    assert out.status_code == 200
    assert "kick-own" not in c.learning.streams and c.context.memory_note == ""  # the notes about the old game are gone
    assert c.generator._recent.all() == [] and c.context.buzz == []  # so is what was said about it
    assert not any(is_bot for _, _, is_bot in c.context._chat) and any(not is_bot for _, _, is_bot in c.context._chat)  # viewers' lines stay
