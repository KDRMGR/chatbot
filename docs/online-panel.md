# Online panel through Supabase (Vercel-hosted web page, login with roles)

**Status (2026-11-22):**
- **Done and verified live:** the schema is applied to the Supabase project `chatbot` (3 tables, row-level security, grants); sign-ups
  are switched off and passwords need 12+ characters; the bot's own login (role `bot`) exists and is stored encrypted on this PC; the
  relay runs inside the bot and is connected (status published every 3 s). A live test with three throwaway users (admin, streamer,
  stranger; deleted afterwards) passed **22 of 22** checks: who can read/send/forge what, and a real round trip through the running bot.
- **Built and tested locally (not deployed):** the web page in `web/` (no libraries): sign-in, invite/password-reset link, status,
  controls, approvals, streams, topic, live chat, command log, hold-to-speak card. Tested in a browser against a local fake of Supabase.
- **Deployed:** the page is live on Vercel (`chatbot-ruddy-zeta-51.vercel.app`, project root `web`, security headers verified) and
  Supabase's site address and redirect allow-list point at it.
- **Hold-to-speak:** decided and built (see below); not yet tried with a real microphone.
- **NOT done:** the real admin and streamer logins (need their email addresses).

## Why a relay and not a tunnel
The control API stays **loopback only**. Nothing on your PC listens for the internet. Instead the bot calls **out** to Supabase:

```
 web panel (Vercel, static page)  --login-->  Supabase Auth
        |  insert a command / read the status               ^
        v                                                    |  the bot signs in as its OWN limited user (role "bot")
   Supabase tables  <---------- publishes status, takes commands, writes the result ---------- bot on your PC
```

If Supabase or the internet is down, the bot keeps chatting and the local dashboard keeps working; only the online panel is out.

## Roles (who can do what, enforced by the database, then again by the bot)
| Role | Can | Cannot |
|---|---|---|
| **admin** (you) | read the live status; send any control command (pause/resume, approval, streams, topic, ...) | - |
| **streamer** | read the live status; send **only `say`** (hold-to-speak) | anything else, even if sent |
| **bot** (the bot's own login) | write the status; claim and finish commands; read profiles | read secrets, send commands, change roles |
| anyone else (no profile) | nothing | everything |

Roles live in `public.profiles`, which **nobody can change through the API** (no insert/update/delete policy): only the project owner
sets them. Signing up must be switched off in the project, so strangers cannot even create an account.

## What is built (backend, in this repository)
- `supabase/schema.sql`: tables `profiles`, `bot_status` (one row), `bot_commands` (the mailbox), row-level-security policies, column
  grants (a streamer can only write `kind` and `payload` of a new command), live updates. Safe to run twice.
- `backend/app/relay/supabase.py`: the bot's Supabase client (password sign-in, refresh, PostgREST). Holds **only the public key** and the
  bot user's login (encrypted with Windows DPAPI by `scripts\relay_login.py`). Tokens never appear in logs, errors or URLs.
- `backend/app/relay/service.py`: every 2 s it takes pending commands, every 3 s it publishes a snapshot (status, streams, topic, approvals,
  the last chat lines, relay health). A command is translated into a call to the bot's **own local API, in-process**, so every rule of the
  local dashboard (validation, limits, all-or-nothing settings) applies unchanged. It refuses a command that is too old (5 minutes), from a
  sender without a role, of a kind the sender's role may not run, or with fields it does not know; the refusal is written back.
- `GET /api/relay` on the local API shows the relay's state; the settings are `STEALTHBOT_RELAY_ENABLED`, `STEALTHBOT_SUPABASE_URL`,
  `STEALTHBOT_SUPABASE_PUBLISHABLE_KEY` (a powerful `service_role` / `sb_secret_` key pasted there by mistake is refused at start).

## Commands the panel can send (`kind`)
`pause`, `resume`, `set_approval`, `set_ai`, `set_proactive`, `approve`, `reject`, `select_stream`, `add_stream`, `update_stream`,
`remove_stream`, `stream_settings`, `set_topic` (also for another stream via `target_id`, and `news`), `set_language`, `set_vision`, `look_now`, `set_research`, `set_learning`, `rate_reply`, `forget`, `refresh_social`, `restart_bot`, `shutdown_bot`, `start_bot` (admin) and `say` (streamer/admin; voice replies are switched on).

**The database refuses any kind that is not in its list** (`bot_commands_kind_check` in `supabase/schema.sql`), and the panel button for it then silently does nothing. That list had stopped at the first 14 kinds, so the language menu, the eyes, thumbs, Restart and Shut down never worked online until it was widened. `tests/test_launcher.py` now fails if the code knows a kind the schema does not list (or the other way round). After adding a kind, run the `alter table ... add constraint bot_commands_kind_check` block of `schema.sql` in the Supabase SQL editor.

## Starting GUY from the panel (the launcher)
A web page cannot start a program that is not running, so a tiny **launcher** (`backend/app/launcher.py`) is the part that always is. It starts at Windows login (Task Scheduler: `scripts\autostart.ps1` registers it, `scripts\autostart.ps1 -Remove` removes it, no administrator rights needed) and:
* starts GUY when it is not running, and again after a **crash** (pauses of 10 s, 30 s, 1 min, 2 min, 5 min; it gives up after 5 crashes in 10 minutes and the panel says so). A GUY you stopped on purpose (the panel's **Shut down**) is left stopped;
* while GUY is down, tells the panel (in the same `bot_status` row GUY normally fills), so the big button becomes a blue **Start GUY** and the top says "stopped" or "starting" instead of just "offline". Press it: the launcher starts GUY (30 to 60 seconds, the AI model loads) and reports back. Admin only; a Start older than 5 minutes (pressed while the PC was off) is refused instead of firing later;
* keeps the Cloudflare quick tunnel alive for Kick (restarts it when Cloudflare deletes it) and writes its address to `tunnel_url.txt`; the panel's Status card shows **Kick address**, the line to paste into Kick's developer settings. A quick tunnel gets a **new address every time it starts**: a permanent one needs a Cloudflare account and a domain.

**A fixed address instead (ngrok, free):** set `STEALTHBOT_TUNNEL_PROVIDER=ngrok` (and, if you want it explicit, `STEALTHBOT_NGROK_DOMAIN=your-name.ngrok-free.dev`) in `backend\.env`. Every ngrok account, free ones included, has one static "dev domain" that does not change when ngrok restarts (ngrok's documentation, "Domains"), so Kick's webhook URL is typed once. Setup (your account, so the sign-up is yours): (1) sign up at ngrok.com (free) and download ngrok's own Windows agent (signed by ngrok, Inc.; **not** winget's `Ngrok.Ngrok`, which is stuck at 3.3.1: it cannot read the current `version: "3"` config and has no `--url` flag); (2) store your authtoken once with that agent: `ngrok config add-authtoken <your token>` (it goes into ngrok's own config file, `%LOCALAPPDATA%\ngrok\ngrok.yml`; the bot never reads it; the dashboard's copy button copies the whole command, so paste only the token after `add-authtoken`); (3) put a copy of `ngrok.exe` in `%LOCALAPPDATA%\stealthbot\bin\` (the launcher looks there first, then on PATH). The address is the dev domain shown on the ngrok dashboard. The launcher starts `ngrok http <webhook port> --url https://<your domain> --log ...`, reads the address from ngrok's local agent API (`http://127.0.0.1:4040/api/tunnels`, nothing is invented), writes it to `tunnel_url.txt` and the panel shows it. If ngrok exits (for example no token stored yet) the launcher waits 30 s before trying again, never every 5 s, and the panel stops showing an address that no longer works. The default stays `cloudflare` (a quick tunnel: no account, a new address at every start).

It logs to `%LOCALAPPDATA%\stealthbot\logs\launcher.log` (GUY's own output: `bot.out.log`). If the PC is off, asleep or offline, nothing can start GUY: the panel then says "nothing on the PC is answering".

## Hold-to-speak (built; the microphone itself is untested)
**Push-to-talk on the Space bar:** hold Space anywhere on the talk screen (/streamer) instead of the button. It never steals a space you are typing (text boxes, menus), ignores Ctrl/Alt combinations, and on the admin page only works when nothing else has the focus, so Space still presses a focused button there. Releasing the bar, switching tab or leaving the window ends it.
The streamer holds the button on the page and speaks; the browser's speech recognition turns it into text, which is sent as a `say`
command. **What the bot does with it (decided: "option b"):** the text goes through the normal pipeline as a message **from the
streamer** (not posted under any account), so the bot answers it in chat like part of a conversation: "I said it, the viewers heard me,
and the bot responded". Same filters, personalities, AI, output guard, rate limits, pause and approval as any viewer message; the only
difference is that the same-viewer cooldown does not apply to the streamer and the prompt tells the AI the words were spoken out loud.
The spoken line is also kept in the bot's short chat memory, so the next replies continue the conversation (Hinglish when
`STEALTHBOT_REPLY_LANGUAGE=hinglish`). The answer goes to the first connected platform (Kick, then YouTube). The page shows what
happened: answered, waiting for approval, paused, pacing itself, no stream connected. Switch it off with
`STEALTHBOT_RELAY_VOICE_ENABLED=false`. Code: `backend/app/relay/voice.py`. The browser sends the audio to its vendor's speech service
(local engines are blocked on this PC by Windows Smart App Control). Hindi (hi-IN) usually returns Devanagari text, which the AI
reads fine and answers in Hinglish.

## The web page (`web/`)
Plain HTML, CSS and JavaScript, **no libraries and no build step**; it talks to Supabase's documented Auth and REST endpoints. It is
meant for a strict security policy (`web/vercel.json`: scripts and styles only from the site itself, connections only to Supabase, no
framing, no referrer, microphone only for the site). Text from the database is put on the page as text, never as markup (tested with
an injected `<img onerror>` line). The only secrets in the browser are the signed-in user's own tokens, kept in `sessionStorage` (this
tab only). `web/config.js` holds the project address and the **publishable** key, which are public by design.

### Three pages, one per job
| Address | File | Who | What it shows |
|---|---|---|---|
| `/` | `web/index.html` | everyone | sign-in, "forgot password", and the "choose a new password" step of an email link. After signing in you are sent to the page for your role. |
| `/admin` | `web/admin.html` | **admin** only | **Header:** which stream the bot is in (LIVE/offline), its topic, the reply-language menu, pause/resume. **Which stream?:** one row per stream (live dot, its topic, "Use this stream" in one click, "Edit topic"), an "Automatic" row, and one box to paste a Kick or YouTube link. **What is the stream about?:** the topic of the chosen stream (game, search words, the Wikipedia note, the news headlines and where they came from, "Refresh headlines", your own note). Then status, switches, replies waiting for approval, live chat (with who wrote each reply), the talk box, the five characters, and your recent commands. |
| `/streamer` | `web/streamer.html` | **streamer**, and also admin | one big **Hold to speak** button, what the bot heard, "your conversation with the bot" (what you said and what it answered), status and live chat. Nothing else to touch. |

A streamer who opens `/admin` is sent to `/streamer`; a signed-in person who opens `/` is sent to their page; anyone not signed in
who opens `/admin` or `/streamer` is sent to `/`. An account with no row in `profiles` is signed out with "This account has no
access". **This routing is only convenience**: what a role may actually do is decided by the database policies and again by the bot
(`ROLE_KINDS`), so typing another address, or editing the page in the browser, gives a streamer nothing extra. Vercel serves the
extensionless addresses through `cleanUrls` in `web/vercel.json`. All three pages share `web/app.js`, which reads
`<body data-page="login|admin|streamer">`.

## Setup
1. **Done:** schema applied, sign-ups off, bot user created and stored (`scripts\relay_login.py`), relay switched on in `backend\.env`.
2. **Create the admin and streamer logins in the Supabase dashboard** (supabase.com/dashboard, project `chatbot`):
   - *Authentication > Users > Add user > Create new user*: the e-mail and password, **tick "Auto Confirm User"**, create. Do it once
     for the admin and once for the streamer.
   - The project requires passwords of **at least 12 characters** (set during setup). A shorter password is refused until you lower
     *Authentication > Sign In / Providers > Email > Minimum password length*. Short passwords are easy to guess and the page is
     reachable from the internet.
   - Use an address you own, or an `@example.com` one nobody can receive: on a public mail service the mailbox owner could use
     "Forgot password" on the page and take the login over.
   - Give each user a role (*SQL Editor*): nobody can change roles through the API, so without this a login has no access:
     ```sql
     insert into public.profiles (user_id, role) select id, 'admin' from auth.users where email = 'ADMIN-EMAIL'
       on conflict (user_id) do update set role = excluded.role;
     insert into public.profiles (user_id, role) select id, 'streamer' from auth.users where email = 'STREAMER-EMAIL'
       on conflict (user_id) do update set role = excluded.role;
     ```
   - Turn on two-factor for the admin if you can.
3. **Vercel:** import the GitHub repository, set **Root Directory = `web`**, Framework Preset = *Other*, no build command, then set
   Supabase's *Site URL* (and the redirect allow-list) to the Vercel address so email links return to the page.
4. **Rotate the Supabase personal access token** that was used for setup (it controls the whole account), and keep it out of OneDrive.

## Limits to know
- The status snapshot contains the recent chat lines (public chat, usernames and text) and is stored in your Supabase project: keep the
  project private and the sign-ups off. Finished commands are deleted after a day.
- A stolen **admin** login controls the bot (that is what admin means): turn on two-factor authentication for it.
- Latency is about 2-3 seconds (polling), fine for controls; hold-to-speak will feel slightly delayed.
