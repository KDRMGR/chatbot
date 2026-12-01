"""The launcher keeps GUY available (starts it, restarts it after a crash, not after a stop you asked for), starts it from the panel's Start
button, keeps the tunnel alive, and the database accepts every command the panel can send (it did not: 10 buttons were silently refused)."""
from __future__ import annotations

import asyncio
import pathlib
import re
import socket
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from app.launcher import BACKOFFS, MAX_CRASHES, Launcher, port_open
from app.relay.service import COMMANDS, ROLE_KINDS
from tests.supabase_fakes import STREAMER_ID
from tests.test_relay import rig as relay_rig

NOW = datetime(2026, 12, 1, 4, 0, 0, tzinfo=timezone.utc)
SCHEMA = pathlib.Path(__file__).resolve().parents[2] / "supabase" / "schema.sql"


# ---------------------------------------------------------------------------- the database must accept every command the code can send
def schema_kinds() -> set[str]:
    text = SCHEMA.read_text(encoding="utf-8")
    block = text[text.index("add constraint bot_commands_kind_check"):text.index("create index if not exists bot_commands_pending")]
    return set(re.findall(r"'([a-z_]+)'", block))


def test_every_command_kind_the_code_knows_is_allowed_by_the_database_schema():
    """A kind missing from the schema's list is refused by the DATABASE: the panel button for it silently does nothing (this happened)."""
    allowed = schema_kinds()
    known = set(COMMANDS) | set(ROLE_KINDS["admin"]) | set(ROLE_KINDS["streamer"])
    assert known <= allowed, f"not in the database's allowed list: {sorted(known - allowed)}"
    assert allowed <= known, f"in the database list but unknown to the bot: {sorted(allowed - known)}"
    assert {"start_bot", "set_language", "restart_bot", "set_vision"} <= allowed


def test_the_schema_has_one_kind_check_and_it_can_be_rerun():
    text = SCHEMA.read_text(encoding="utf-8")
    assert text.count("add constraint bot_commands_kind_check") == 1 and "drop constraint if exists bot_commands_kind_check" in text
    assert "check (kind in" not in text.split("create table if not exists public.bot_commands")[1].split(");")[0]  # not also inline


# ---------------------------------------------------------------------------- fakes
class Proc:
    def __init__(self) -> None:
        self.code: int | None = None
        self.terminated = False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        self.code = 1


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeClient:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.claimed: list[int] = []
        self.finished: list[tuple[int, str, dict]] = []
        self.status: list[dict] = []
        self.roles = {"admin-id": "admin", "streamer-id": "streamer"}
        self.fail = False

    async def pending_commands(self, limit=20):
        if self.fail:
            raise RuntimeError("supabase down")
        return list(self.rows)

    async def claim(self, cid):
        self.claimed.append(cid)
        return True

    async def finish(self, cid, status, result):
        self.finished.append((cid, status, result))
        self.rows = [r for r in self.rows if r["id"] != cid]

    async def role_of(self, uid):
        return self.roles.get(uid)

    async def publish_status(self, data):
        self.status.append(data)


def make(tmp_path, *, up=False, client=None, tunnel=False, provider="cloudflare", lookup=None, domain=""):
    clock = Clock()
    state = {"up": up}
    spawned: list[tuple[list[str], str]] = []
    procs: list[Proc] = []

    def spawn(args, cwd, log):
        spawned.append((args, str(log.name)))
        p = Proc()
        procs.append(p)
        return p

    async def sleep(seconds):
        clock.t += seconds
        if procs and not state["up"] and seconds == 2.0:
            pass

    fake_exe = tmp_path / "cloudflared.exe"
    fake_exe.write_text("x")
    launcher = Launcher(backend_dir=tmp_path, data_dir=tmp_path, log_dir=tmp_path / "logs", client=client, python="python.exe",
                        cloudflared=str(fake_exe) if tunnel and provider == "cloudflare" else None, manage_tunnel=tunnel,
                        ngrok=str(fake_exe) if tunnel and provider == "ngrok" else None, tunnel_provider=provider, ngrok_domain=domain,
                        agent_lookup=lookup, bot_up=lambda: state["up"], spawn=spawn, clock=clock, sleep=sleep, now=lambda: NOW)
    return SimpleNamespace(l=launcher, state=state, spawned=spawned, procs=procs, clock=clock, tmp=tmp_path)


# ---------------------------------------------------------------------------- keeping the bot alive
async def test_it_starts_the_bot_when_it_is_not_running_and_leaves_a_running_one_alone(tmp_path):
    r = make(tmp_path)
    await r.l.tick()
    assert r.spawned[0][0] == ["python.exe", "-m", "app.run"] and r.l.state == "starting"
    running = make(tmp_path, up=True)
    await running.l.tick()
    assert running.spawned == [] and running.l.state == "running"  # started by hand: adopted, not duplicated


async def test_it_never_uses_the_windowless_python_for_the_bot(tmp_path):
    assert Launcher(backend_dir=tmp_path, data_dir=tmp_path, log_dir=tmp_path)._python.endswith("python.exe")  # pythonw has no stderr: the bot would crash on restart


async def test_a_crash_is_restarted_after_a_pause_that_grows_and_a_healthy_spell_resets_it(tmp_path):
    r = make(tmp_path)
    await r.l.tick()
    r.procs[-1].code = 1  # crashed
    await r.l.tick()
    assert r.l.state == "crashed" and len(r.spawned) == 1
    r.clock.t += BACKOFFS[0] - 1
    await r.l.tick()
    assert len(r.spawned) == 1  # still waiting
    r.clock.t += 2
    await r.l.tick()
    assert len(r.spawned) == 2 and r.l.state == "starting"
    r.procs[-1].code = 1
    await r.l.tick()
    r.clock.t += BACKOFFS[0] + 1  # the first pause would be over by now ...
    await r.l.tick()
    assert len(r.spawned) == 2  # ... but the second crash waits longer
    r.clock.t += BACKOFFS[1]
    await r.l.tick()
    assert len(r.spawned) == 3  # the second pause was longer
    r.state["up"] = True
    r.clock.t += 200  # healthy for a while
    await r.l.tick()
    assert r.l.state == "running" and r.l.crashes == []


async def test_a_bot_that_keeps_crashing_is_given_up_on_until_you_press_start(tmp_path):
    r = make(tmp_path)
    await r.l.tick()
    for _ in range(MAX_CRASHES):
        r.procs[-1].code = 1
        await r.l.tick()
        r.clock.t += 130  # past the pause (10-120 s) but well inside the 10-minute window
        if r.l.state == "gave_up":
            break
        await r.l.tick()
    assert r.l.state == "gave_up"
    count = len(r.spawned)
    r.clock.t += 5000
    await r.l.tick()
    assert len(r.spawned) == count  # no endless loop


async def test_a_bot_you_stopped_on_purpose_is_not_started_again(tmp_path):
    r = make(tmp_path)
    await r.l.tick()
    r.procs[-1].code = 0  # the panel's Shut down: a clean exit
    await r.l.tick()
    assert r.l.state == "stopped"
    r.clock.t += 1000
    await r.l.tick()
    assert len(r.spawned) == 1


async def test_a_bot_that_restarts_itself_is_not_mistaken_for_a_crash(tmp_path):
    r = make(tmp_path)
    await r.l.tick()
    r.state["up"] = True
    await r.l.tick()
    assert r.l.state == "running"
    r.state["up"] = False  # in-app restart: the port closes for a few seconds, the process lives on
    await r.l.tick()
    assert r.l.state == "starting" and len(r.spawned) == 1
    r.state["up"] = True
    await r.l.tick()
    assert r.l.state == "running"


async def test_a_bot_started_by_hand_that_goes_away_gets_a_minute_before_it_is_called_stopped(tmp_path):
    from app.launcher import ADOPTED_GRACE_S

    r = make(tmp_path, up=True)
    await r.l.tick()
    assert r.l.state == "running"
    r.state["up"] = False  # the panel's Restart: the port closes for a few seconds
    await r.l.tick()
    assert r.l.state == "starting" and r.spawned == []
    r.clock.t += ADOPTED_GRACE_S / 2
    await r.l.tick()
    assert r.l.state == "starting" and r.spawned == []
    r.state["up"] = True  # it came back
    await r.l.tick()
    assert r.l.state == "running"
    r.state["up"] = False  # now it really went away (Shut down)
    await r.l.tick()
    r.clock.t += ADOPTED_GRACE_S + 1
    await r.l.tick()
    assert r.l.state == "stopped" and r.spawned == []  # never started behind your back


# ---------------------------------------------------------------------------- the panel's Start button
def start_row(cid=1, by="admin-id", kind="start_bot", age_s=5):
    return {"id": cid, "kind": kind, "created_by": by, "payload": {}, "created_at": (NOW - timedelta(seconds=age_s)).isoformat()}


async def test_the_start_button_starts_a_stopped_bot_and_reports_back(tmp_path):
    client = FakeClient()
    r = make(tmp_path, client=client)
    await r.l.tick()
    r.procs[-1].code = 0
    await r.l.tick()
    assert r.l.state == "stopped"
    client.rows = [start_row()]
    real_sleep = r.l._sleep

    async def bring_it_up(seconds):
        r.state["up"] = True  # the bot comes up while the launcher waits
        await real_sleep(seconds)

    r.l._sleep = bring_it_up
    await r.l.handle_commands()
    assert len(r.spawned) == 2 and client.finished == [(1, "done", {"ok": True, "started": True})]


async def test_pressing_start_while_the_bot_is_still_booting_waits_for_it_and_never_starts_a_second(tmp_path):
    client = FakeClient()
    r = make(tmp_path, client=client)
    await r.l.tick()  # the launcher started the bot; its port is not open yet
    assert len(r.spawned) == 1 and r.procs[0].poll() is None
    client.rows = [start_row()]
    real_sleep = r.l._sleep

    async def bring_it_up(seconds):
        r.state["up"] = True
        await real_sleep(seconds)

    r.l._sleep = bring_it_up
    await r.l.handle_commands()
    assert len(r.spawned) == 1 and client.finished == [(1, "done", {"ok": True, "started": True})]


async def test_pressing_start_while_a_hand_started_bot_restarts_itself_waits_instead_of_starting_a_twin(tmp_path):
    client = FakeClient()
    r = make(tmp_path, up=True, client=client)
    await r.l.tick()
    r.state["up"] = False
    await r.l.tick()  # restarting: the launcher is in its minute of grace
    client.rows = [start_row()]
    real_sleep = r.l._sleep

    async def it_comes_back(seconds):
        r.state["up"] = True
        await real_sleep(seconds)

    r.l._sleep = it_comes_back
    await r.l.handle_commands()
    assert r.spawned == [] and client.finished[0][1] == "done"


async def test_a_start_that_never_comes_up_is_reported_as_failed(tmp_path):
    client = FakeClient()
    r = make(tmp_path, client=client)
    client.rows = [start_row()]
    await r.l.handle_commands()
    assert client.finished[0][1] == "failed" and "launcher.log" in client.finished[0][2]["error"]


async def test_start_is_refused_for_anyone_but_an_admin_and_answered_when_already_running(tmp_path):
    client = FakeClient()
    r = make(tmp_path, client=client)
    client.rows = [start_row(1, by="streamer-id"), start_row(2, by="nobody")]
    await r.l.handle_commands()
    assert [f[1] for f in client.finished] == ["rejected", "rejected"] and r.spawned == []
    r.state["up"] = True
    client.rows = [start_row(3)]
    await r.l.handle_commands()
    assert client.finished[-1] == (3, "done", {"ok": True, "already_running": True}) and r.spawned == []


async def test_a_start_pressed_while_the_pc_was_off_is_never_run_later(tmp_path):
    client = FakeClient()
    r = make(tmp_path, client=client)
    client.rows = [start_row(1, age_s=3600), {"id": 2, "kind": "start_bot", "created_by": "admin-id", "payload": {}}]  # an hour old; no timestamp
    await r.l.handle_commands()
    assert [f[1] for f in client.finished] == ["rejected", "rejected"] and r.spawned == []
    assert "too old" in client.finished[0][2]["error"]


async def test_the_launcher_only_touches_start_commands(tmp_path):
    client = FakeClient()
    r = make(tmp_path, client=client)
    client.rows = [start_row(1, kind="pause"), start_row(2, kind="set_language"), start_row(3, kind="say")]
    await r.l.handle_commands()
    assert client.claimed == [] and client.finished == []  # those belong to the bot's own relay


async def test_a_panel_link_problem_never_stops_the_bot_from_being_kept_alive(tmp_path):
    client = FakeClient()
    client.fail = True
    r = make(tmp_path, client=client)
    await r.l.tick()
    assert len(r.spawned) == 1  # it still started the bot


async def test_while_the_bot_is_down_the_panel_is_told_and_while_it_is_up_the_launcher_stays_quiet(tmp_path):
    client = FakeClient()
    r = make(tmp_path, client=client)
    await r.l.tick()
    assert client.status[-1]["launcher"]["state"] == "starting" and "status" not in client.status[-1]
    await r.l.tick()
    assert len(client.status) == 1  # throttled to one every 10 seconds
    r.clock.t += 11
    r.procs[-1].code = 0
    await r.l.tick()
    assert client.status[-1]["launcher"]["state"] == "stopped" and "press Start" in client.status[-1]["launcher"]["message"]
    r.state["up"] = True
    r.clock.t += 11
    n = len(client.status)
    await r.l.tick()
    assert len(client.status) == n  # the bot publishes the real status itself


# ---------------------------------------------------------------------------- the tunnel
async def test_the_tunnel_is_started_its_address_saved_and_a_deleted_tunnel_replaced(tmp_path):
    r = make(tmp_path, up=True, tunnel=True)
    await r.l.tick()
    tunnel_calls = [s for s in r.spawned if "cloudflared" in s[0][0]]
    assert tunnel_calls and "--url" in tunnel_calls[0][0] and "http://127.0.0.1:8787" in tunnel_calls[0][0]
    log = r.tmp / "logs" / "cloudflared.log"
    # cloudflared prints the address near the START of its log, followed by kilobytes of connection checks (a real one is ~7 KB)
    nl = chr(10)
    checks = ('{"level":"info","component":"TCP Connectivity","status":"pass","details":"HTTP/2 connection successful"}' + nl) * 120
    log.write_text('{"message":"|  https://alpha-beta-gamma.trycloudflare.com   |"}' + nl + checks, encoding="utf-8")
    assert len(log.read_text()) > 10000
    await r.l.tick()
    assert r.l.tunnel_url == "https://alpha-beta-gamma.trycloudflare.com"
    assert (r.tmp / "tunnel_url.txt").read_text().strip() == "https://alpha-beta-gamma.trycloudflare.com"
    before = len([s for s in r.spawned if "cloudflared" in s[0][0]])
    log.write_text(log.read_text() + "ERR Register tunnel error from server side: Unauthorized: Tunnel not found" + nl, encoding="utf-8")
    await r.l.tick()  # Cloudflare deleted it (it did, after 6 days): a new one is started
    assert len([s for s in r.spawned if "cloudflared" in s[0][0]]) == before + 1 and r.l.tunnel_url is None


async def test_no_tunnel_is_started_when_it_is_not_wanted_or_cloudflared_is_missing(tmp_path):
    r = make(tmp_path, up=True, tunnel=False)
    await r.l.tick()
    assert not [s for s in r.spawned if "cloudflared" in s[0][0]]
    missing = make(tmp_path, up=True)
    missing.l._manage_tunnel, missing.l._cloudflared = True, str(tmp_path / "nope.exe")
    await missing.l.tick()
    assert not [s for s in missing.spawned if "cloudflared" in s[0][0]]


def test_the_port_check_sees_a_real_listener():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()
    port = s.getsockname()[1]
    assert port_open("127.0.0.1", port)
    s.close()
    assert not port_open("127.0.0.1", port, timeout=0.3)


# ---------------------------------------------------------------------------- the bot's side of the Start button
async def test_pressing_start_while_the_bot_is_running_is_answered_by_the_bot(make_app_client):
    fake, svc, app, client, _ = await relay_rig(make_app_client)
    ok = fake.add_command("start_bot")
    by_streamer = fake.add_command("start_bot", by=STREAMER_ID)
    await svc.process_commands()
    assert fake.command(ok)["status"] == "done" and fake.command(ok)["result"]["already_running"] is True
    assert fake.command(by_streamer)["status"] == "rejected"


async def test_the_published_status_carries_the_tunnel_address_when_the_launcher_wrote_one(make_app_client, tmp_path):
    fake, svc, app, client, _ = await relay_rig(make_app_client)
    assert (await svc.build_status())["tunnel_url"] is None
    (svc._s.data_dir).mkdir(parents=True, exist_ok=True)
    (svc._s.data_dir / "tunnel_url.txt").write_text("https://alpha-beta-gamma.trycloudflare.com\
", encoding="utf-8")
    assert (await svc.build_status())["tunnel_url"] == "https://alpha-beta-gamma.trycloudflare.com"
    (svc._s.data_dir / "tunnel_url.txt").write_text("https://evil.example/x\
", encoding="utf-8")
    assert (await svc.build_status())["tunnel_url"] is None  # only a Cloudflare quick-tunnel address is ever shown


# ---------------------------------------------------------------------------- ngrok: a free account's fixed address
async def test_ngrok_is_started_with_the_webhook_port_and_the_fixed_domain_and_its_address_is_taken_from_the_agent(tmp_path):
    answers = iter([None, "https://name.ngrok-free.dev"])  # asked from the tick after the spawn: the first answer is "not connected yet"
    asked: list[int] = []

    def lookup():
        asked.append(1)
        return next(answers, "https://name.ngrok-free.dev")

    r = make(tmp_path, up=True, tunnel=True, provider="ngrok", lookup=lookup, domain="name.ngrok-free.dev")
    await r.l.tick()
    args, log_name = next(s for s in r.spawned if "cloudflared.exe" in s[0][0])
    assert args[1:3] == ["http", "8787"] and args[args.index("--url") + 1] == "https://name.ngrok-free.dev" and "--log" in args and log_name == "ngrok.out.log"
    assert r.l.tunnel_url is None  # the agent is not connected yet: no address is invented
    await r.l.tick()
    assert r.l.tunnel_url is None
    await r.l.tick()
    assert r.l.tunnel_url == "https://name.ngrok-free.dev" and (r.tmp / "tunnel_url.txt").read_text().strip() == "https://name.ngrok-free.dev"
    n = len(asked)
    await r.l.tick()
    assert len(asked) == n  # once the address is known the agent is not asked again


async def test_without_a_domain_in_the_settings_ngrok_is_not_given_one(tmp_path):
    r = make(tmp_path, up=True, tunnel=True, provider="ngrok", lookup=lambda: None)
    await r.l.tick()
    assert "--url" not in next(s for s in r.spawned if "cloudflared.exe" in s[0][0])[0]


async def test_a_tunnel_program_that_exits_is_started_again_only_after_a_pause_and_its_address_is_dropped(tmp_path):
    """Without the pause a missing ngrok sign-in would start it again every 5 seconds."""
    from app.launcher import TUNNEL_RETRY_S

    r = make(tmp_path, up=True, tunnel=True, provider="ngrok", lookup=lambda: "https://name.ngrok-free.dev")
    await r.l.tick()
    await r.l.tick()
    assert r.l.tunnel_url and (r.tmp / "tunnel_url.txt").exists()
    tunnel_procs = lambda: [p for p, s in zip(r.procs, r.spawned) if "cloudflared.exe" in s[0][0]]  # noqa: E731
    tunnel_procs()[0].code = 1  # ngrok exited (for example: not signed in)
    await r.l.tick()
    assert r.l.tunnel_url is None and not (r.tmp / "tunnel_url.txt").exists()  # the panel must not show an address that no longer works
    assert len(tunnel_procs()) == 1
    r.clock.t += TUNNEL_RETRY_S - 1
    await r.l.tick()
    assert len(tunnel_procs()) == 1  # still waiting
    r.clock.t += 2
    await r.l.tick()
    assert len(tunnel_procs()) == 2


def test_the_agents_answer_is_checked_before_it_is_trusted_and_the_panel_only_shows_known_hosts():
    from app.launcher import NGROK_URL_RE, ngrok_public_url

    assert ngrok_public_url("http://127.0.0.1:1/api/tunnels", timeout=0.3) is None  # no agent running: no address
    assert NGROK_URL_RE.fullmatch("https://name.ngrok-free.dev") and not NGROK_URL_RE.fullmatch("http://name.ngrok-free.dev")
    assert not NGROK_URL_RE.fullmatch("https://name.ngrok-free.dev/path") and not NGROK_URL_RE.fullmatch("https://evil .com")


async def test_the_status_shows_an_ngrok_address_and_still_refuses_unknown_hosts(make_app_client):
    fake, svc, app, client, _ = await relay_rig(make_app_client)
    svc._s.data_dir.mkdir(parents=True, exist_ok=True)
    for text, shown in (("https://name.ngrok-free.dev", "https://name.ngrok-free.dev"), ("https://a-b.ngrok.app", "https://a-b.ngrok.app"),
                        ("https://evil.example.com", None), ("https://ngrok-free.dev.evil.com", None), ("http://name.ngrok-free.dev", None)):
        (svc._s.data_dir / "tunnel_url.txt").write_text(text + chr(10), encoding="utf-8")
        assert (await svc.build_status())["tunnel_url"] == shown, text


def test_the_tunnel_settings_are_checked(tmp_path):
    import pytest as _pytest

    from app.config import Settings

    assert Settings(state_dir=tmp_path).tunnel_provider == "cloudflare"
    assert Settings(state_dir=tmp_path, tunnel_provider="ngrok", ngrok_domain="name.ngrok-free.dev").ngrok_domain == "name.ngrok-free.dev"
    for bad in ({"tunnel_provider": "frp"}, {"ngrok_domain": "https://name.ngrok-free.dev"}, {"ngrok_domain": "a b"}, {"ngrok_domain": "x/y"}):
        with _pytest.raises(ValueError):
            Settings(state_dir=tmp_path, **bad)
