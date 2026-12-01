"""All five characters have a job, the screen is reacted to by more than one of them, and a reply is not pulled off the viewer's words."""
from __future__ import annotations

from app.chat.context import SessionContext
from app.chat.lexicon import build_lexicon
from app.chat.models import Category, ChatMessage, Platform
from app.chat.output_guard import clean_reply
from app.personalities.defaults import default_personality_rows
from app.personalities.manager import PersonalityManager, PersonalityProfile

LEX = build_lexicon()
NAMES = ["ChatBuddy", "HypeBot", "RoastBot", "QuizBot", "StreamBuddy"]
JOBS = [c for c in Category if c.value in ("greeting", "question", "gameplay_suggestion", "joke", "general", "proactive_quiet", "proactive_general",
                                          "proactive_quiz", "proactive_hype")]


def manager():
    return PersonalityManager(PersonalityProfile.from_row(r) for r in default_personality_rows())


def handlers(category):
    return {p.name for p in manager().all() if p.enabled and category.value in p.categories and p.frequency > 0}


def test_every_kind_of_message_has_a_character_and_every_character_has_a_job():
    for category in JOBS:
        assert handlers(category), f"nobody handles {category.value}"
    assert {name for c in JOBS for name in handlers(c)} == set(NAMES)
    assert [r["name"] for r in default_personality_rows()] == NAMES


def test_a_reaction_to_the_screen_can_come_from_three_different_voices():
    assert handlers(Category.PROACTIVE_HYPE) == {"HypeBot", "RoastBot", "StreamBuddy"}  # it used to be HypeBot alone: every reaction sounded the same
    seen = {manager().select(Category.PROACTIVE_HYPE).name for _ in range(200)}
    assert seen == {"HypeBot", "RoastBot", "StreamBuddy"}


# ---------------------------------------------------------------------------- a new tic is not allowed to replace the old one
def test_whatever_interjection_the_model_starts_with_is_dropped_when_it_repeats():
    """The model gave up "Arre" and "Bhai" and began every reply with "Yeh," copied from its own earlier line."""
    recent = ["Yeh, Lucia's driving is insane!", "Wait, did anyone notice that banner?"]
    assert clean_reply("Yeh, that stutter was wild", lexicon=LEX, recent=recent).text == "That stutter was wild"
    assert clean_reply("Honestly, that stutter was wild", lexicon=LEX, recent=["Honestly, nice one there", "ok"]).text == "That stutter was wild"
    assert clean_reply("Yeh, that stutter was wild", lexicon=LEX, recent=["that was close", "ok then"]).text == "Yeh, that stutter was wild"  # not repeated: kept
    assert clean_reply("Yeh, ok then", lexicon=LEX, recent=recent).text == "Yeh, ok then"  # only two words would be left: kept
    assert clean_reply("Lucia, that stutter was wild", lexicon=LEX, recent=["Lucia, hello there friend", "ok"]).text == "That stutter was wild"


# ---------------------------------------------------------------------------- news only for a question
def test_headlines_and_posts_are_background_for_a_question_and_not_for_an_everyday_reply():
    ctx = SessionContext("S", "pop'n music")
    ctx.topic_headlines = ["Pastel-kun's birthday event announced"]
    ctx.buzz = ["Reddit: new song pack leaked"]
    ctx.screen_note = "A rhythm game with falling notes."
    assert "birthday event" in ctx.render(2000) and "song pack" in ctx.render(2000)
    plain = ctx.render(2000, news=False)
    assert "birthday event" not in plain and "song pack" not in plain and "falling notes" in plain  # the picture stays


async def test_an_everyday_message_is_answered_without_the_news_and_a_question_gets_it(make_app_client, fake_ollama):
    client, app = await make_app_client(reply_language="english")
    c = app.state.container
    c.context.topic_headlines = ["Pastel-kun's birthday event announced"]
    fake_ollama.reply = "that song slaps for real"
    await c.processor.submit(ChatMessage(platform=Platform.SIMULATOR, viewer_id="a", username="a", message="this song is so good honestly"))
    assert "birthday event" not in fake_ollama.real_calls[-1]["messages"][1]["content"]
    fake_ollama.reply = "there is a birthday event announced"
    await c.processor.submit(ChatMessage(platform=Platform.SIMULATOR, viewer_id="b", username="b", message="what is the latest news about this game?"))
    assert "birthday event" in fake_ollama.real_calls[-1]["messages"][1]["content"]


def test_a_reply_made_of_one_word_and_an_emoji_is_not_sent_and_a_real_short_one_is():
    from app.config import Settings

    minimum = Settings().reply_min_words
    assert minimum == 4
    assert clean_reply("yeh, seriously? \U0001F92F", lexicon=LEX, recent=[], min_words=minimum).reason == "too_short"  # two words and an emoji
    assert clean_reply("ok \U0001F92F \U0001F525 yes", lexicon=LEX, recent=[], min_words=minimum).reason == "too_short"  # four tokens, two of them emoji: two words
    assert clean_reply("that was a clean play \U0001F389", lexicon=LEX, recent=[], min_words=minimum).text == "that was a clean play \U0001F389"
    assert clean_reply("hey rahul, welcome in!", lexicon=LEX, recent=[], min_words=minimum).text  # a short greeting still goes out
