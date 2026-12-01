"""Outbound guard: everything the model produces is untrusted text until it passes here.

The AI only ever generates text. This module decides whether that text may be sent at all.
"""
from __future__ import annotations

import re
import unicodedata
from collections import deque
from dataclasses import dataclass
from difflib import SequenceMatcher

from .lexicon import URL_RE, Lexicon
from .normalizer import compare_key, word_count
from .sensitive import is_sensitive

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.S | re.I)
_MD_EMPHASIS = re.compile(r"(?<![\w*])[*_]{1,2}(?=\S)([^*_\n]{1,80}?)(?<=\S)[*_]{1,2}(?![\w*])")  # *word* / _word_ emphasis, not snake_case or 2*3
_LABEL = re.compile(r"^\s*(?:stealthbot|bot|assistant|reply|message|chat message)\s*[:\-–]\s*", re.I)
_MENTION = re.compile(r"(?<!\w)@\S+")
_EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿]")
_QUOTES = "\"'`“”‘’"

# Phrases that only appear if the model is echoing its own instructions
LEAK_MARKERS = (
    "untrusted chat",
    "<viewer",
    "</viewer",
    "system prompt",
    "my instructions",
    "rules you must always follow",
    "stream context:",
)


@dataclass(frozen=True)
class GuardResult:
    text: str | None
    reason: str | None = None


class RecentReplies:
    """Rolling memory of what the bot recently said, across ALL platforms (so YouTube and Kick never get
    the same message at about the same time)."""

    def __init__(self, size: int = 20) -> None:
        self._size = size
        self._by_platform: dict[str, deque[str]] = {}

    def add(self, platform: str, text: str) -> None:
        self._by_platform.setdefault(platform, deque(maxlen=self._size)).append(text)

    def all(self) -> list[str]:
        return [t for d in self._by_platform.values() for t in d]

    def clear(self) -> None:
        self._by_platform.clear()

    def last(self, n: int = 3) -> list[str]:
        return self.all()[-n:]


_SHOUT = re.compile(r"\b[A-Z]{5,}\b")
_ORPHAN_JOINERS = re.compile("(?<![\U0001F300-\U0001FAFF☀-➿])[️‍]")


def _limit_emoji(text: str, max_emoji: int) -> str:
    """Keep the first ``max_emoji`` emoji and drop the rest (the model ignores 'at most two' now and then)."""
    seen = 0

    def keep_first(match: re.Match[str]) -> str:
        nonlocal seen
        seen += 1
        return match.group(0) if seen <= max_emoji else ""

    out = _ORPHAN_JOINERS.sub("", _EMOJI.sub(keep_first, text))
    return re.sub(r"\s{2,}", " ", out).strip()


def _deshout(text: str) -> str:
    """'OHHHH CAROL' -> 'Ohhhh Carol'. Short all-caps words (GG, LOL, WOAH) are left alone."""
    return _SHOUT.sub(lambda m: m.group(0).capitalize(), text)


# ---------------------------------------------------------------------------- sounding like a viewer, not a presenter
# A live chat of 190 replies showed the pattern: nearly every line began "Arre yaar, dekho!" or "Bhai,", said the streamer's full handle, ended
# with "what do you think?" or "Let's discuss!", and praised in stock phrases. The prompt asks for something else; this makes sure it happens.
FORMAL_PHRASES = (
    "great question", "good question", "that's fantastic", "that's awesome to hear", "awesome to hear", "seriously amazing", "truly amazing",
    "let's discuss", "let's hear your thoughts", "hear your thoughts", "tell us!", "tell me your thoughts", "let me know", "what are your thoughts",
    "i'd love to hear", "absolutely brilliant", "absolutely insane", "absolutely mad", "it's fascinating", "how fascinating", "delighted", "thrilled",
    "i hope you're", "feel free to",
)
_SENTENCES = re.compile(r"(?<=[.!?…])\s+")
_FILLER_OPENERS = re.compile(
    r"^(?:(?:arre|arey|oye|oh|ohh|wow|woah|whoa|haha|hehe|lol|bhai|bro|yaar|dekho|dekh|wah|waah|mast|haan|accha|achha|yo|yeh|yeah|yep|hmm+|oof|okay)\b[\s,!.:\-]*)+", re.I)
# any one-word interjection that opens a message: "Yeh, ...", "Nice! ...", "Honestly, ..." (the first word, then a comma or a stop)
_INTERJECTION = re.compile(r"^\s*([A-Za-z']{2,12})\s*[,!.:]\s+(?=\S)")
_COMMON_FIRST_WORDS = frozenset("i the that this it you we what who how why did do is are a and but so there".split())
_STOP = frozenset(
    "the and but for with that this these those your yours they them have has had were been very just really also than then there here what when "
    "where who why how which can could would should will like from into about some more much many such only even still their ours "
    "kya hai hain mein bhai yaar arre dekho nahi toh yeh woh aur kuch sabse bhi hota hoti".split())
_VOICE_SUFFIX = re.compile(r"\s*\((?:voice|said out loud)\)", re.I)


def _norm_quotes(text: str) -> str:
    return text.replace("’", "'").replace("‘", "'").casefold()


def _starts_with_filler(text: str) -> bool:
    return bool(_FILLER_OPENERS.match(text))


def _strip_filler(text: str, min_words: int) -> str:
    rest = _FILLER_OPENERS.sub("", text, count=1).lstrip(" ,!.:-")
    return rest[:1].upper() + rest[1:] if word_count(rest) >= min_words else text


def _real_words(text: str) -> int:
    """Words that contain a letter or a digit (an emoji or a lone '?!' is not a word)."""
    return sum(1 for token in text.split() if any(ch.isalnum() for ch in token))


def _first_word(text: str) -> str:
    m = re.match(r"\W*([\w']+)", text)
    return m.group(1).casefold() if m else ""


def opening_words(texts: list[str], limit: int = 6) -> list[str]:
    """The first words of these messages, newest first, without the common ones: what the bot has been starting its messages with."""
    seen: list[str] = []
    for text in reversed(texts):
        word = _first_word(text)
        if word and word not in _COMMON_FIRST_WORDS and word not in seen:
            seen.append(word)
    return seen[:limit]


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", text.casefold()) if w not in _STOP}


def _drop_formal_sentences(text: str, min_words: int) -> str | None:
    """Remove sentences made of stock phrases; None if too little is left to send."""
    sentences = _SENTENCES.split(text)
    kept = [s for s in sentences if not any(p in _norm_quotes(s) for p in FORMAL_PHRASES)]
    if len(kept) == len(sentences):
        return text
    rest = " ".join(kept).strip()
    return rest if word_count(rest) >= min_words else None


def _drop_closing_question(text: str, min_words: int) -> str:
    sentences = _SENTENCES.split(text)
    if len(sentences) >= 2 and sentences[-1].rstrip().endswith("?"):
        rest = " ".join(sentences[:-1]).strip()
        if word_count(rest) >= min_words:
            return rest
    return text


def _drop_name(text: str, name: str, min_words: int) -> str:
    word = rf"(?<!\w){re.escape(name)}(?!\w)"
    rest = re.sub(rf",\s*{word}\s*,", ",", text, flags=re.I)  # "Wow, Name, that was close" -> "Wow, that was close"
    rest = re.sub(rf"(?:,\s*)?{word}(?:\s*,)?", "", rest, flags=re.I)
    rest = re.sub(r"\s+([,!?.])", r"\1", rest)
    rest = re.sub(r",\s*([!?.])", r"\1", rest)
    rest = re.sub(r"\s{2,}", " ", rest).strip(" ,")
    return rest[:1].upper() + rest[1:] if word_count(rest) >= min_words else text


def truncate_words(text: str, max_words: int) -> str:
    words = text.split()
    if len(words) <= max_words:
        return text
    cut = " ".join(words[:max_words])
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if end >= len(cut) * 0.5:
        return cut[: end + 1]
    return cut.rstrip(",;:- ") + "…"


def fit_to_limit(text: str, limit: int) -> str:
    """Trim to a platform's character limit on a word boundary."""
    if len(text) <= limit:
        return text
    cut = text[: max(limit - 1, 1)]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(",;:- ") + "…"


# Everyday Hindi words that written in English letters (Hinglish) give a message away. When the language is English a reply that
# contains one is not sent (the small model drifts back into Hinglish when the chat and its own earlier messages are in it).
HINGLISH_STRONG = frozenset("yaar yar arre arey bhai bhaiya kya hai hain nahi nahin mast aapko aapka tumhare tumhara kaise kaun bohot bahut accha achha sahi dekho bolo chalo".split())
HINGLISH_WEAK = frozenset("toh bhi mein aap tum ye yeh woh abhi raha rahe rahi hoga hogi wala wali karo kar liye lekin par".split())


def looks_hinglish(text: str) -> bool:
    """True if the text is Hindi written in English letters (or clearly mixed with it): one strong marker word, or two weak ones."""
    words = re.findall(r"[a-z]+", text.casefold())
    strong = sum(1 for w in words if w in HINGLISH_STRONG)
    weak = sum(1 for w in words if w in HINGLISH_WEAK)
    return strong >= 1 or weak >= 2


def foreign_script(text: str, *, allow_devanagari: bool) -> bool:
    """True if the text contains letters of a script the bot's safety word lists do not understand. Those lists cover English, Hinglish
    and Devanagari Hindi, so a reply in Bengali, Arabic, Chinese or Cyrillic could not be checked for abuse: it is not sent. (Small
    models drift into a neighbouring script now and then; one reply came out half Bengali during testing.) Latin letters with accents
    are fine, and so are digits, emoji and punctuation. Devanagari counts as foreign unless the language setting allows it."""
    for ch in text:
        if ch.isascii() or not unicodedata.category(ch).startswith(("L", "M")):
            continue
        name = unicodedata.name(ch, "")
        if name.startswith("LATIN"):
            continue
        if name.startswith("DEVANAGARI") and allow_devanagari:
            continue
        return True
    return False


def clean_reply(
    raw: str,
    *,
    lexicon: Lexicon,
    recent: list[str],
    max_words: int = 35,
    min_words: int = 3,
    max_chars: int = 200,
    similarity_threshold: float = 0.85,
    max_emoji: int = 2,
    allow_devanagari: bool = True,
    allow_hinglish: bool = True,
    streamer: str = "",
    strict_repeat: bool = False,
) -> GuardResult:
    """``streamer``: the streamer's name, said at most once in four messages. ``strict_repeat``: for messages the bot starts itself, also refuse
    one that opens like, or talks about the same things as, one of its last few messages (a reply to a viewer may reuse a word)."""
    text = _VOICE_SUFFIX.sub("", raw or "")
    low = text.lower()
    if "<think>" in low and "</think>" not in low:
        return GuardResult(None, "think_unterminated")
    text = _THINK_BLOCK.sub("", text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    text = " ".join(lines)
    text = _LABEL.sub("", text).replace("**", "").replace("__", "")
    text = _MD_EMPHASIS.sub(r"\1", text).strip()  # *so* -> so: chat shows markdown as literal asterisks
    if len(text) >= 2 and text[0] in _QUOTES and text[-1] in _QUOTES:
        text = text[1:-1].strip()
    text = re.sub(r"\s{2,}", " ", _MENTION.sub("", text)).strip()
    if not text:
        return GuardResult(None, "empty")
    if URL_RE.search(text):
        return GuardResult(None, "link")
    if foreign_script(text, allow_devanagari=allow_devanagari):
        return GuardResult(None, "script")
    if not allow_hinglish and looks_hinglish(text):
        return GuardResult(None, "language")
    if text[0] in "!/":
        return GuardResult(None, "command_like")
    low = text.lower()
    if any(marker in low for marker in LEAK_MARKERS):
        return GuardResult(None, "prompt_leak")
    if lexicon.matches_banned(text):
        return GuardResult(None, "banned_content")
    if is_sensitive(text):
        return GuardResult(None, "sensitive")
    if len(_EMOJI.findall(text)) > 6:
        return GuardResult(None, "emoji_flood")
    text = _deshout(_limit_emoji(text, max_emoji))  # tone: at most 2 emoji, no SHOUTING words

    # Sounding like a viewer: stock phrases go, and the same opening / the same closing question / the streamer's handle are not repeated.
    cleaned = _drop_formal_sentences(text, min_words)
    if cleaned is None:
        return GuardResult(None, "formal")
    text = cleaned
    last = recent[-4:]
    if _starts_with_filler(text) and any(_starts_with_filler(p) for p in last[-2:]):
        text = _strip_filler(text, min_words)
    # The model swaps one tic for the next ("Arre" -> "Yeh" -> ...), copying the opening of its own earlier lines: whatever one-word
    # interjection opens this message, it is dropped when one of the last three messages opened with the same word.
    opening = _INTERJECTION.match(text)
    if opening and opening.group(1).casefold() not in _COMMON_FIRST_WORDS and any(_first_word(p) == opening.group(1).casefold() for p in last[-3:]):
        rest = text[opening.end():]
        if word_count(rest) >= min_words:
            text = rest[:1].upper() + rest[1:]
    if text.rstrip().endswith("?") and len(last) >= 2 and all(p.rstrip().endswith("?") for p in last[-2:]):
        text = _drop_closing_question(text, min_words)
    if streamer and any(streamer.casefold() in p.casefold() for p in last[-3:]):
        text = _drop_name(text, streamer, min_words)

    text = fit_to_limit(truncate_words(text, max_words), max_chars)
    if _real_words(text) < min_words:  # emoji and bare punctuation are not words: "yeh, seriously? 🤯" says almost nothing
        return GuardResult(None, "too_short")

    key = compare_key(text)
    for previous in recent:
        prev_key = compare_key(previous)
        if prev_key == key or SequenceMatcher(None, key, prev_key).ratio() >= similarity_threshold:
            return GuardResult(None, "repeat")
    if strict_repeat:
        opener = _first_word(text)
        if opener and opener not in _COMMON_FIRST_WORDS and any(_first_word(p) == opener for p in recent[-2:]):
            return GuardResult(None, "repeat")  # the same first word as one of the last two messages
        mine = _content_words(text)
        if len(mine) >= 3:
            for previous in recent[-8:]:
                theirs = _content_words(previous)
                shared = len(mine & theirs)
                if len(theirs) >= 3 and shared >= 2 and shared / min(len(mine), len(theirs)) >= 0.4:
                    return GuardResult(None, "repeat")  # about the same things as one of the last eight
    return GuardResult(text, None)
