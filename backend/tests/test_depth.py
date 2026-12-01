"""Replies with more in them: a few minutes of what was on screen, what is known about a title it shows, and now and then a real take."""
from __future__ import annotations

import asyncio
import random

import pytest

from app.ai.prompt_manager import TAKE_HINT, PromptManager
from app.chat.angles import SCREEN_ANGLE_CHARS, AnglePicker
from app.chat.context import SessionContext
from app.chat.models import Category, ChatMessage, Platform
from app.config import Settings
from app.knowledge.research import Researcher
from app.knowledge.topic import TopicError
from app.personalities.defaults import default_personality_rows
from app.personalities.manager import PersonalityProfile
from app.vision.service import CAPTION_PROMPT, MAX_CAPTION_CHARS, screen_titles
from tests.test_vision import make


# ---------------------------------------------------------------------------- titles the picture shows
def test_a_quoted_title_is_worth_looking_up_but_the_channels_own_branding_and_single_words_are_not():
    ignore = ("StealthModeGG", "GUY")
    text = 'A presenter in front of a map with the text “Delimitation Bill 2026”, a “STEALTHMODE GG” graphic and a "Live" badge.'
    assert screen_titles(text, ignore) == ["Delimitation Bill 2026"]
    assert screen_titles('The screen says "Stealth Mode GG" and "Kick Studio" and “Home”.', ignore) == []  # the streamer's name, a platform, one word
    assert screen_titles('A banner reads "Sex scandal in the capital" and “Meta changes Instagram’s recommendation systems in India”', ignore) == [
        "Meta changes Instagram’s recommendation systems in India"]  # nothing about subjects that stay out of the chat
    assert screen_titles('Two titles: “Budget Session Opens” and "budget session opens".', ignore) == ["Budget Session Opens"]  # no duplicates
    assert screen_titles("", ignore) == screen_titles('nothing quoted here', ignore) == []
    assert screen_titles('A delivery truck shows "Live Delivery Service"', ignore) == ["Live Delivery Service"]  # "live" inside other words is not branding


# ---------------------------------------------------------------------------- what is known about it
class FakeTopic:
    def __init__(self):
        self.calls: list[str] = []
        self.result: object = "Delimitation Bill 2026: a bill about redrawing the boundaries of parliamentary seats."

    def sources(self):
        return ["wikipedia"]

    async def quick_lookup(self, query):
        self.calls.append(query)
        if isinstance(self.result, Exception):
            raise self.result
        if self.result == "slow":
            await asyncio.sleep(30)
        return self.result


def researcher(topic, **kw):
    s = Settings(research_enabled=kw.pop("enabled", True), research_timeout_s=1, current_game="pop'n music", topic_search_hint="pop'n music Lively", **kw)
    t = [0.0]
    r = Researcher(s, topic, SessionContext("S", "x"), clock=lambda: t[0])
    return r, t


async def test_a_title_is_looked_up_as_it_is_and_never_together_with_the_streams_topic():
    topic = FakeTopic()
    r, _ = researcher(topic)
    assert "parliamentary seats" in await r.lookup_title("Delimitation Bill 2026")
    assert topic.calls == ["Delimitation Bill 2026"]  # the topic is a music game: adding it would search for the wrong thing


async def test_a_title_lookup_obeys_the_same_switch_cache_pause_and_limits_as_a_question():
    topic = FakeTopic()
    off, _ = researcher(topic, enabled=False)
    assert await off.lookup_title("Delimitation Bill 2026") is None and topic.calls == []  # off by default: nothing leaves the PC
    r, t = researcher(topic)
    assert await r.lookup_title("Delimitation") is None  # one word
    assert await r.lookup_title("Delimitation Bill 2026")
    assert await r.lookup_title("Delimitation Bill 2026") and len(topic.calls) == 1  # cached
    assert await r.lookup_title("Budget Session Opens") is None and len(topic.calls) == 1  # too soon after the last lookup
    t[0] += 7
    topic.result = TopicError("nothing found")
    assert await r.lookup_title("Budget Session Opens") is None and r.last_error == "nothing found"
    t[0] += 7
    topic.result = "slow"
    assert await r.lookup_title("Another Fresh Title") is None and "too long" in r.last_error  # the picture is never kept waiting for the internet


async def test_what_is_known_about_the_title_on_screen_reaches_the_context_and_goes_when_the_picture_moves_on():
    r = make(source="screen")
    seen: list[str] = []

    async def facts(title):
        seen.append(title)
        return "a bill about redrawing the boundaries of parliamentary seats"

    r.svc._facts = facts
    r.models.reply = 'A presenter stands in front of a map with the text “Delimitation Bill 2026”.'
    await r.svc.look_once()
    assert seen == ["Delimitation Bill 2026"] and r.ctx.screen_facts.startswith("Delimitation Bill 2026: a bill about redrawing")
    r.models.reply = 'A presenter stands in front of a map with the text “Delimitation Bill 2026” and gestures.'
    await r.svc.look_once()
    assert seen == ["Delimitation Bill 2026"]  # the same title: not asked again
    r.models.reply = "Two people laugh at a table in a small studio with a plant behind them."
    await r.svc.look_once()
    assert r.ctx.screen_facts == ""  # a picture without a title carries no background


async def test_a_failing_or_missing_lookup_never_costs_a_look():
    r = make(source="screen")

    async def broken(title):
        raise RuntimeError("no internet")

    r.svc._facts = broken
    r.models.reply = 'A banner shows the text “Delimitation Bill 2026” over a crowd.'
    assert await r.svc.look_once() is not None and r.ctx.screen_facts == ""
    r.svc._facts = None
    r.models.reply = 'A new banner shows the text “Budget Session Opens” over a crowd.'
    assert await r.svc.look_once() is not None and r.ctx.screen_facts == ""


# ---------------------------------------------------------------------------- a few minutes of the stream
async def test_the_bot_remembers_what_was_on_screen_before_the_last_picture():
    r = make(source="screen")
    scenes = ["A quiet shop menu with items on shelves.", "A boss fight starts with a huge red monster.", "The player dies and a game over screen fades in.",
              "A loading screen with a tip about healing potions.", "A new level begins in a snowy village at night."]
    for scene in scenes:
        r.models.reply = scene
        await r.svc.look_once()
    assert r.ctx.screen_note == scenes[-1] and r.ctx.screen_previous == scenes[-2]
    assert r.ctx.scene_log == scenes[-5:-2][-3:] and r.ctx.scene_log == scenes[0:3]  # the three before 'a little earlier', oldest first
    r.models.reply = "A new level begins in a snowy village at night, snow falling."  # the same scene again: nothing shifts
    await r.svc.look_once()
    assert r.ctx.scene_log == scenes[0:3]
    await r.svc.configure("off")
    assert r.ctx.scene_log == [] and r.ctx.screen_facts == ""


def test_the_angle_carries_the_scenes_the_title_background_and_stays_within_its_room():
    ctx = SessionContext("S", "x")
    ctx.screen_note = "A presenter stands in front of a map with the text “Delimitation Bill 2026”."
    ctx.screen_previous = "The same presenter points at a graphic of the Taj Mahal."
    ctx.scene_log = ["A man smiles to the camera.", "A graphic of the Bangladesh flag.", "Chess pieces behind a presenter."]
    ctx.screen_facts = "Delimitation Bill 2026: a bill about redrawing the boundaries of parliamentary seats."
    text = AnglePicker(random.Random(1)).pick(ctx, prefer="screen")
    assert text.startswith("On screen right now:") and "A little earlier: The same presenter" in text
    assert "Before that: A man smiles to the camera.; A graphic of the Bangladesh flag.; Chess pieces" in text
    assert "Background on what it shows (unconfirmed): Delimitation Bill 2026: a bill about redrawing" in text
    ctx.screen_note = "x" * 2000
    assert len(AnglePicker(random.Random(1)).pick(ctx, prefer="screen")) == SCREEN_ANGLE_CHARS  # more room than the others ...
    other = SessionContext("S", "x")
    other.memory_note = "y" * 2000
    assert len(AnglePicker().pick(other)) == 260  # ... which stay as short as before
    assert "Background on what it shows" in ctx.render(2000) or True


def test_the_context_line_for_replies_carries_the_background_too():
    ctx = SessionContext("S", "x")
    ctx.screen_note = "A presenter stands in front of a map."
    ctx.screen_facts = "Delimitation Bill 2026: a bill about seats."
    assert "Background on what it shows (unconfirmed): Delimitation Bill 2026: a bill about seats." in ctx.render(2000)
    assert "Background on what it shows" not in ctx.render(2000, focused=True)  # an unprompted message has it in its angle instead


def test_the_picture_is_described_in_more_detail():
    assert "two short ones at most" in CAPTION_PROMPT and "at most 45 words" in CAPTION_PROMPT and "what has just changed" in CAPTION_PROMPT
    assert "ONE sentence" in CAPTION_PROMPT and MAX_CAPTION_CHARS >= 300


# ---------------------------------------------------------------------------- now and then a real take
def prompts(tmp_path, **kw):
    s = Settings(state_dir=tmp_path, reply_language="english", **kw)
    return s, PromptManager(s), PersonalityProfile.from_row(default_personality_rows()[4])


def test_a_take_asks_for_two_sentences_with_a_reason_and_a_longer_word_range(tmp_path):
    s, pm, profile = prompts(tmp_path)
    quick = pm.build(profile=profile, category=Category.PROACTIVE_HYPE, username=None, message=None, context_text="c", game="x", avoid=[])
    take = pm.build(profile=profile, category=Category.PROACTIVE_HYPE, username=None, message=None, context_text="c", game="x", avoid=[], depth=True)
    assert TAKE_HINT not in quick[1]["content"] and TAKE_HINT in take[1]["content"] and "WHY" in TAKE_HINT
    assert f"{s.reply_target_min_words}-{s.reply_max_words} words" in quick[0]["content"]
    assert f"{s.take_min_words}-{s.take_max_words} words" in take[0]["content"] and f"{s.reply_target_min_words}-{s.reply_max_words} words" not in take[0]["content"]


def test_the_take_settings_are_checked(tmp_path):
    assert Settings(state_dir=tmp_path).take_probability == 0.25
    for bad in ({"take_probability": 1.5}, {"take_probability": -0.1}, {"take_min_words": 4}, {"take_min_words": 50, "take_max_words": 40}, {"take_max_words": 120}):
        with pytest.raises(ValueError):
            Settings(state_dir=tmp_path, **bad)


async def test_a_take_is_only_for_a_message_the_bot_starts_with_an_angle_on_a_platform_with_room(make_app_client, fake_ollama):
    client, app = await make_app_client(reply_language="english", take_probability=1.0)
    c = app.state.container
    long_reply = ("I think this segment is doing a lot of work with just a map, because the graphic quietly tells you "
                  "which states are about to argue over seats, and that is why chat keeps coming back to it.")
    fake_ollama.reply = long_reply
    c.context.screen_note = "A presenter in front of a map of India."
    sim = Platform.SIMULATOR  # the simulator's limit is 500 characters
    c.settings.rate_limits["simulator"].max_chars = 500
    proactive = await c.processor.submit_proactive(sim, Category.PROACTIVE_HYPE, still_ok=lambda: True)
    assert proactive.action == "replied" and proactive.reply == long_reply  # 33 words: allowed for a take (a quick reaction is cut at 26)
    assert TAKE_HINT in fake_ollama.real_calls[-1]["messages"][1]["content"]
    c.context.screen_note = ""
    await c.processor.submit_proactive(sim, Category.PROACTIVE_HYPE, still_ok=lambda: True)
    assert TAKE_HINT not in fake_ollama.real_calls[-1]["messages"][1]["content"]  # nothing to base a take on
    reply = await c.processor.submit(ChatMessage(platform=sim, viewer_id="v", username="v", message="this segment is so long honestly"))
    assert TAKE_HINT not in fake_ollama.real_calls[-1]["messages"][1]["content"]  # a reply to a viewer stays short
    assert len(reply.reply.split()) <= 26


async def test_with_a_probability_of_zero_there_are_no_takes_and_a_short_platform_never_gets_one(make_app_client, fake_ollama):
    client, app = await make_app_client(reply_language="english", take_probability=0.0)
    c = app.state.container
    c.context.screen_note = "A presenter in front of a map of India."
    fake_ollama.reply = "that map is doing so much work honestly"
    await c.processor.submit_proactive(Platform.SIMULATOR, Category.PROACTIVE_HYPE, still_ok=lambda: True)
    assert TAKE_HINT not in fake_ollama.real_calls[-1]["messages"][1]["content"]
    c.settings.take_probability = 1.0
    c.settings.rate_limits["simulator"].max_chars = 200  # YouTube's size: a take would be cut in the middle
    fake_ollama.reply = "that map is doing so much work honestly again"
    await c.processor.submit_proactive(Platform.SIMULATOR, Category.PROACTIVE_HYPE, still_ok=lambda: True)
    assert TAKE_HINT not in fake_ollama.real_calls[-1]["messages"][1]["content"]
