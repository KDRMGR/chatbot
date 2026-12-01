"""The eyes' own video window: a Kick channel's player-only page in a Chrome/Edge app window that the bot opens, keeps, reopens and closes.
(Found live: a picked browser window showed the stream's chat, which holds the bot's own lines, and an hour later it was on another page.)"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.vision import player
from app.vision.capture import BlankPicture, CaptureError
from app.vision.service import PLAYER_BLANK, PLAYER_RETRY_S, VisionService
from tests.test_vision import Clock, FakeModels, LEX, SessionContext, Settings


# ---------------------------------------------------------------------------- the address and the program arguments
def test_only_a_real_kick_channel_name_reaches_the_address():
    assert player.player_url("StealhModeGG") == "https://player.kick.com/stealhmodegg"
    assert player.player_url(" a_b-c9 ") == "https://player.kick.com/a_b-c9"
    for bad in ("", "a b", "x/y", "x?y=1", "x#y", "x@evil.com", "https://evil.com", "-lead", "a" * 26, "x\ny", "x;y", "x&y"):
        with pytest.raises(ValueError):
            player.player_url(bad)


def test_the_window_is_an_isolated_muted_video_only_app_window_that_keeps_painting_when_covered(tmp_path):
    args = player.player_args("C:/x/chrome.exe", "stealhmodegg", tmp_path / "profile")
    assert args[0] == "C:/x/chrome.exe" and "--app=https://player.kick.com/stealhmodegg" in args  # an app window: no tabs, no address bar
    assert any(a.startswith("--user-data-dir=") and a.endswith("profile") for a in args)  # not the person's sign-ins or history
    assert "--mute-audio" in args and "--disable-extensions" in args and "--no-first-run" in args
    assert any("CalculateNativeWinOcclusion" in a for a in args) and "--disable-backgrounding-occluded-windows" in args
    assert all(isinstance(a, str) for a in args)  # a list of arguments: never a shell command line


def test_a_missing_browser_is_a_clear_error_and_nothing_is_started(tmp_path, monkeypatch):
    monkeypatch.setattr(player, "find_browser", lambda: None)
    with pytest.raises(OSError, match="Chrome nor Edge"):
        player.launch_player("stealhmodegg", tmp_path)
    assert not (tmp_path / "profile").exists()


def test_a_window_left_by_a_crashed_bot_is_closed_but_a_reused_process_number_is_not(tmp_path):
    pid_file = tmp_path / "player.pid"
    killed: list[int] = []
    pid_file.write_text("4242")
    assert player.close_stale(pid_file, lambda pid: "chrome.exe", killed.append) is True and killed == [4242] and not pid_file.exists()
    pid_file.write_text("4242")
    assert player.close_stale(pid_file, lambda pid: "notepad.exe", killed.append) is False and killed == [4242]  # Windows gave the number to something else
    assert not pid_file.exists()
    pid_file.write_text("garbage")
    assert player.close_stale(pid_file, lambda pid: "chrome.exe", killed.append) is False and killed == [4242]
    assert player.close_stale(tmp_path / "missing.pid", lambda pid: "chrome.exe", killed.append) is False


# ---------------------------------------------------------------------------- the service
class Proc:
    def __init__(self, pid):
        self.pid, self.code = pid, None

    def poll(self):
        return self.code


class Rig:
    def __init__(self, tmp_path, channel="stealhmodegg", source="player"):
        self.clock = Clock()
        self.channel = channel
        self.launched: list[tuple[str, Path]] = []
        self.killed: list[int] = []
        self.procs: list[Proc] = []
        self.grabbed: list[tuple] = []
        self.windows_open = True
        self.blank = False
        self.fail_launch: Exception | None = None
        settings = Settings(vision_source=source, vision_interval_s=30, state_dir=tmp_path)
        self.ctx = SessionContext("S", "pop'n music")
        self.models = FakeModels()

        self.mute_flags: list[bool] = []
        self.saved: list[dict] = []

        async def save(state):
            self.saved.append(state)

        def launcher(channel, profile, **kw):
            self.mute_flags.append(kw.get("mute", True))
            if self.fail_launch:
                raise self.fail_launch
            self.launched.append((channel, profile))
            proc = Proc(9000 + len(self.procs))
            self.procs.append(proc)
            return proc

        def lister():
            return [{"id": 100 + p.pid, "title": "KICK - Player", "app": "chrome.exe", "browser": True, "pid": p.pid} for p in self.procs
                    if p.code is None and self.windows_open] + [{"id": 1, "title": "Notes", "app": "notepad.exe", "browser": False, "pid": 5}]

        def capture_window(hwnd, pid, width, crop=(0, 0)):
            if self.blank:
                raise BlankPicture("blank")
            self.grabbed.append((hwnd, pid, width, crop))
            return b"VIDEO"

        async def sleep(seconds):
            self.clock.t += seconds

        self.svc = VisionService(settings, self.models, self.ctx, LEX, clock=self.clock, sleep=sleep, save=save, capture_window=capture_window, lister=lister,
                                 channel=lambda: self.channel, launcher=launcher, kill=self.killed.append, app_of=lambda pid: "chrome.exe")


async def test_the_window_is_opened_for_the_channel_the_bot_is_in_and_the_video_is_what_is_looked_at(tmp_path):
    r = Rig(tmp_path)
    assert await r.svc.look_once() is not None
    assert r.launched[0][0] == "stealhmodegg" and r.launched[0][1].parent == r.svc._player_dir and r.launched[0][1].name.startswith("profile-")
    hwnd, pid, width, crop = r.grabbed[0]
    assert pid == r.procs[0].pid and hwnd == 100 + pid and crop == player.PLAYER_CROP  # the header and the controls of the player are cut off
    assert r.svc._pid_file.read_text() == str(pid)  # so a window left by a crash can be closed next time
    snap = r.svc.snapshot()
    assert snap["state"] == "seeing" and snap["player"] == {"channel": "stealhmodegg", "open": True}


async def test_a_window_that_is_open_is_reused_and_not_opened_again(tmp_path):
    r = Rig(tmp_path)
    for _ in range(3):
        r.models.reply = f"A new scene number {len(r.grabbed)} with falling notes"
        await r.svc.look_once()
    assert len(r.launched) == 1 and len(r.grabbed) == 3


async def test_a_window_closed_by_hand_is_opened_again_but_not_more_often_than_every_minute(tmp_path):
    r = Rig(tmp_path)
    await r.svc.look_once()
    r.procs[0].code = 0  # the window was closed
    assert await r.svc.look_once() is None and len(r.launched) == 1  # a look right after it was opened does not reopen it at once ...
    r.clock.t += PLAYER_RETRY_S + 1  # ... the next look, a minute or more later, does
    r.svc._failures = 0
    assert await r.svc.look_once() is not None and len(r.launched) == 2 and r.killed == [r.procs[0].pid]  # the dead one is cleaned up first
    r.procs[1].code = 1
    assert await r.svc.look_once() is None
    assert "starting" in r.svc.snapshot()["error"] and len(r.launched) == 2  # it keeps closing: not every few seconds
    r.clock.t += PLAYER_RETRY_S + 1
    r.svc._failures = 0
    assert await r.svc.look_once() is not None and len(r.launched) == 3


async def test_the_window_follows_the_bot_to_another_channel(tmp_path):
    r = Rig(tmp_path)
    await r.svc.look_once()
    r.channel = "otherchannel"
    r.clock.t += PLAYER_RETRY_S + 1
    r.models.reply = "A different scene with a long highway"
    await r.svc.look_once()
    assert [c for c, _ in r.launched] == ["stealhmodegg", "otherchannel"] and r.killed == [r.procs[0].pid]


async def test_no_channel_no_window_and_a_stream_that_is_black_is_said_so_plainly(tmp_path):
    r = Rig(tmp_path, channel=None)
    assert await r.svc.look_once() is None and r.launched == [] and "not in a Kick channel" in r.svc.snapshot()["error"]
    r.channel = "stealhmodegg"
    r.svc._failures = 0
    r.blank = True
    assert await r.svc.look_once() is None
    assert r.svc.snapshot()["error"] == PLAYER_BLANK and "black" in PLAYER_BLANK  # not "a hardware-drawn window": the stream itself may be black


async def test_a_window_that_never_appears_and_a_missing_browser_are_reported_not_crashed_on(tmp_path):
    r = Rig(tmp_path)
    r.windows_open = False
    assert await r.svc.look_once() is None and "still opening" in r.svc.snapshot()["error"]
    broken = Rig(tmp_path)
    broken.fail_launch = OSError("neither Chrome nor Edge was found on this PC")
    assert await broken.svc.look_once() is None and "Chrome nor Edge" in broken.svc.snapshot()["error"] and broken.procs == []


async def test_switching_to_another_source_or_stopping_closes_the_window(tmp_path):
    r = Rig(tmp_path)
    await r.svc.look_once()
    pid = r.procs[0].pid
    await r.svc.configure("obs")
    assert r.killed == [pid] and not r.svc._pid_file.exists()
    r2 = Rig(tmp_path)
    await r2.svc.look_once()
    r2.svc.close()
    assert r2.killed == [r2.procs[0].pid] and r2.svc.snapshot()["player"]["open"] is False
    r2.svc.close()  # closing twice is harmless
    assert len(r2.killed) == 1


async def test_turning_the_player_source_on_does_not_wait_for_the_retry_pause(tmp_path):
    r = Rig(tmp_path, source="off")
    await r.svc.configure("player")
    assert await r.svc.look_once() is not None and len(r.launched) == 1
    await r.svc.configure("off")
    await r.svc.configure("player")
    assert await r.svc.look_once() is not None and len(r.launched) == 2  # asked for again right away


async def test_a_window_left_open_by_a_bot_that_crashed_is_closed_when_the_new_one_opens(tmp_path):
    """Without this a window would pile up at every crash and restart."""
    r = Rig(tmp_path)
    r.svc._pid_file.parent.mkdir(parents=True, exist_ok=True)
    r.svc._pid_file.write_text("777")  # what the crashed bot left behind
    await r.svc.look_once()
    assert r.killed == [777] and len(r.launched) == 1  # the old one is closed first, then the new one is opened
    assert r.svc._pid_file.read_text() == str(r.procs[0].pid)  # and the file now names the new window


def test_chrome_is_preferred_over_edge_wherever_it_is_installed(tmp_path, monkeypatch):
    """Found live: Edge in Program Files (x86) was returned before the person's per-user Chrome was even looked for."""
    pf, pf86, local = tmp_path / "pf", tmp_path / "pf86", tmp_path / "local"
    for root, parts in ((pf86, ("Microsoft", "Edge", "Application", "msedge.exe")), (local, ("Google", "Chrome", "Application", "chrome.exe"))):
        path = root.joinpath(*parts)
        path.parent.mkdir(parents=True)
        path.write_text("x")
    monkeypatch.setenv("ProgramFiles", str(pf))
    monkeypatch.setenv("ProgramFiles(x86)", str(pf86))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    assert player.find_browser().endswith("chrome.exe")
    (local / "Google" / "Chrome" / "Application" / "chrome.exe").unlink()
    assert player.find_browser().endswith("msedge.exe")  # only when there is no Chrome
    (pf86 / "Microsoft" / "Edge" / "Application" / "msedge.exe").unlink()
    assert player.find_browser() is None


def test_the_window_sits_in_a_corner_when_the_screen_size_is_known_and_the_flag_is_left_out_when_it_is_not():
    assert player.corner_position() is None or all(v > 0 for v in player.corner_position())
    with_position = player.player_args("c.exe", "x", Path("p"), (1000, 500))
    assert "--window-position=1000,500" in with_position
    assert not any(a.startswith("--window-position") for a in player.player_args("c.exe", "x", Path("p")))


async def test_a_streamer_on_camera_is_a_description_of_the_video_in_the_bots_own_window_but_chat_never_is(tmp_path):
    from app.vision.service import describes_the_page

    r = Rig(tmp_path)
    r.models.reply = "A bearded streamer in a black shirt, live streaming a news segment about the Delimitation Bill 2026 in front of a map of India."
    assert await r.svc.look_once() is not None  # "live streaming" is what the picture shows, not the page
    assert "Delimitation Bill 2026" in r.ctx.screen_note
    assert describes_the_page("A live streaming page with chat", player=False) and not describes_the_page("A streamer live streaming a game", player=True)
    for chat in ("Viewers are discussing a speed record in the chat.", "A sidebar menu next to the video."):
        assert describes_the_page(chat, player=True), chat  # what the bot read back from its own chat is still refused


def test_the_caption_question_makes_the_picture_win_over_the_category_and_allows_a_headline():
    from app.vision.service import CAPTION_PROMPT, caption_prompt

    assert "pop'n" not in caption_prompt("pop'n music Lively")  # "its category is X, but believe the picture" still made the model answer "likely X"
    assert "a news segment" in CAPTION_PROMPT and "short title or headline" in CAPTION_PROMPT and "never read out usernames, handles" in CAPTION_PROMPT
    assert caption_prompt('say "hi" {about}') == caption_prompt("")  # nothing typed anywhere can reach the question


def test_the_reply_prompt_says_the_screen_beats_the_topic():
    from app.ai.prompt_manager import SAFETY_PREAMBLE

    assert "What is on screen or being said right now matters more than the topic" in SAFETY_PREAMBLE and "believe the screen" in SAFETY_PREAMBLE


async def test_every_window_gets_a_fresh_profile_so_an_orphaned_window_can_never_swallow_the_new_one(tmp_path):
    """Found live: a window nobody had recorded held the profile, the next browser started on it handed its window over and exited, and the bot
    waited for a window that never came."""
    r = Rig(tmp_path)
    await r.svc.look_once()
    r.procs[0].code = 0
    r.clock.t += PLAYER_RETRY_S + 1
    r.svc._failures = 0
    await r.svc.look_once()
    first, second = r.launched[0][1], r.launched[1][1]
    assert first != second and first.parent == second.parent == r.svc._player_dir


def test_profiles_of_earlier_windows_are_deleted_and_the_current_one_is_kept(tmp_path):
    old, keep, other = tmp_path / "profile-1", tmp_path / "profile-2", tmp_path / "unrelated"
    for d in (old, keep, other):
        (d / "Default").mkdir(parents=True)
        (d / "Default" / "Cookies").write_text("x")
    assert player.remove_old_profiles(tmp_path, keep) == 1
    assert not old.exists() and keep.exists() and other.exists()  # only the bot's own earlier profiles go


async def test_opening_a_window_clears_the_profiles_of_earlier_windows(tmp_path):
    r = Rig(tmp_path)
    old = r.svc._player_dir / "profile-1000"
    (old / "Default").mkdir(parents=True)
    (old / "Default" / "Cookies").write_text("x")
    await r.svc.look_once()
    assert not old.exists()  # tens of megabytes per window would otherwise pile up


def test_the_reply_prompt_keeps_the_bot_out_of_politics():
    from app.ai.prompt_manager import SAFETY_PREAMBLE

    assert "Never take a side on politics, religion or a real person's controversy" in SAFETY_PREAMBLE and "neutral question" in SAFETY_PREAMBLE
