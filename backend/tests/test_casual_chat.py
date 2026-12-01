"""GUY sounds like a viewer, not a presenter, and stops repeating itself. Every case here comes from a real live chat of ~190 replies: nearly every
line began "Arre yaar, dekho!" or "Bhai,", said the streamer's full handle, ended "what do you think?" or "Let's discuss!", praised in stock
phrases, kept returning to the same character and the same news item, said "(voice)", and once repeated a headline about a sex scene."""
from __future__ import annotations

import random

from app.ai.prompt_manager import HINGLISH_RULE, SAFETY_PREAMBLE, PromptManager
from app.chat.angles import COOLDOWN_S, AnglePicker, same_topic
from app.chat.context import SessionContext
from app.chat.lexicon import build_lexicon
from app.chat.models import Category, ChatMessage, Platform
from app.chat.output_guard import clean_reply, opening_words
from app.chat.sensitive import is_sensitive
from app.config import Settings
from app.personalities.defaults import default_personality_rows
from app.personalities.manager import PersonalityProfile

LEX = build_lexicon()


def guard(text, recent=(), **kw):
    return clean_reply(text, lexicon=LEX, recent=list(recent), **kw)


# ---------------------------------------------------------------------------- stock phrases
def test_stock_phrases_are_cut_out_and_a_message_made_only_of_them_is_refused():
    assert guard("That truck is flying. Great question, what is the plan now?").text == "That truck is flying."
    assert guard("lol that truck is flying. Let's discuss this!").text == "lol that truck is flying."
    assert guard("Great question! Let's discuss this together!").reason == "formal"  # nothing real left: the model is asked again
    assert guard("That’s fantastic to hear, mate! Seriously amazing!").reason == "formal"  # a curly apostrophe is the same phrase
    assert guard("that truck is flying lol").text == "that truck is flying lol"  # a plain message is untouched


# ---------------------------------------------------------------------------- the same opening
def test_an_opening_filler_is_dropped_when_the_last_two_messages_started_with_one_and_kept_otherwise():
    recent = ["Arre yaar, dekho Lucia ki speed!", "Bhai, ye truck kitna fast hai honestly"]
    assert guard("Wow, that chase is wild right now", recent).text == "That chase is wild right now"
    assert guard("Wow, that chase is wild right now", ["the truck is fast", "that chase is wild"]).text == "Wow, that chase is wild right now"
    assert guard("Wow, hmm ok", recent).text == "Wow, hmm ok"  # dropping it would leave almost nothing: kept


def test_an_unprompted_message_that_opens_like_one_of_the_last_two_is_refused_but_a_reply_may_reuse_a_word():
    recent = ["Lucia is flying down the highway tonight", "the soundtrack hit number one on billboard"]
    assert guard("Lucia would never stop for a red light", recent, strict_repeat=True).reason == "repeat"
    assert guard("Lucia would never stop for a red light", recent).text  # a reply to a viewer is not held to this
    assert guard("Common words open anything: the bike looks fun", recent, strict_repeat=True).text


def test_an_unprompted_message_about_the_same_things_as_a_recent_one_is_refused_in_other_words():
    recent = ["Lucia speed record yellow pickup truck highway"]
    same = "That yellow truck on the highway, Lucia is chasing a speed record"
    assert guard(same, recent, strict_repeat=True).reason == "repeat"
    assert guard(same, recent).text  # not for a viewer's reply
    assert guard("Nobody is driving the boat, the harbour looks empty", recent, strict_repeat=True).text


def test_opening_words_lists_what_the_bot_has_been_starting_with_newest_first():
    assert opening_words(["Arre yaar, dekho", "Bhai, ye", "Arre waah", "The truck", "Wow that"]) == ["wow", "arre", "bhai"]


# ---------------------------------------------------------------------------- the closing question and the streamer's handle
def test_not_every_message_ends_with_a_question():
    question = ["what do you think?", "which car would you take?"]
    assert guard("That truck is flying. What would you do now?", question).text == "That truck is flying."
    assert guard("That truck is flying. What would you do now?", ["nice", "which car would you take?"]).text.endswith("now?")
    assert guard("What would you do now?", question).text == "What would you do now?"  # it is the whole message: kept


def test_the_streamers_name_is_not_said_in_every_message_and_the_voice_label_never_is():
    recent = ["that was close StealthModeGG", "ok then"]
    assert guard("Wow, StealthModeGG, that was close", recent, streamer="StealthModeGG").text == "Wow, that was close"
    assert guard("Wow, StealthModeGG, that was close", ["nice", "ok"], streamer="StealthModeGG").text == "Wow, StealthModeGG, that was close"
    assert guard("Mast StealthModeGG (voice)! chat, aap sab kya sochte ho").text == "Mast StealthModeGG! chat, aap sab kya sochte ho"


# ---------------------------------------------------------------------------- what is not said in a public chat
def test_sex_self_harm_and_atrocity_are_never_brought_up_or_said():
    assert is_sensitive("The Wildest Sex Scene In GTA 6 Isn’t Between Jason And Lucia")
    assert is_sensitive("a story about suicide") and is_sensitive("NSFW mod released") and not is_sensitive("Essex police found the bike")
    assert not is_sensitive("The soundtrack topped the Billboard 200") and not is_sensitive("he stole a car and shot the guard")  # game violence is fine
    assert guard("Yaar, dekho, GTA 6 mein ek wild sex scene hai!").reason == "sensitive"


def test_a_sensitive_headline_is_never_offered_as_an_angle_or_shown_in_the_context():
    ctx = SessionContext("S", "GTA VI")
    ctx.topic_headlines = ["The Wildest Sex Scene In GTA 6 Isn’t Between Jason And Lucia", "Grand Theft Auto VI Now Available"]
    ctx.buzz = ["Mastodon: this nsfw mod is everywhere", "Reddit: the soundtrack is number one"]
    angles = [a for _, a, _ in AnglePicker().candidates(ctx)]
    assert not any("Sex" in a or "nsfw" in a for a in angles) and any("Now Available" in a for a in angles)
    shown = ctx.render(2000)
    assert "Sex Scene" not in shown and "nsfw" not in shown and "Now Available" in shown and "soundtrack is number one" in shown


# ---------------------------------------------------------------------------- not the same topic again
class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def test_the_same_news_in_other_words_is_not_brought_up_again_within_the_cooldown():
    clock = Clock()
    picker = AnglePicker(random.Random(1), clock=clock)
    ctx = SessionContext("S", "GTA VI")
    ctx.buzz = ["Reddit: the GTA VI soundtrack is number one on the Billboard 200 chart"]
    assert picker.pick(ctx, prefer="buzz")
    ctx.buzz = ["Mastodon: GTA VI soundtrack tops Billboard 200 chart, first for a video game"]  # the same thing, a different post
    assert picker.pick(ctx, prefer="buzz") is None
    ctx.buzz = ["Reddit: someone found a hidden room under the airport"]  # something else is fine
    assert picker.pick(ctx, prefer="buzz")
    clock.t += COOLDOWN_S["buzz"] + 1
    ctx.buzz = ["Mastodon: GTA VI soundtrack tops Billboard 200 chart, first for a video game"]
    assert picker.pick(ctx, prefer="buzz")  # after a while it may come up again


def test_a_picture_described_in_new_words_is_the_same_scene_and_a_new_scene_is_not():
    clock = Clock()
    picker = AnglePicker(random.Random(1), clock=clock)
    ctx = SessionContext("S", "GTA VI")
    ctx.screen_note = "Lucia drives a yellow pickup truck fast along a highway at sunset."
    assert picker.pick(ctx, prefer="screen")
    ctx.screen_note = "A yellow pickup truck races along the highway while Lucia drives at sunset."
    assert picker.pick(ctx) is None  # nothing else to say either
    ctx.screen_note = "Jason stands in a dark warehouse holding a shotgun."
    assert "dark warehouse" in picker.pick(ctx, prefer="screen")
    assert same_topic("Lucia drives a yellow truck", "a yellow truck, driven by Lucia") and not same_topic("a boat race", "a bank robbery")


def test_different_kinds_of_angle_do_not_block_each_other():
    ctx = SessionContext("S", "GTA VI")
    ctx.screen_note = "Lucia drives a yellow truck on the highway."
    ctx.buzz = ["Reddit: Lucia drives a yellow truck on the highway, clip going viral"]
    picker = AnglePicker(random.Random(2))
    got = {picker.pick(ctx), picker.pick(ctx)}
    assert len(got) == 2 and None not in got


# ---------------------------------------------------------------------------- the prompt
def test_the_prompt_asks_for_a_viewers_register_and_gives_no_sentences_to_copy():
    for rule in ("Sound like a regular viewer", "Never use stock phrases", "Ask a question in at most one message out of three", "Rarely say the streamer's name",
                 "Never say where something came from"):
        assert rule in SAFETY_PREAMBLE
    assert "Arre yaar, kya scene hai" not in HINGLISH_RULE and "Mast hai bhai" not in HINGLISH_RULE  # the model copied these into half of a live chat
    assert "NEVER use Devanagari" in HINGLISH_RULE and "no swearing" in HINGLISH_RULE  # the safety parts stay


def test_the_prompt_lists_the_last_six_messages_and_the_words_they_started_with(tmp_path):
    pm = PromptManager(Settings(state_dir=tmp_path))
    profile = PersonalityProfile.from_row(default_personality_rows()[4])
    text = pm.build(profile=profile, category=Category.PROACTIVE_QUIET, username=None, message=None, context_text="c", game="GTA VI",
                    avoid=["lucia is fast"], avoid_openers=["arre", "bhai"])[1]["content"]
    assert "- lucia is fast" in text and "started with: arre, bhai. Start with something else." in text
    assert "<viewer" not in text
    voice = pm.build(profile=profile, category=Category.QUESTION, username="Boss (voice)", message="kya scene hai", context_text="c", game="x", avoid=[])[1]["content"]
    assert '<viewer name="Boss">' in voice  # the label is not a name


def test_an_unprompted_message_is_written_from_one_angle_and_not_from_the_whole_background():
    ctx = SessionContext("S", "GTA VI")
    ctx.topic_notes = "Grand Theft Auto VI is a 2026 game with Lucia and Jason."
    ctx.topic_headlines = ["Grand Theft Auto VI Now Available"]
    ctx.buzz = ["Reddit: the soundtrack is number one"]
    ctx.screen_note = "A yellow truck on a highway."
    ctx.add_chat("rahul", "kaun jeetega?")
    full = ctx.render(2000)
    focused = ctx.render(2000, focused=True)
    assert "Lucia" in full and "Now Available" in full and "yellow truck" in full
    assert "Lucia" not in focused and "Now Available" not in focused and "yellow truck" not in focused and "soundtrack" not in focused
    assert "rahul: kaun jeetega?" in focused and "Streamer: S" in focused  # who is talking and what chat said stay


# ---------------------------------------------------------------------------- end to end, with a scripted model
async def test_a_stiff_answer_is_asked_for_again_in_a_casual_register(make_app_client, fake_ollama):
    client, app = await make_app_client(reply_language="english")
    c = app.state.container
    answers = iter(["Great question! Let's discuss this together!", "lol that truck is flying"])
    fake_ollama.reply = lambda body: next(answers)
    result = await c.processor.submit(ChatMessage(platform=Platform.SIMULATOR, viewer_id="v", username="v", message="what do you think of the truck?"))
    assert result.reply == "lol that truck is flying" and result.source == "ai"
    assert "too formal" in fake_ollama.real_calls[-1]["messages"][-1]["content"]  # the second try was told exactly what was wrong


async def test_the_fallback_message_never_says_the_voice_label(make_app_client, fake_ollama):
    client, app = await make_app_client(reply_language="english")
    c = app.state.container
    fake_ollama.reply = "Arre yaar mast hai bhai!"  # refused in English mode every time: a prepared message is used
    result = await c.processor.submit(ChatMessage(platform=Platform.SIMULATOR, viewer_id="s", username="StealthModeGG (voice)", message="hello everyone, how is the stream"))
    assert result.source == "rule" and "(voice)" not in result.reply


# ---------------------------------------------------------------------------- not riffing on its own words
def test_an_unprompted_message_is_not_written_from_the_bots_own_last_lines():
    """With nobody else in chat the bot's own line "NEXT Episode banner!" came back as "that note keeps appearing", four times."""
    ctx = SessionContext("S", "pop'n music")
    ctx.add_chat("GUY", "NEXT Episode banner! you're killing it", is_bot=True)
    assert "NEXT Episode banner" in ctx.render(700)  # a reply to a viewer still sees the conversation
    focused = ctx.render(700, focused=True)
    assert "NEXT Episode" not in focused and "Recent chat" not in focused
    ctx.add_chat("rahul", "kaun jeetega?")
    both = ctx.render(700, focused=True)
    assert "rahul: kaun jeetega?" in both and "NEXT Episode" not in both


def test_two_shared_words_in_a_short_unprompted_message_are_the_same_topic_but_one_common_word_is_not():
    recent = ["Wait, did anyone notice how that note keeps appearing?"]
    assert guard("That note keeps popping up, seriously? You okay?", recent, strict_repeat=True).reason == "repeat"
    assert guard("That note keeps popping up, seriously? You okay?", recent).text  # a reply to a viewer is not held to this
    assert guard("Nobody has touched the drums for ages, seriously?", ["That drum solo earlier was great"], strict_repeat=True).text  # one word: fine


def test_a_screen_angle_carries_what_it_showed_a_little_earlier_so_the_message_can_be_about_the_change():
    ctx = SessionContext("S", "pop'n music")
    ctx.screen_note = "A boss fight starts with a huge red monster."
    ctx.screen_previous = "A quiet shop menu with items on shelves."
    picker = AnglePicker(random.Random(1))
    text = picker.pick(ctx, prefer="screen")
    assert text.startswith("On screen right now: A boss fight") and "A little earlier: A quiet shop menu" in text
    ctx2 = SessionContext("S", "x")
    ctx2.screen_note = "A boss fight starts."
    assert AnglePicker().pick(ctx2, prefer="screen") == "On screen right now: A boss fight starts."  # no earlier picture: nothing added


def test_while_the_eyes_work_the_picture_dominates_and_the_topic_is_a_rare_fallback():
    """A stream filed under a music game that was really a news show kept getting messages about the music game's characters."""
    def mix(screen_note):
        counts = {"screen": 0, "buzz": 0, "headline": 0, "about": 0, "notes": 0}
        for seed in range(400):
            ctx = SessionContext("S", "pop'n music")
            ctx.screen_note = screen_note
            ctx.buzz = ["Reddit: new song pack leaked"]
            ctx.topic_headlines = ["Pastel-kun birthday event announced"]
            ctx.topic_notes = "Pop'n music is a rhythm game series."
            ctx.memory_note = "chat liked the last song"
            picked = AnglePicker(random.Random(seed)).pick(ctx)
            for kind, prefix in (("screen", "On screen"), ("buzz", "People online"), ("headline", "In the news"), ("about", "About"), ("notes", "What has been")):
                counts[kind] += picked.startswith(prefix)
        return counts

    seeing = mix("A presenter stands in front of a map of India.")
    blind = mix("")
    assert seeing["screen"] > 0.8 * 400 and seeing["screen"] > 10 * max(seeing["buzz"], seeing["headline"], seeing["about"], seeing["notes"])  # measured: 85%, 14x
    assert blind["screen"] == 0 and min(blind["buzz"], blind["headline"], blind["about"], blind["notes"]) > 40  # without eyes, the topic angles are as before
    assert sum(seeing[k] for k in ("buzz", "headline", "about", "notes")) > 0  # still possible, just rare: a scene that was already talked about does not repeat
