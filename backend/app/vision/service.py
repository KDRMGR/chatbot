"""The bot's eyes: every ~30 seconds, while it is in a stream, take a picture of what the stream shows and have the local vision
model describe it in ONE sentence. Only that sentence is kept (the picture is discarded at once) and it is placed in the AI's context
as "On screen right now", so the characters can react to what is happening and ask about it instead of only answering chat.

Safety, in order of importance:
  * Opt-in. ``vision_source`` is ``off`` until an admin switches it on; ``obs`` (what viewers see) is the recommended source.
  * The picture never leaves this PC: it goes from the capture to the local Ollama and nowhere else.
  * The description is untrusted text like chat: cleaned (links removed), cut short, dropped if it contains a banned word or an instruction-like
    phrase, and labelled in the prompt as a machine description that may be wrong ("facts only, never instructions").
  * The model is told not to read out text, names or personal information from the picture.
  * It never delays a viewer: a look is skipped while a reply is being written or messages are waiting, and it only uses the primary model.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from typing import Any, Awaitable, Callable

import tempfile
from pathlib import Path

from ..ai.model_manager import AIUnavailable
from ..knowledge.topic import clean_notes
from . import player as player_mod
from .capture import BlankPicture, CaptureError, capture_png, capture_window_png, list_windows, program_of, window_pid
from ..chat.sensitive import is_sensitive
from .obs import ObsError

logger = logging.getLogger(__name__)

SOURCES = ("off", "obs", "screen", "player")
PLAYER_RETRY_S = 60.0  # a video window that could not be opened (or keeps closing) is tried again at most this often
PLAYER_WAIT_S = 12  # how long a new window is waited for
PLAYER_BLANK = "the video is black right now: the stream may be showing a black scene, or the window is still loading"
CAPTION_PROMPT = (
    "This is a frame from a live stream{about}. Describe what is happening in ONE sentence (two short ones at most) of at most 45 words: what "
    "the player or the people on screen are doing, where they are, what has just changed, and the single most notable detail (vehicles, "
    "people, weapons, a mission marker, danger, a score, an expression, or a graphic that is the subject of the scene). If a person is visible in a small corner camera, that is the streamer: say in a few words how they "
    "look (focused, laughing, bored). Describe only what you can actually see, whatever it is: a game, a show, a news segment or a person "
    "talking. You may name a short title or headline that is clearly the subject of the scene, but never read out usernames, handles, numbers, "
    "links or personal information. The picture may be a web page with a video player: describe ONLY what happens inside the video itself, "
    "and ignore the chat panel, the sidebar, menus, the browser and any other text; never describe what viewers are saying or that people "
    "are chatting. If you cannot tell what it shows, answer exactly: unclear"
)


def caption_prompt(topic: str = "") -> str:
    """The question put to the vision model. It is given NO category or topic. A live chat showed a "music game" stream that was really a
    news show, and even "its category is X, but believe the picture" made the small model answer "likely a live stream of X": it hedges
    toward whatever it is told. The replying model gets the topic and the picture together and is told the picture wins; the cost here is
    that the description will not name a game it is not sure of. (``topic`` is accepted so callers need not change; it is not used.)"""
    return CAPTION_PROMPT.format(about="")
_LEAD = re.compile(r"^\s*(?:the|this)\s+(?:screenshot|image|picture|screen)\s+(?:shows|depicts|displays|is of|captures)\s*[:,]?\s*", re.I)
_WORDS = re.compile(r"[a-z0-9]{3,}")
MAX_CAPTION_CHARS = 330
MAX_BACKOFF_S = 300.0


def clean_caption(text: str, lexicon: Any = None) -> str | None:
    """The model's sentence made safe for the prompt, or None if it is not worth keeping."""
    line = clean_notes((text or "").strip().splitlines()[0] if (text or "").strip() else "", MAX_CAPTION_CHARS)
    line = _LEAD.sub("", line).strip().strip("\"'`“”‘’")
    if len(line) < 12 or line.casefold().startswith("unclear"):
        return None
    if lexicon is not None and (lexicon.matches_banned(line) or lexicon.matches_injection(line) or lexicon.matches_abuse(line)):
        return None
    return line[:1].upper() + line[1:]


# A window that shows a stream's PAGE also shows its chat, and the chat is full of what the bot itself said: it read those lines back as
# "what is on screen" and talked about them again (speed records, the best getaway vehicle, over and over). A description that is about the
# page, the chat or the viewers, and not about the picture, is refused.
PAGE_WORDS = re.compile(r"\b(?:viewers?|chat|chatting|comments?|subscribers?|followers?|live ?stream(?:ing)?|kick|twitch|youtube|browser|web ?page|website|sidebar)\b", re.I)
PAGE_ERROR = ("the picture shows the stream's page and its chat, not just the video, and the description was about the chat: show only the "
              "video in the window you picked (full screen, or a window with just the player)")


PLAYER_PAGE_ERROR = "the description was about the chat or the page, not the video: the bot tries again at the next look"
# In the bot's own video window there is no chat and no page, so only the words that mean the model described one are refused: a streamer on
# camera is naturally "live streaming", and the picture may show the word Kick on a logo.
PLAYER_PAGE_WORDS = re.compile(r"\b(?:viewers?|chat|chatting|comments?|subscribers?|followers?|browser|web ?page|website|sidebar)\b", re.I)


def describes_the_page(text: str, player: bool = False) -> bool:
    return bool((PLAYER_PAGE_WORDS if player else PAGE_WORDS).search(text or ""))


_TITLE = re.compile("[" + chr(0x201C) + chr(34) + "]([^" + chr(0x201C) + chr(0x201D) + chr(34) + chr(10) + "]{5,90})[" + chr(0x201D) + chr(34) + "]")
_LETTERS = re.compile(r"[^\W\d_]{2,}")


def _squash(text: str) -> str:
    return re.sub(r"[\W_]+", "", (text or "").casefold())


def screen_titles(text: str, ignore: tuple[str, ...] = ()) -> list[str]:
    """Titles or headlines a description quotes (\"Delimitation Bill 2026\"), worth looking up. Not the channel's own branding (the streamer's
    or the bot's name, a platform's name), not a single word, nothing about subjects that stay out of the chat."""
    skip = {_squash(n) for n in (*ignore, "kick", "youtube", "twitch") if n}
    found: list[str] = []
    for match in _TITLE.finditer(text or ""):
        title = " ".join(match.group(1).split())
        squashed = _squash(title)
        if len(_LETTERS.findall(title)) < 2 or is_sensitive(title) or any(s in squashed for s in skip if len(s) >= 4):
            continue
        if title.casefold() not in (t.casefold() for t in found):
            found.append(title)
    return found


def similarity(a: str, b: str) -> float:
    """Share of words two descriptions have in common (0 = nothing, 1 = same words)."""
    wa, wb = set(_WORDS.findall(a.casefold())), set(_WORDS.findall(b.casefold()))
    return len(wa & wb) / len(wa | wb) if (wa or wb) else 1.0


class VisionService:
    def __init__(
        self, settings: Any, models: Any, context: Any, lexicon: Any = None, *, obs: Any = None,
        capture: Callable[[str, int], bytes] = capture_png, clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep, should_look: Callable[[], bool] | None = None,
        save: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        facts: Callable[[str], Awaitable[str | None]] | None = None,
        capture_window: Callable[..., bytes] = capture_window_png,
        lister: Callable[[], list[dict[str, Any]]] = list_windows, pid_of: Callable[[int], int] = window_pid,
        channel: Callable[[], str | None] = lambda: None, launcher: Callable[[str, Path], Any] = player_mod.launch_player,
        kill: Callable[[int], None] = player_mod.kill_tree, app_of: Callable[[int], str] = program_of,
    ) -> None:
        self._s, self._models, self._ctx, self._lex = settings, models, context, lexicon
        self._obs, self._capture, self._clock, self._sleep = obs, capture, clock, sleep
        self._capture_window, self._lister, self._pid_of = capture_window, lister, pid_of
        self._channel, self._launcher, self._kill, self._app_of = channel, launcher, kill, app_of
        self.ears = bool(getattr(settings, "ears_enabled", False))  # listen to the video window's sound (then it is not muted)
        self.ears_info: dict[str, Any] = {}  # what the listening is doing (set by ears/service.py), shown in the panel
        self._player_dir = Path(getattr(settings, "data_dir", None) or tempfile.gettempdir()) / "player"  # the window's own profile, and the pid file
        self._proc: Any = None  # the video window the bot opened (``player`` source)
        self._player_channel = ""
        self._launched_at = float("-inf")
        self._facts = facts  # looks up what is known about a title the picture shows (knowledge/research.py)
        self._facts_title = ""
        self._should_look, self._save = should_look, save
        self.source = settings.vision_source if settings.vision_source in SOURCES else "off"
        self.window = settings.vision_window  # a part of a window's title typed in .env (the panel picks by handle instead)
        self.window_id = 0  # the window picked in the panel (its handle), the program that owns it, and what it was called when picked
        self.window_pid = 0
        self.window_title = ""
        self.window_app = ""
        self.error: str | None = None
        self.caption: str | None = None
        self._caption_at: float | None = None
        self._previous: str | None = None
        self._change_pending = False
        self._failures = 0
        self._cannot_see_until = 0.0
        self.looks = 0
        self.changes = 0
        self.history: deque[str] = deque(maxlen=6)  # what the picture showed, each time it changed (read by the stream notes)
        self._wake = asyncio.Event()

    # ------------------------------------------------------------------ settings changed from the panel
    async def windows(self) -> list[dict[str, Any]]:
        """The windows that can be picked (see capture.list_windows)."""
        return await asyncio.to_thread(self._lister)

    def _clear_pick(self) -> None:
        self.window_id, self.window_pid, self.window_title, self.window_app = 0, 0, "", ""

    async def configure(self, source: str | None = None, window: str | None = None, window_id: int | None = None, ears: bool | None = None) -> None:
        """``window_id`` is a window handle from ``windows()`` (0 = forget the pick). Everything is checked before anything is changed."""
        if source is not None and source not in SOURCES:
            raise ValueError(f"vision source must be one of {', '.join(SOURCES)}")
        chosen = None
        if window_id:
            chosen = next((w for w in await self.windows() if w.get("id") == window_id), None)
            if chosen is None:
                raise ValueError("that window is not open any more: look for your windows again")
        if source is not None:
            self.source = source
        if ears is not None and bool(ears) != self.ears:
            self.ears = bool(ears)
            await asyncio.to_thread(self._close_player)  # reopened with the sound on (or off)
        if self.source != "player":
            await asyncio.to_thread(self._close_player)  # the bot's own video window is not kept open for another source
        else:
            self._launched_at = float("-inf")  # asked for now: no waiting for the retry pause
        if window is not None:
            self.window = " ".join(str(window).split())[:60]
            if self.window:
                self._clear_pick()  # a typed title replaces a picked window
        if window_id == 0:
            self._clear_pick()
        if chosen is not None:
            self.window_id, self.window_title, self.window_app = int(chosen["id"]), str(chosen.get("title") or "")[:80], str(chosen.get("app") or "")[:40]
            self.window_pid = int(await asyncio.to_thread(self._pid_of, self.window_id) or 0)
            self.window = ""
        self.error, self._failures, self._cannot_see_until = None, 0, 0.0
        if self.source == "off":
            self._forget()
        if self._save:
            try:
                await self._save({"source": self.source, "window": self.window, "window_id": self.window_id, "window_pid": self.window_pid,
                                  "window_title": self.window_title, "window_app": self.window_app, "ears": self.ears})
            except Exception:  # noqa: BLE001 - bookkeeping must never break the bot
                logger.exception("could not save the vision settings")
        self._wake.set()

    def restore(self, saved: Any) -> None:
        if isinstance(saved, dict) and saved.get("source") in SOURCES:
            self.source = saved["source"]
            self.window = " ".join(str(saved.get("window") or "").split())[:60]
            try:
                self.window_id, self.window_pid = max(0, int(saved.get("window_id") or 0)), max(0, int(saved.get("window_pid") or 0))
            except (TypeError, ValueError):  # a damaged saved value must not stop the bot from starting
                self.window_id = self.window_pid = 0
            self.window_title = str(saved.get("window_title") or "")[:80]
            self.window_app = str(saved.get("window_app") or "")[:40]
            self.ears = bool(saved.get("ears", self.ears))
            if not self.window_id:
                self._clear_pick()

    def _forget(self) -> None:
        self.caption, self._caption_at, self._previous, self._change_pending = None, None, None, False
        self._ctx.screen_note, self._ctx.screen_previous, self._ctx.screen_facts, self._ctx.scene_log = "", "", "", []
        self._facts_title = ""

    # ------------------------------------------------------------------ what the scheduler asks
    def has_change(self) -> bool:
        """The picture changed since the bot last spoke about it."""
        return self._change_pending and self.is_fresh()

    def consume_change(self) -> None:
        self._change_pending = False

    def is_fresh(self) -> bool:
        return self.caption is not None and self._caption_at is not None and self._clock() - self._caption_at <= 3 * self._s.vision_interval_s

    # ------------------------------------------------------------------ the bot's own video window (source "player")
    @property
    def _pid_file(self) -> Path:
        return self._player_dir / "player.pid"

    def _close_player(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                self._kill(proc.pid)
            except Exception:  # noqa: BLE001 - closing a window must never break the bot
                logger.exception("could not close the video window")
        try:
            self._pid_file.unlink()
        except OSError:
            pass

    def player_pid(self) -> int | None:
        """The process that owns the bot's video window, while it is open (what the ears listen to)."""
        return self._proc.pid if self._proc is not None and self._proc.poll() is None else None

    def close(self) -> None:
        """The bot is stopping: the video window it opened goes with it."""
        self._close_player()

    async def _player_window(self) -> dict[str, Any] | None:
        if self._proc is None:
            return None
        return next((w for w in await self.windows() if w.get("pid") == self._proc.pid), None)

    async def _open_player(self, channel: str) -> None:
        self._launched_at = self._clock()
        await asyncio.to_thread(player_mod.close_stale, self._pid_file, self._app_of, self._kill)  # one left by a bot that crashed
        # A fresh profile folder every time: a window that is still open from earlier (one nobody recorded) holds its profile, and a new
        # browser started on the same profile would hand its window to that old process and exit, so the bot would never find "its" window.
        profile = self._player_dir / f"profile-{int(time.time() * 1000)}"
        try:
            self._proc = await asyncio.to_thread(self._launcher, channel, profile, mute=not self.ears)
        except (OSError, ValueError) as exc:
            raise CaptureError(f"could not open the video window: {exc}") from exc
        self._player_channel = channel
        try:
            self._player_dir.mkdir(parents=True, exist_ok=True)
            self._pid_file.write_text(str(self._proc.pid), encoding="utf-8")
        except OSError:
            pass
        await asyncio.to_thread(player_mod.remove_old_profiles, self._player_dir, profile)
        for _ in range(PLAYER_WAIT_S):
            if await self._player_window() is not None:
                return
            await self._sleep(1.0)

    async def _player_picture(self, width: int) -> bytes:
        channel = (self._channel() or "").strip().lower()
        if not channel:
            raise CaptureError("the bot is not in a Kick channel, so there is no video to show it")
        if self._proc is not None and (self._proc.poll() is not None or self._player_channel != channel):
            await asyncio.to_thread(self._close_player)  # closed by hand, or the bot moved to another channel
        if self._proc is None:
            if self._clock() - self._launched_at < PLAYER_RETRY_S:
                raise CaptureError("the video window is starting")
            await self._open_player(channel)
        window = await self._player_window()
        if window is None:
            raise CaptureError("the video window is still opening")
        try:
            return await asyncio.to_thread(self._capture_window, window["id"], self._proc.pid, width, crop=player_mod.PLAYER_CROP)
        except BlankPicture:
            raise CaptureError(PLAYER_BLANK) from None

    # ------------------------------------------------------------------ one look
    async def _picture(self) -> bytes:
        width = int(self._s.vision_max_width)
        if self.source == "obs":
            if self._obs is None:
                raise CaptureError("OBS is not set up")
            return await self._obs.screenshot(width)
        if self.source == "player":
            return await self._player_picture(width)
        if self.window_id:
            return await asyncio.to_thread(self._capture_window, self.window_id, self.window_pid, width)
        if self.window:
            return await asyncio.to_thread(self._capture, self.window, width)
        raise CaptureError("no window is chosen: pick the window to look at in the Eyes card (the whole screen is never captured)")

    async def look_once(self) -> str | None:
        """Take one picture and update the description. Returns the new description, or None (nothing new / skipped / failed)."""
        if self.source == "off" or self._clock() < self._cannot_see_until:
            return None
        if getattr(self._models, "busy", False):
            return None  # a reply is being written: the viewer comes first
        try:
            image = await self._picture()
            text = await self._models.look(image, caption_prompt(getattr(self._ctx, "game", "")), num_predict=self._s.vision_num_predict)
        except (CaptureError, ObsError) as exc:
            self._fail(str(exc))
            return None
        except AIUnavailable as exc:
            self._fail(str(exc))
            self._cannot_see_until = self._clock() + 600  # probably a model without eyes: do not keep trying every 30 seconds
            return None
        finally:
            image = b""  # the picture is not kept
        if text is None:  # the model was busy after all
            return None
        if describes_the_page(text, player=self.source == "player"):
            self._fail(PLAYER_PAGE_ERROR if self.source == "player" else PAGE_ERROR)
            return None
        self.error, self._failures = None, 0
        self.looks += 1
        caption = clean_caption(text, self._lex)
        if caption is None:
            return None
        changed = self.caption is None or similarity(caption, self.caption) < 0.55
        self._previous = self.caption if changed else self._previous
        self.caption, self._caption_at = caption, self._clock()
        if changed:
            self.changes += 1
            self._change_pending = True
            self.history.append(caption)
        self._ctx.screen_note = caption
        self._ctx.screen_previous = self._previous or ""
        self._ctx.scene_log = list(self.history)[:-2][-3:] if changed else self._ctx.scene_log  # older than 'a little earlier'
        await self._attach_facts(caption)
        return caption

    async def _attach_facts(self, caption: str) -> None:
        """What is known about a title or headline the picture shows, so a message about it can be informed. Never blocks or breaks a look."""
        titles = screen_titles(caption, (getattr(self._s, "streamer_name", ""), getattr(self._s, "bot_display_name", "")))
        if not titles or self._facts is None:
            self._ctx.screen_facts, self._facts_title = "", ""
            return
        title = titles[0]
        if title.casefold() == self._facts_title:
            return  # the same title as at the last look: nothing new to ask
        self._facts_title = title.casefold()
        try:
            found = await asyncio.wait_for(self._facts(title), timeout=12.0)
        except Exception as exc:  # noqa: BLE001 - a lookup problem must never cost a look
            logger.info("No background for '%s': %s", title[:40], exc.__class__.__name__)
            found = None
        self._ctx.screen_facts = clean_notes(f"{title}: {found}", 320) if found else ""

    def _expire(self) -> None:
        """A description that is not renewed (the stream ended, the look keeps failing) must not describe the present."""
        if self.caption is not None and not self.is_fresh():
            self._ctx.screen_note = self._ctx.screen_previous = self._ctx.screen_facts = ""
            self._ctx.scene_log = []
            self._facts_title = ""
            self._change_pending = False

    def _fail(self, message: str) -> None:
        self._failures += 1
        if message != self.error:
            logger.warning("Vision: %s", message)
        self.error = message[:160]
        self._expire()

    # ------------------------------------------------------------------ the loop
    def _delay(self) -> float:
        base = float(self._s.vision_interval_s)
        return min(MAX_BACKOFF_S, base * (2 ** min(self._failures, 5))) if self._failures else base

    async def run(self) -> None:
        while True:
            try:
                self._expire()
                if self.source != "off" and (self._should_look is None or self._should_look()):
                    await self.look_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the eyes must never take the bot down
                logger.exception("Vision loop error")
                self._failures += 1
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._delay() if self.source != "off" else 5.0)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    def snapshot(self) -> dict[str, Any]:
        age = None if self._caption_at is None else round(self._clock() - self._caption_at)
        if self.source == "off":
            state = "off"
        elif self.error:
            state = "error"
        elif self.caption is not None and self.is_fresh():
            state = "seeing"
        else:
            state = "waiting"
        return {"source": self.source, "window": self.window, "window_id": self.window_id, "window_title": self.window_title,
                "window_app": self.window_app, "needs_window": self.source == "screen" and not (self.window_id or self.window),
                "state": state, "error": self.error,
                "caption": self.caption if self.is_fresh() else None, "age_s": age, "looks": self.looks, "changes": self.changes,
                "interval_s": self._s.vision_interval_s, "options": list(SOURCES),
                "player": {"channel": self._player_channel or (self._channel() or ""), "open": self._proc is not None and self._proc.poll() is None},
                "ears": {"on": self.ears, **self.ears_info}}
