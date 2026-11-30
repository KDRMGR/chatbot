"""Subjects GUY does not bring up in a stream's chat even when a headline, a post or a viewer's message leads to them.

A real example from a live chat: a news headline about a sex scene in the game was picked as the thing to talk about and the bot said it, in
a public chat that may have young viewers. The word lists in ``lexicon.py`` are about abuse and slurs; this is about subjects. It is applied
to what GUY is about to talk about (headlines, posts, the picture's description) and to what it is about to say.
"""
from __future__ import annotations

import re

_SENSITIVE = re.compile(
    r"\b(?:sex|sexual\w*|sexy|sexting|nude|nudes|nudity|naked|porn\w*|nsfw|rape[ds]?|raping|rapist\w*|molest\w*|incest|erotic\w*|fetish\w*|"
    r"suicid\w*|self[- ]?harm\w*|overdos\w*|terroris\w*|massacre\w*|genocid\w*|holocaust|paedophil\w*|pedophil\w*|child abuse|"
    r"onlyfans|hentai)\b",
    re.I,
)


def is_sensitive(text: str | None) -> bool:
    """True if the text is about sex, self-harm, abuse or real-world atrocity."""
    return bool(text and _SENSITIVE.search(text))
