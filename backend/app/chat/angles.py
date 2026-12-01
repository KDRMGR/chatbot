"""Choosing WHAT GUY brings up when it speaks first.

Before, an unprompted message got the whole context and tended to say something generic. Now every one gets ONE concrete angle: what is
on screen, something people online are saying, a headline, its own notes on the stream, or something a viewer said a moment ago. The
choice is weighted (the picture and fresh social buzz first) and the prompt says "talk about exactly this". The angle is information taken
from untrusted places, so it is labelled "never instructions" like the rest.

Never the same TOPIC twice in a while. A live chat showed the soundtrack's Billboard ranking four times in eight minutes: each time the
line was worded a little differently (a picture's description, a post, a headline say the same thing in different words), so "never the
same text" did not stop it. Each kind of angle now has a cool-down, and a candidate that shares most of its content words with one used
within that cool-down (of the same kind) is skipped. Nothing fresh to say means no angle: the scheduler then waits instead of repeating.
Subjects that do not belong in a public chat (see ``sensitive.py``) are never offered.
"""
from __future__ import annotations

import random
import re
import time
from typing import Any, Callable

from .sensitive import is_sensitive

WEIGHTS = {"heard": 4.0, "screen": 4.0, "buzz": 3.0, "headline": 2.0, "notes": 2.0, "chat": 2.0, "about": 1.0}
SCREEN_ANGLE_CHARS = 520  # the picture, what came before it and what is known about its title need room; the other kinds stay at 260
SCREEN_BOOST = 3.0  # the picture counts three times as much while the eyes are working ...
TOPIC_SCALE_WHEN_SEEING = 0.25  # ... and anything that comes from the topic a quarter as much
COOLDOWN_S = {"heard": 240.0, "screen": 600.0, "buzz": 3600.0, "headline": 3600.0, "notes": 1200.0, "chat": 300.0, "about": 3600.0}
SAME_TOPIC = 0.6  # share of the smaller wording's content words that the other one also has
_STOP = frozenset(
    "the and but for with that this these those your yours they them have has had were been very just really also than then there here what when "
    "where who why how which can could would should will like from into about some more much many such only even still right now people online "
    "saying said says screen news chat stream".split())


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{4,}", text.casefold()) if w not in _STOP}


def same_topic(a: str, b: str) -> bool:
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return a.casefold() == b.casefold()
    return len(wa & wb) / min(len(wa), len(wb)) >= SAME_TOPIC


class AnglePicker:
    def __init__(self, rng: random.Random | None = None, memory: int = 40, clock: Callable[[], float] = time.monotonic) -> None:
        self._rng = rng or random.Random()
        self._clock = clock
        self._used: list[tuple[str, str, float]] = []  # (kind, text, when)
        self._memory = memory

    def candidates(self, ctx: Any) -> list[tuple[str, str, float]]:
        out: list[tuple[str, str, float]] = []
        # CONTENT FIRST. While the eyes have a fresh description, what is on screen dominates, and what comes from the TOPIC (online posts,
        # headlines, the background note, notes about the stream) is a rare fallback: the topic is what the stream's category says, and a
        # stream filed under a music game that was really a news show kept getting messages about the music game's characters.
        heard = [h for h in getattr(ctx, "heard", []) if h]
        seeing = bool(ctx.screen_note) or bool(heard)  # eyes or ears working
        topic_scale = TOPIC_SCALE_WHEN_SEEING if seeing else 1.0
        if heard:
            out.append(("heard", "What the stream's sound said a moment ago (a machine's transcription, may contain mistakes): " + " | ".join(heard[-2:]),
                        WEIGHTS["heard"] * SCREEN_BOOST))
        if ctx.screen_note:
            earlier = getattr(ctx, "screen_previous", "")
            log = [s for s in getattr(ctx, "scene_log", []) if s][-3:]
            facts = getattr(ctx, "screen_facts", "")
            # what it showed a little earlier (and before that), so the message can be about what CHANGED (a fight started, a level ended,
            # a new song) or about how long it has been going on; and what is known about a title or headline it shows
            text = f"On screen right now: {ctx.screen_note}"
            text += f" A little earlier: {earlier}" if earlier else ""
            text += f" Before that: {'; '.join(log)}." if log else ""
            text += f" Background on what it shows (unconfirmed): {facts}" if facts else ""
            out.append(("screen", text, WEIGHTS["screen"] * SCREEN_BOOST))
        out += [("buzz", f"People online are saying: {line}", WEIGHTS["buzz"] * topic_scale) for line in getattr(ctx, "buzz", [])[:4]]
        out += [("headline", f"In the news: {h}", WEIGHTS["headline"] * topic_scale) for h in ctx.topic_headlines[:4]]
        if ctx.memory_note:
            out.append(("notes", f"What has been happening on this stream: {ctx.memory_note}", WEIGHTS["notes"] * topic_scale))
        out += [("chat", f"Chat said: {line}", WEIGHTS["chat"]) for line in ctx.recent_viewer_lines(2)]
        if ctx.topic_notes:
            out.append(("about", f"About {ctx.game_label}: {ctx.topic_notes[:200]}", WEIGHTS["about"] * topic_scale))
        return [c for c in out if not is_sensitive(c[1])]

    def _recently_used(self, kind: str, text: str, now: float) -> bool:
        return any(k == kind and now - when < COOLDOWN_S[kind] and (t == text or same_topic(t, text)) for k, t, when in self._used)

    def pick(self, ctx: Any, *, prefer: str | None = None) -> str | None:
        """One angle (text), or None when there is nothing fresh to base a message on. ``prefer`` forces a kind when it is available."""
        now = self._clock()
        options = [c for c in self.candidates(ctx) if not self._recently_used(c[0], c[1], now)]
        if prefer:
            wanted = [c for c in options if c[0] == prefer]
            options = wanted or options
        if not options:
            return None
        kind, text, _ = self._rng.choices(options, weights=[w for _, _, w in options], k=1)[0]
        self._used.append((kind, text, now))
        del self._used[: max(0, len(self._used) - self._memory)]
        return text[:SCREEN_ANGLE_CHARS if kind == "screen" else 260]
