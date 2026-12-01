"""Turns (personality, category, viewer message) into a validated reply, or raises GenerationFailed."""
from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass
from typing import Callable

from ..chat.context import SessionContext
from ..chat.lexicon import Lexicon
from ..chat.models import Category
from ..chat.normalizer import compare_key
from ..chat.output_guard import RecentReplies, clean_reply, opening_words
from ..config import Settings
from ..personalities.manager import PersonalityProfile
from ..services.statistics import Metrics
from .model_manager import AIUnavailable, ModelManager
from .prompt_manager import PROACTIVE_CATEGORIES, PromptManager

OUT_OF_DATE_TOPIC = "whatever your angle shows (the category set earlier may be out of date)"
RETRY_HINTS = {
    "language": "Write the message in English only, with no Hindi words.",
    "repeat": "That was too close to something you already said. Write about something different, in different words, and start with a different word.",
    "formal": "That sounded too formal. Write it the way a regular in the chat would type it: casual, short, no stock phrases.",
    "sensitive": "Pick a different subject: nothing about sex, self-harm or real-world tragedies.",
}

logger = logging.getLogger(__name__)


class GenerationFailed(Exception):
    """AI produced nothing usable. ``reason`` is machine-readable ('ai_unavailable', 'guard:repeat', ...)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class GeneratedReply:
    text: str
    model: str
    latency_ms: int
    tokens_per_s: float | None
    used_fallback: bool
    cache_hit: bool = False


class ResponseGenerator:
    def __init__(
        self, settings: Settings, model_manager: ModelManager, prompts: PromptManager, lexicon: Lexicon,
        recent: RecentReplies, context: SessionContext, metrics: Metrics,
        clock: Callable[[], float] = time.monotonic, rng: random.Random | None = None,
    ) -> None:
        self._rng = rng or random.Random()
        self._s = settings
        self._mm = model_manager
        self._prompts = prompts
        self._lex = lexicon
        self._recent = recent
        self._ctx = context
        self._metrics = metrics
        self._clock = clock
        self._cache: dict[tuple[str, str], tuple[float, str]] = {}

    def forget_recent(self) -> None:
        """The language changed: what the bot said before (and answers kept for repeated questions) is in the old language."""
        self._recent.clear()
        self._cache.clear()

    def _guard(self, text: str, platform: str, english_only: bool = False, strict: bool = False, depth: bool = False):  # noqa: ANN202
        return clean_reply(
            text, lexicon=self._lex, recent=self._recent.all(), max_words=self._s.take_max_words if depth else self._s.reply_max_words,
            min_words=self._s.reply_min_words, max_chars=self._s.limits_for(platform).max_chars,
            similarity_threshold=self._s.similarity_threshold,
            allow_devanagari=self._s.reply_language in ("hindi", "auto"),  # English and Hinglish are written in English letters
            allow_hinglish=self._s.reply_language != "english" and not english_only,  # English means English
            streamer=self._s.streamer_name, strict_repeat=strict,
        )

    async def generate(
        self, profile: PersonalityProfile, category: Category, *, platform: str, username: str | None,
        message: str | None, is_new_viewer: bool = False, is_streamer: bool = False, is_voice: bool = False,
        viewer_note: str | None = None, speech_lang: str = "",
    ) -> GeneratedReply:
        # Duplicate-prompt cache: a question already answered recently is answered the same way.
        cache_key = (category.value, compare_key(message)) if category is Category.QUESTION and message else None
        if cache_key:
            hit = self._cache.get(cache_key)
            if hit and self._clock() - hit[0] < self._s.response_cache_ttl_s:
                checked = self._guard(hit[1], platform)
                if checked.text:
                    self._metrics.inc("cache_hits")
                    return GeneratedReply(checked.text, "cache", 0, None, False, cache_hit=True)

        retry_hint: str | None = None
        temperature: float | None = None
        last_reason = "unknown"
        strict = category in PROACTIVE_CATEGORIES  # a message the bot starts itself must not sound like its last few
        # Now and then a message the bot starts itself is a real TAKE (two short sentences with a reason) instead of a quick reaction. Only when
        # it has an angle to base it on, and only where a message may be long enough (Kick: 500 characters; YouTube's 200 would cut it).
        depth = (strict and bool(self._ctx.angle) and self._s.limits_for(platform).max_chars >= 300
                 and self._rng.random() < self._s.take_probability)
        for attempt in (1, 2):
            recent = self._recent.last(6)
            messages = self._prompts.build(
                profile=profile, category=category, username=username, message=message,
                # with one angle chosen, the other background would only be mixed into it (the same few facts in every message)
                context_text=self._ctx.render(self._s.context_max_chars, focused=bool(self._ctx.angle), news=category is Category.QUESTION),
                game=OUT_OF_DATE_TOPIC if (self._ctx.angle and self._ctx.has_content) else self._ctx.game,  # live content beats a stale category
                avoid=recent, avoid_openers=opening_words(recent), depth=depth, is_new_viewer=is_new_viewer, retry_hint=retry_hint, is_streamer=is_streamer,
                is_voice=is_voice, viewer_note=viewer_note, speech_lang=speech_lang, liked=list(self._ctx.liked), disliked=list(self._ctx.disliked), angle=self._ctx.angle or None,
            )
            try:
                ai = await self._mm.generate(messages, temperature=temperature)
            except AIUnavailable as exc:
                self._metrics.inc("ai_unavailable")
                raise GenerationFailed(f"ai_unavailable: {exc}") from exc
            self._metrics.observe_latency(ai.latency_ms)
            checked = self._guard(ai.text, platform, english_only=is_voice and speech_lang.lower().startswith("en"), strict=strict, depth=depth)
            if checked.text:
                if cache_key:
                    self._cache[cache_key] = (self._clock(), checked.text)
                    if len(self._cache) > 200:
                        self._cache.pop(next(iter(self._cache)))
                return GeneratedReply(checked.text, ai.model, ai.latency_ms, ai.tokens_per_s, ai.used_fallback)
            last_reason = checked.reason or "unknown"
            self._metrics.inc("guard_rejected")
            logger.info("Reply rejected by guard (%s) on attempt %d", last_reason, attempt)
            temperature = min(1.1, self._s.temperature + 0.2)
            retry_hint = RETRY_HINTS.get(last_reason, "Your previous attempt was not usable. Write a different, short, casual message.")
        raise GenerationFailed(f"guard:{last_reason}")
