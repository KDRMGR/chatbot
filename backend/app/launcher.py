"""The launcher: a tiny program that runs from Windows login and keeps GUY available, so the panel can start it.

A web page cannot start a program that is not running. This launcher is the part that always is (Task Scheduler runs it at login):
  * it starts the bot if it is not running, and starts it again if it CRASHES (exit code other than 0) after a pause that grows, giving
    up after 5 crashes in 10 minutes so a broken bot cannot loop forever;
  * a bot you stopped on purpose (exit code 0: the panel's "Shut down") is NOT restarted: it waits for you;
  * it watches the panel's commands, and when an admin presses "Start GUY" (``start_bot``) while the bot is down it starts it. While the
    bot is down it tells the panel it is waiting (a small status in the same place the bot normally publishes to), so the panel can
    show a Start button instead of just "offline". When the bot is up, the bot's own relay answers ``start_bot`` ("already running");
  * it keeps the Cloudflare quick tunnel alive (Kick's chat reaches the bot through it) and restarts it when Cloudflare has deleted it
    ("Tunnel not found", which happened after 6 days), and writes the current address to ``tunnel_url.txt`` so the panel can show it.
    A quick tunnel's address changes every time: it still has to be pasted into Kick's developer settings. A permanent address needs a
    Cloudflare account and a domain.

It uses the bot's own Supabase login (``scripts\\relay_login.py``), only reads/claims ``start_bot`` commands, and logs to
``%LOCALAPPDATA%\\stealthbot\\logs\\launcher.log``. Run it with ``python -m app.launcher`` in the ``backend`` folder.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger("launcher")
CREATE_NO_WINDOW = 0x08000000
LOOP_S = 5.0
STATUS_EVERY_S = 10.0
START_WAIT_S = 90.0
MAX_CRASHES = 5
ADOPTED_GRACE_S = 60.0  # a bot started by hand that goes away may be restarting itself (the panel's Restart): do not call it stopped for a minute
CRASH_WINDOW_S = 600.0
BACKOFFS = (10.0, 30.0, 60.0, 120.0, 300.0)
TUNNEL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
TUNNEL_DEAD = ("Tunnel not found", "Unauthorized")
TUNNEL_RETRY_S = 30.0  # a tunnel program that exits is started again after this pause (not every 5 seconds: a missing sign-in would loop)
NGROK_AGENT_API = "http://127.0.0.1:4040/api/tunnels"
NGROK_URL_RE = re.compile(r"https://[a-z0-9][a-z0-9.-]{1,98}[a-z0-9]")


def _parse_time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def find_ngrok() -> str | None:
    """Where ngrok is installed (winget puts it in its Packages folder and a link in WinGet\\Links), or None."""
    local = os.environ.get("LOCALAPPDATA")
    if local:
        own = Path(local) / "stealthbot" / "bin" / "ngrok.exe"  # a copy kept for the bot, so it does not depend on where a download lives
        if own.exists():
            return str(own)
    found = shutil.which("ngrok")
    if found:
        return found
    if local:
        winget = Path(local) / "Microsoft" / "WinGet"
        for candidate in (winget / "Links" / "ngrok.exe", *sorted((winget / "Packages").glob("Ngrok.Ngrok*/ngrok.exe"))):
            if candidate.exists():
                return str(candidate)
    return None


def ngrok_public_url(api: str = NGROK_AGENT_API, timeout: float = 2.0) -> str | None:
    """The https address the local ngrok agent is serving, from the agent's own local API (``GET /api/tunnels``), or None."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # a local call: never through a proxy
    try:
        with opener.open(api, timeout=timeout) as resp:
            data = json.loads(resp.read(200_000))
    except (OSError, ValueError):
        return None
    for tunnel in data.get("tunnels", []) if isinstance(data, dict) else []:
        url = tunnel.get("public_url") if isinstance(tunnel, dict) else None
        if isinstance(url, str) and NGROK_URL_RE.fullmatch(url):
            return url
    return None


def port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class Launcher:
    def __init__(
        self, *, host: str = "127.0.0.1", port: int = 8000, backend_dir: Path, data_dir: Path, log_dir: Path, client: Any = None,
        python: str | None = None, cloudflared: str | None = None, tunnel_port: int = 8787, manage_tunnel: bool = True, max_age_s: float = 300.0,
        bot_up: Callable[[], bool] | None = None, spawn: Callable[[list[str], Path, Path], Any] | None = None,
        clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        tunnel_provider: str = "cloudflare", ngrok: str | None = None, ngrok_domain: str = "",
        agent_lookup: Callable[[], str | None] | None = None,
    ) -> None:
        self._host, self._port, self._backend, self._data, self._logs = host, port, backend_dir, data_dir, log_dir
        self._client = client
        self._python = python or str(Path(sys.executable).with_name("python.exe"))  # never pythonw: the bot prints to stderr
        self._cloudflared, self._tunnel_port, self._manage_tunnel = cloudflared, tunnel_port, manage_tunnel
        self._bot_up = bot_up or (lambda: port_open(host, port))
        self._spawn = spawn or self._spawn_process
        self._clock, self._sleep, self._now = clock, sleep, now
        self._max_age_s = max_age_s
        self.child: Any = None
        self.state = "booting"  # booting | running | starting | stopped | crashed | gave_up
        self.crashes: list[float] = []
        self._restart_at = 0.0
        self._started_at = 0.0
        self._lost_at = 0.0
        self.tunnel: Any = None
        self.tunnel_url: str | None = None
        self._provider, self._ngrok, self._ngrok_domain = tunnel_provider, ngrok, ngrok_domain
        self._agent_lookup = agent_lookup or ngrok_public_url
        self._tunnel_retry_at = 0.0
        self._tunnel_log = log_dir / ("ngrok.log" if tunnel_provider == "ngrok" else "cloudflared.log")
        self._last_status = float("-inf")
        self.handled = 0

    # ------------------------------------------------------------------ processes
    @staticmethod
    def _spawn_process(args: list[str], cwd: Path, log_file: Path) -> Any:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        out = open(log_file, "ab")  # noqa: SIM115 - handed to the child, which keeps it for its whole life
        return subprocess.Popen(args, cwd=str(cwd), stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)

    def start_bot(self, reason: str) -> None:
        logger.info("Starting the bot (%s)", reason)
        self.child = self._spawn([self._python, "-m", "app.run"], self._backend, self._logs / "bot.out.log")
        self._started_at = self._clock()
        self.state = "starting"

    # ------------------------------------------------------------------ keeping the bot alive
    async def check_bot(self) -> None:
        now = self._clock()
        up = await asyncio.to_thread(self._bot_up)
        if up:
            self.state = "running"
            if self.child is not None and now - self._started_at > 120:
                self.crashes.clear()  # it has been healthy for a while
            return
        if self.child is not None:
            code = self.child.poll()
            if code is None:
                if self.state == "running":  # it was up and the port closed: it is shutting down or restarting itself
                    self.state = "starting"
                return
            self.child = None
            if code == 0:
                self.state = "stopped"  # you stopped it on purpose: wait for Start
                logger.info("The bot stopped on request; waiting for a start command")
                return
            self.crashes = [t for t in self.crashes if now - t < CRASH_WINDOW_S] + [now]
            logger.warning("The bot exited with code %s (crash %d in the last %d s)", code, len(self.crashes), CRASH_WINDOW_S)
            if len(self.crashes) >= MAX_CRASHES:
                self.state = "gave_up"
                return
            self.state = "crashed"
            self._restart_at = now + BACKOFFS[min(len(self.crashes) - 1, len(BACKOFFS) - 1)]
            return
        if self.state == "booting":
            self.start_bot("the launcher started and the bot was not running")
        elif self.state == "crashed" and now >= self._restart_at:
            self.start_bot("restarting after a crash")
        elif self.state == "running":
            self.state = "starting"  # a bot we did not start went away: it may be restarting itself, so give it a minute before saying stopped
            self._lost_at = now
        elif self.state == "starting" and now - self._lost_at > ADOPTED_GRACE_S:
            self.state = "stopped"

    # ------------------------------------------------------------------ the tunnel
    def _tunnel_text(self) -> str:
        try:
            return self._tunnel_log.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return ""

    def _tunnel_exe(self) -> str | None:
        return self._ngrok if self._provider == "ngrok" else self._cloudflared

    def _set_url(self, url: str) -> None:
        self.tunnel_url = url
        (self._data / "tunnel_url.txt").write_text(url + "\n", encoding="utf-8")
        logger.info("Tunnel address: %s", url)

    def _drop_url(self) -> None:
        """No tunnel, no address: the panel must not keep showing one that no longer reaches the bot."""
        self.tunnel_url = None
        try:
            (self._data / "tunnel_url.txt").unlink()
        except OSError:
            pass

    async def check_tunnel(self) -> None:
        exe = self._tunnel_exe()
        if not self._manage_tunnel or not exe or not Path(exe).exists():
            return
        now = self._clock()
        if self.tunnel is not None and self.tunnel.poll() is not None:
            code = self.tunnel.poll()
            logger.warning("The %s program exited (code %s): trying again in %d s; its log is %s", self._provider, code, TUNNEL_RETRY_S, self._tunnel_log)
            self.tunnel = None
            self._drop_url()
            self._tunnel_retry_at = now + TUNNEL_RETRY_S
        if self.tunnel is not None:
            if self._provider == "ngrok":
                if self.tunnel_url is None:  # the agent tells its address through its local API once it is connected
                    url = await asyncio.to_thread(self._agent_lookup)
                    if url:
                        self._set_url(url)
                return
            text = self._tunnel_text()
            tail = text[-6000:].splitlines()[-6:]
            if any(marker in line for line in tail for marker in TUNNEL_DEAD):  # Cloudflare deleted it: a new one gets a new address
                logger.warning("The tunnel was deleted by Cloudflare: starting a new one")
                self.tunnel.terminate()
                self.tunnel = None
            else:
                # The address is printed near the START of cloudflared's log, followed by kilobytes of connection checks: look at the
                # beginning, never only at the tail.
                match = TUNNEL_RE.findall(text[:60000])
                if match and match[0] != self.tunnel_url:
                    self._set_url(match[0])
                return
        if now < self._tunnel_retry_at:
            return
        self._drop_url()
        try:
            self._tunnel_log.unlink()
        except OSError:
            pass
        self._logs.mkdir(parents=True, exist_ok=True)
        if self._provider == "ngrok":
            args = [exe, "http", str(self._tunnel_port), "--log", str(self._tunnel_log), "--log-format", "json"]
            if self._ngrok_domain:
                args += ["--url", f"https://{self._ngrok_domain}"]  # current agents (3.36): --url; the old --domain flag is gone
            self.tunnel = self._spawn(args, self._backend, self._logs / "ngrok.out.log")
        else:
            self.tunnel = self._spawn([exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self._tunnel_port}",
                                       "--logfile", str(self._tunnel_log)], self._backend, self._logs / "cloudflared.out.log")

    # ------------------------------------------------------------------ the panel's Start button
    async def handle_commands(self) -> None:
        if self._client is None:
            return
        for row in await self._client.pending_commands(20):
            if row.get("kind") != "start_bot" or not isinstance(row.get("id"), int):
                continue  # everything else belongs to the bot's own relay
            if not await self._client.claim(row["id"]):
                continue
            self.handled += 1
            created = _parse_time(row.get("created_at"))
            if created is None or (self._now() - created).total_seconds() > self._max_age_s:  # pressed while the PC was off: never act on it later
                await self._client.finish(row["id"], "rejected", {"error": "the command was too old to run safely (sent while the launcher was away)"})
                continue
            role = await self._client.role_of(str(row.get("created_by") or "")) if row.get("created_by") else None
            if role != "admin":
                await self._client.finish(row["id"], "rejected", {"error": "only an admin can start GUY"})
                continue
            if await asyncio.to_thread(self._bot_up):
                await self._client.finish(row["id"], "done", {"ok": True, "already_running": True})
                continue
            if self.child is not None and self.child.poll() is None:
                pass  # it is already starting (we started it): wait for that one, never start a second
            elif self.child is None and self.state == "starting":
                await self._wait_up(ADOPTED_GRACE_S)  # a bot we adopted that is restarting itself
                if not await asyncio.to_thread(self._bot_up):
                    self.crashes.clear()
                    self.start_bot("the Start button in the panel")
            else:
                self.crashes.clear()
                self.start_bot("the Start button in the panel")
            await self._wait_up(START_WAIT_S)
            ok = await asyncio.to_thread(self._bot_up)
            await self._client.finish(row["id"], "done" if ok else "failed",
                                      {"ok": ok, "started": ok, **({} if ok else {"error": "the bot did not come up: see launcher.log in the logs folder"})})

    async def _wait_up(self, seconds: float) -> None:
        deadline = self._clock() + seconds
        while self._clock() < deadline and not await asyncio.to_thread(self._bot_up):
            if self.child is not None and self.child.poll() is not None:
                break  # the bot we started has already exited: waiting longer will not help
            await self._sleep(2.0)

    async def publish_status(self) -> None:
        """While the bot is down, say so in the panel (the bot publishes the real status itself when it is up)."""
        if self._client is None or self.state == "running" or self._clock() - self._last_status < STATUS_EVERY_S:
            return
        self._last_status = self._clock()
        messages = {"booting": "the launcher has just started", "starting": "GUY is starting", "stopped": "GUY is stopped: press Start",
                    "crashed": "GUY crashed and will be restarted automatically", "gave_up": "GUY keeps crashing: press Start to try again, or look at the logs"}
        await self._client.publish_status({"v": 1, "published_at": self._now().isoformat(), "launcher": {
            "state": self.state, "message": messages.get(self.state, self.state), "crashes": len(self.crashes), "tunnel_url": self.tunnel_url}})

    # ------------------------------------------------------------------ the loop
    async def tick(self) -> None:
        await self.check_bot()
        await self.check_tunnel()
        try:
            await self.handle_commands()
            await self.publish_status()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the panel link may be down; keeping the bot alive does not depend on it
            logger.warning("panel link problem: %s", exc.__class__.__name__)

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the launcher must never stop
                logger.exception("launcher loop error")
            await self._sleep(LOOP_S)


async def amain() -> int:
    from .config import load_settings
    from .relay.supabase import SupabaseClient
    from .security.credential_store import CredentialStore

    settings = load_settings()
    settings.ensure_dirs()
    assert settings.data_dir is not None and settings.log_dir is not None
    logging.basicConfig(filename=str(settings.log_dir / "launcher.log"), level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per poll every 5 seconds would be megabytes a day
    client = None
    if settings.supabase_url and settings.supabase_publishable_key:
        client = SupabaseClient(settings.supabase_url, settings.supabase_publishable_key, CredentialStore(settings.data_dir))
    cloudflared = r"C:\Program Files (x86)\cloudflared\cloudflared.exe"
    launcher = Launcher(host=settings.host, port=settings.port, backend_dir=Path(__file__).resolve().parents[1], data_dir=settings.data_dir,
                        log_dir=settings.log_dir, client=client, cloudflared=cloudflared, tunnel_port=settings.kick_webhook_port,
                        manage_tunnel=settings.kick_enabled, max_age_s=settings.relay_command_max_age_s,
                        tunnel_provider=settings.tunnel_provider, ngrok=find_ngrok(), ngrok_domain=settings.ngrok_domain)
    logger.info("Tunnel program: %s", settings.tunnel_provider)
    logger.info("Launcher started")
    await launcher.run()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(amain()))
    except Exception:  # noqa: BLE001 - under pythonw there is no console: a start-up failure (a broken .env) would vanish without a trace
        import traceback

        crash = Path.home() / "AppData" / "Local" / "stealthbot" / "logs" / "launcher.crash.log"
        crash.parent.mkdir(parents=True, exist_ok=True)
        crash.write_text(traceback.format_exc(), encoding="utf-8")
        raise
