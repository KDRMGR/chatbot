"""The eyes look at ONE window you pick (by its handle, so a browser tab changing its title does not matter), never at the whole PC."""
from __future__ import annotations

import pytest

from app.vision.capture import CaptureError
from app.vision.service import CAPTION_PROMPT, describes_the_page
from tests.supabase_fakes import STREAMER_ID
from tests.test_relay import rig as relay_rig
from tests.test_vision import make


# ---------------------------------------------------------------------------- the service
async def test_a_picked_window_is_captured_by_its_handle_and_never_by_its_title():
    r = make(vision_window="")
    await r.svc.configure("screen", window_id=111)
    assert (r.svc.window_id, r.svc.window_pid, r.svc.window_app) == (111, 4242, "chrome.exe")
    assert await r.svc.look_once() is not None
    assert r.grabbed == [(111, 4242, 960)] and r.pictures == []  # by handle + program; the title (which changes per tab) is not used
    snap = r.svc.snapshot()
    assert snap["window_id"] == 111 and snap["window_title"] == "Live - Kick - Google Chrome" and snap["needs_window"] is False
    assert r.saved[-1] == {"source": "screen", "window": "", "window_id": 111, "window_pid": 4242,
                           "window_title": "Live - Kick - Google Chrome", "window_app": "chrome.exe", "ears": False}


async def test_picking_a_window_that_is_not_open_changes_nothing():
    r = make(vision_window="")
    await r.svc.configure("screen", window_id=111)
    with pytest.raises(ValueError, match="not open any more"):
        await r.svc.configure("obs", window_id=999)
    assert r.svc.source == "screen" and r.svc.window_id == 111  # not even the source changed: all or nothing


async def test_a_pick_can_be_forgotten_and_a_typed_title_and_a_pick_replace_each_other():
    r = make(vision_window="")
    await r.svc.configure("screen", window_id=222)
    await r.svc.configure(window="GTA")
    assert (r.svc.window_id, r.svc.window) == (0, "GTA")  # typing a title drops the pick
    await r.svc.configure(window_id=111)
    assert (r.svc.window_id, r.svc.window) == (111, "")  # picking drops the typed title
    await r.svc.configure(window_id=0)
    assert (r.svc.window_id, r.svc.window_title, r.svc.window_pid) == (0, "", 0)
    assert r.svc.snapshot()["needs_window"] is True


async def test_a_window_that_was_closed_is_reported_plainly_and_picking_another_recovers():
    r = make(vision_window="")
    await r.svc.configure("screen", window_id=111)

    def gone(hwnd, pid, width):
        raise CaptureError("the window you picked is closed: pick it again")

    r.svc._capture_window = gone
    assert await r.svc.look_once() is None
    snap = r.svc.snapshot()
    assert snap["state"] == "error" and "closed" in snap["error"]
    assert r.grabbed == [] and r.pictures == []  # and it did NOT fall back to the screen or to another window
    await r.svc.configure(window_id=222)  # picking again clears the error and the back-off at once
    assert r.svc.snapshot()["error"] is None and r.svc._failures == 0


async def test_the_pick_survives_a_restart_and_damaged_saved_values_do_not_stop_the_bot():
    r = make(vision_window="")
    await r.svc.configure("screen", window_id=111)
    fresh = make(vision_window="")
    fresh.svc.restore(r.saved[-1])
    assert (fresh.svc.window_id, fresh.svc.window_pid, fresh.svc.window_app) == (111, 4242, "chrome.exe")
    damaged = make(vision_window="")
    damaged.svc.restore({"source": "screen", "window_id": "x", "window_pid": None, "window_title": 5})
    assert (damaged.svc.window_id, damaged.svc.window_pid) == (0, 0) and damaged.svc.snapshot()["needs_window"] is True


async def test_the_window_list_comes_from_the_lister_only_when_asked_and_is_not_in_the_status():
    r = make(vision_window="")
    assert [w["id"] for w in await r.svc.windows()] == [111, 222]
    assert "windows" not in r.svc.snapshot()  # titles can be private: never part of what is polled and published


# ---------------------------------------------------------------------------- the chat on the page is not "what is on screen"
async def test_a_description_of_the_pages_chat_is_refused_so_the_bot_does_not_read_its_own_words_back():
    """A window showing Kick's page also shows the chat, which holds the bot's own lines. The eyes described them ("viewers excitedly discuss a
    speed record") and the bot then talked about speed records again, for days."""
    r = make(vision_window="")
    await r.svc.configure("screen", window_id=111)
    r.models.reply = "A streamer is watching a live GTA VI stream where viewers excitedly discuss a speed record break and the best getaway vehicle."
    assert await r.svc.look_once() is None
    snap = r.svc.snapshot()
    assert snap["state"] == "error" and "chat" in snap["error"] and snap["caption"] is None and r.ctx.screen_note == ""
    assert r.svc._delay() > 30  # and it does not keep trying at full speed
    r.models.reply = "A yellow pickup truck races along a highway at sunset while a police car follows."
    r.svc._failures = 0
    assert await r.svc.look_once() is not None and r.svc.snapshot()["state"] == "seeing"  # a description of the picture itself is fine
    for fine in ("Two knights fight a dragon on a castle wall.", "A person with headphones laughs in a small corner camera while a boss fight plays.",
                 "A race car drifts around a wet corner at night."):
        assert not describes_the_page(fine), fine
    for page in ("Viewers are discussing the game in the chat panel.", "A web page of the Kick streaming site.", "A YouTube video with comments below it."):
        assert describes_the_page(page), page


def test_the_caption_question_tells_the_model_to_ignore_the_page_and_the_chat():
    assert "ONLY what happens inside the video" in CAPTION_PROMPT and "ignore the chat panel" in CAPTION_PROMPT
    assert "never describe what viewers are saying" in CAPTION_PROMPT


# ---------------------------------------------------------------------------- the local API
async def test_the_api_lists_windows_and_accepts_only_a_real_handle(make_app_client):
    client, app = await make_app_client()
    vision = app.state.container.vision
    # a window whose handle is 1 exists, so JSON true (which Python also calls 1) is refused by the check itself, not by "no such window"
    vision._lister = lambda: [{"id": 111, "title": "Live - Chrome", "app": "chrome.exe", "browser": True}, {"id": 1, "title": "Other", "app": "x.exe", "browser": False}]
    vision._pid_of = lambda h: 4242
    listed = await client.post("/api/vision/windows")
    assert listed.status_code == 200 and listed.json()["windows"][0]["id"] == 111
    for bad in ({"window_id": "111"}, {"window_id": True}, {"window_id": -1}, {"window_id": 2**40}, {"window_id": 1.5}, {"window_id": 999}):
        assert (await client.post("/api/vision", json=bad)).status_code == 422, bad
    ok = await client.post("/api/vision", json={"source": "screen", "window_id": 111})
    assert ok.status_code == 200 and ok.json()["window_id"] == 111 and ok.json()["window_app"] == "chrome.exe"
    client.headers.pop("X-API-Key")
    assert (await client.post("/api/vision/windows")).status_code == 401  # titles are private: signed-in only


async def test_a_machine_that_cannot_list_windows_says_so_instead_of_crashing(make_app_client):
    client, app = await make_app_client()

    def cannot():
        raise CaptureError("window capture only works on Windows")

    app.state.container.vision._lister = cannot
    answer = await client.post("/api/vision/windows")
    assert answer.status_code == 422 and "only works on Windows" in str(answer.json())


# ---------------------------------------------------------------------------- the panel's commands
async def test_an_admin_can_list_and_pick_windows_through_the_relay_and_a_streamer_cannot(make_app_client):
    fake, svc, app, client, _ = await relay_rig(make_app_client)
    vision = app.state.container.vision
    many = [{"id": 1000 + i, "title": f"Window number {i} " + "x" * 60, "app": "chrome.exe", "browser": True} for i in range(30)]  # bigger than 1500 bytes
    vision._lister = lambda: many
    vision._pid_of = lambda h: 4242
    listing = fake.add_command("list_windows")
    pick = fake.add_command("set_vision", {"source": "screen", "window_id": 1003})
    bad = fake.add_command("set_vision", {"window_id": 5})
    streamer = fake.add_command("list_windows", by=STREAMER_ID)
    await svc.process_commands()
    got = fake.command(listing)
    assert got["status"] == "done" and len(got["result"]["response"]["windows"]) == 30  # the whole list reached the panel, not a truncated one
    assert fake.command(pick)["status"] == "done" and vision.window_id == 1003
    assert fake.command(bad)["status"] == "failed"
    assert fake.command(streamer)["status"] == "rejected"
    status = await svc.build_status()
    assert "windows" not in str(status["vision"]) and status["vision"]["window_id"] == 1003
