# Ely — your autonomous personal agent

**English** · [Français](README.fr.md)

**You talk to it, it acts.** Ely books a doctor's appointment, posts on LinkedIn or Facebook, writes and sends your
emails, adds a contact or an event, searches, compares, drafts documents… from your computer or your Android phone.
And **it doesn't stop until the goal is reached.**

![Ely: home screen, with its live browser on the right](docs/images/en/home.png)

Three watchwords: **efficiency, autonomy, performance.** Version 4 is a complete rewrite, following
[ElyAgent](https://github.com/franckolv-dev/ElyAgent)'s 3.1.0 (see the [changelog](CHANGELOG.md), in French): ~10,000
lines of Python and ~3,000 lines of interface, instead of the previous version's 240,000 lines and 9 Docker services.
One process, one SQLite database, zero services to maintain.

The interface is bilingual (English / French, formal "vous" by default), and Ely answers in your language.

![Settings → Profile: theme, language and form of address](docs/images/en/profile.png)

---

## What's new in 4.3

- **Safer for the family**: the home network stays closed even through a redirect, passwords and tokens are encrypted
  in the database, MCP tools are reserved to the administrator, and file uploads are capped. See [Security](#security).
- **Daily database backups**, plus one before each change Ely makes to its own code. See [Architecture](#architecture).
- **Routines that actually deliver**: a scheduled task can no longer end without acting or without sending the
  notification it promised. The local model goes first; if the result is rejected the escalation model takes over, and
  starts straight away next time if that keeps happening.
- **Sturdier every day**: an email cut off mid-send is never sent twice, reading an email no longer marks it as read,
  Google Calendar goes beyond 100 events, and long conversations load page by page.
- **Starts with your Mac, for real**: `./ely.sh service` now works when Ely lives in Documents, and says so if macOS
  blocks it.

### And in 4.2

- **The right effort in the right place**: reasoning effort is set per role (Medium or High). Everyday requests (news,
  emails…) no longer make the most powerful model think at length; escalation and self-improvement keep High effort.
  See [Multi-model](#multi-model-multi-user).
- **Every model of your ChatGPT plan** (GPT-6 Astra, Sol, Luna…), listed in `CHATGPT_MODELS`.
- **Ely has a GitHub account of its own**: improvements arrive as pull requests under that name, and Ely shows up
  among the repository's contributors. See [Self-improvement](#recursive-self-improvement).
- **Gmail holds up under load**: several tasks running in parallel no longer get turned away by Gmail.
- **Linux and Windows (WSL2)**: automatic start through systemd, and the steps explained. See
  [Getting started](#getting-started).

All the details in the [changelog](CHANGELOG.md) (in French).

---

## What you can ask

| You say… | Ely… |
|---|---|
| "Book me an appointment with a GP on Thursday, late afternoon" | opens Doctolib in its browser (with your session), picks the slot, books, adds the appointment and address to your calendar |
| "Post on LinkedIn about our new catalogue, with an image" | writes the post, generates the image, publishes (API or browser), checks it is live |
| "Add 'A day at the beach' at the start of this video and cut the last 3 seconds" | edits the video (text, cuts, effects, music; needs `ffmpeg`), checks the result, gets it ready to share to TikTok or Instagram |
| "Tell Paul Tuesday works for me" | finds Paul's email, writes the reply, sends it from your mailbox |
| "Add Marie Leroy, +33 6 12 34 56 78, she's my physiotherapist" | creates the contact, and remembers who Marie is |
| "Every Monday at 8 am, give me a rundown of my week's appointments" | schedules the task and sends you the result as a notification |
| "Compare these 3 quotes (attached PDFs) and make me an Excel table" | reads the PDFs, calculates, produces the file to download |
| "File this week's newsletters under the Reading label" | finds the emails, files them under the label (created if missing) |
| "Connect to my Home Assistant" (admin) | adds the MCP server: its tools become Ely's own |
| "Improve yourself to be faster on Doctolib" (admin) | analyses its failures, writes a skill or fixes its own code, tests, publishes the change as a GitHub pull request, redeploys |

---

## Getting started

### On a Mac, in one line

1. Open **Terminal**: `Cmd` + `Space`, type "Terminal", then `Return`.
2. Paste this line, then `Return`:

```bash
curl -fsSL https://raw.githubusercontent.com/franckolv-dev/ELY2/main/install.sh | bash
```

3. Your browser opens **http://localhost:8000**: create your account (the first one becomes the administrator), then
   choose the model Ely will think with: LM Studio, ChatGPT subscription or API key. A key is checked with the provider
   before it is saved, and Ely tries the model before saying it is ready: no need to open the `.env` file.

The installer ([`install.sh`](install.sh), read it first if you like) downloads Ely into `~/Ely`, installs what it needs
(Python, dependencies, the agent's browser), makes it start with your session and opens it in your browser. Allow a few
minutes, more if macOS first installs its developer tools. It never asks for your password. If another Ely installation
already starts with your session, it stops without touching anything and explains how to update or remove it; if port
8000 is used by another program, it picks another one and shows it.

**Updating Ely**: run the same line again, or `~/Ely/ely.sh update`. Prefer them to `git pull`: Ely sometimes changes
its own code (self-improvement), and `git pull` then refuses to reconcile the two histories; `update` keeps both its
improvements and yours, then restarts the service. The running version is shown at startup and in the account menu.

### What you still do by hand

- **Apple's developer tools**, if git is missing on the Mac: one macOS window to confirm ("Install"), while the
  installer waits.
- **The Chrome extension**, in developer mode until it is on the Chrome Web Store: three steps, see
  [Ely's browser](#elys-browser-your-chrome).
- **Gmail, Google Calendar, Contacts**: a Google OAuth client for each installation (`GOOGLE_CLIENT_ID` and
  `GOOGLE_CLIENT_SECRET` in `.env`), see [Connections](#connections).
- **Your phone**: an HTTPS address, most simply with Tailscale, see [From your Android phone](#from-your-android-phone).
- **The ChatGPT subscription**: `codex login` on the Mac before importing; the assistant shows both commands.

### Manual installation (Linux, WSL2, developers)

```bash
git clone https://github.com/franckolv-dev/ELY2.git
cd ELY2
./ely.sh            # installs everything on first run (Python, dependencies, Chromium), then starts
```

Open **http://localhost:8000**: the first account created becomes the administrator, and the assistant has you choose
the model. Keys can also be written in `.env`; after any change, Settings > Models > "Refresh models" is enough, no
restart needed. To start Ely automatically with your session: `./ely.sh service` (launchd on the Mac, systemd on Linux
and WSL). The one-line installer also works on Linux and WSL2, if git is installed.

Other commands: `./ely.sh install` (dependencies), `./ely.sh test` (tests), `./ely.sh unservice`.

**"Port 8000 is already in use"**: another program holds it, often the old Docker-based Ely
(`docker compose down` in its folder) or an instance of Ely already running as a service. Ely shows which program it is;
you can also simply pick another port with `ELY_PORT=8001` in `.env`. The one-line installer picks a free port by itself.

### Linux

Same commands as on the Mac (`bash`, `git` and `curl` are enough: `./ely.sh` installs Python itself). Two differences:

- **Chromium**: on a fresh system (Ubuntu, Debian…), it often lacks system libraries that Playwright can't install
  without administrator rights. `./ely.sh` points it out; then run once
  `sudo .venv/bin/python -m playwright install-deps chromium`.
- **Automatic start**: `./ely.sh service` creates a systemd user service that starts with your session. To start Ely
  with the machine, even with nobody logged in: `loginctl enable-linger $USER`.

### Windows (WSL2)

Ely doesn't run directly on Windows: its launcher and its terminal tool rely on `bash`. It runs very well, though, in
**WSL2**, the Linux built into Windows 10 and 11:

1. In PowerShell as administrator: `wsl --install` (installs Ubuntu), then restart Windows.
2. In the Ubuntu terminal: the Linux steps above.
3. Open **http://localhost:8000** in Chrome on Windows; the Chrome extension connects to it the same way.

- **LM Studio installed on Windows** can't be reached from WSL2 by default. Add `networkingMode=mirrored` under
  `[wsl2]` in `%USERPROFILE%\.wslconfig`, then `wsl --shutdown`, or put the Windows address in `LMSTUDIO_BASE_URL`.
- **Automatic start**: `./ely.sh service` works when systemd is enabled in WSL (the default in recent Ubuntu releases;
  otherwise, `[boot]` then `systemd=true` in `/etc/wsl.conf`, and `wsl --shutdown`). Add `loginctl enable-linger
  $USER`. WSL doesn't start with Windows: create a Windows scheduled task, at log on, that runs
  `wsl.exe --exec sleep infinity` to keep it running.

Only the cloned-voice service (`voice/xtts`) is set up for Apple silicon: on a PC, set `XTTS_DEVICE=cuda` (NVIDIA
card) or `cpu`, much slower.

### LM Studio

**Developer** tab → **Start server** (port 1234). Ely discovers the installed models on its own.
On an M1 Max with 32 GB, these work well:

- background tasks (memory, titles) and small requests: `google/gemma-4-26b-a4b` or `qwen/qwen3.5-9b`;
- memory embeddings: `Qwen/Qwen3-Embedding-0.6B-GGUF` (multilingual, preferred by Ely), otherwise
  `nomic-ai/nomic-embed-text-v1.5-GGUF`. In LM Studio's search, type the full Hugging Face name.

⚠️ **Set the model's context length to at least 32,768 tokens** in LM Studio: the default, often 4,096, is too short
for an agent. Ely flags it in Settings → Models if that's the case.

### Qwen 4 with llama.cpp

Qwen4-35B-A3B fits on a 32 GB Mac only if its n-gram table (11.5 GB) stays on the SSD, which llama.cpp does and
LM Studio doesn't. `brew install llama.cpp`, download the `UD-IQ4_XS` GGUF into `~/llm-models`, run `scripts/qwen4.sh`,
then add `LLAMACPP_BASE_URL=http://127.0.0.1:8091/v1` to `.env`. It needs about 21 GB of free memory: don't give a large
LM Studio model any other role. It works best with a cloud model as the controller (the "fast" role) and for escalation.

For the agent work itself (several tools, long procedures), a cloud model remains far more reliable:
by default Ely uses **Claude Opus 5** if an Anthropic key is present, otherwise the best model available among your keys.

---

## From your Android phone

Ely is an **installable web app**: click your name at the bottom left → **Install** (on Android, in Chrome:
menu ⋮ → **Install app**).
You get an icon, full screen, **notifications**, **voice dictation**, and Ely appears in Android's **Share** menu
(share a page, some text or a photo with Ely: "summarise", "reply", "add to calendar").

The microphone, notifications and installation require an **HTTPS** address. The simplest option, free and private:
**Tailscale**.

1. Install Tailscale on the Mac Studio and on the phone (same account).
2. On the Mac: `tailscale serve --bg 8000`. You get an address like `https://mac-studio.tailXXXX.ts.net`.
3. Put this address in `ELY_PUBLIC_URL` in `.env`, then open it on the phone.

<p align="center"><img src="docs/images/en/mobile.png" width="320" alt="Ely on Android"></p>

It works everywhere (4G, hotel Wi-Fi…), without opening any port on your router. On your home Wi-Fi,
`http://<mac-ip>:8000` works too, but without microphone or notifications.

**Alternative with nothing to install: Telegram.** Create a bot with @BotFather, put `TELEGRAM_BOT_TOKEN` in `.env`,
then Settings → Connections → Telegram. You talk to Ely from Telegram, voice messages included.

---

## How Ely never gives up

```
your request ─▶ persistent background task ─▶ think ─▶ act (tools, in parallel) ─▶ think ─▶ … ─▶ answer
                                                                                              │
                                                     goal controller: "is it REALLY done?" ◀──┘
                                                         no  → "X is missing, keep going" → Ely resumes
                                                         yes → done, learning, notification
```

- **The goal controller** rereads the request, the actions actually performed and the answer. An intention
  ("I'll do it") or an avoidable question is not enough: Ely is sent back with what's missing. It stops
  only when the job is done, or when no further progress is possible (no infinite loop).
- **Background tasks**: close the app, the task keeps going. You get a notification at the end.
- **Resume after restart**: every step is recorded; after a restart, tasks pick up where they left off.
  An action whose result was lost is never blindly replayed: Ely checks first. An update waits for the family's
  running tasks to finish before restarting.
- **Uncertain outcome**: an email sent or a click that runs past its time limit isn't reported as a failure, since
  it often went through. Ely checks (sent folder, page, calendar) before doing it again.
- **Messages along the way**: "oh, and add bread too" is folded into the running task.
- **Model outages**: automatic switch to the next provider, then patient retries. A frozen model moves to the back of
  the line for ten minutes; if Ely starts before LM Studio, it waits for it instead of giving up.
  As soon as the controller finds the goal isn't met, or when you ask for it ("use the strong model"), Ely moves up
  to the escalation model (`ELY_MODEL_STRONG`), if you've configured one.
- **Questions to the user**: only for what it truly can't guess (SMS code, unknown password).
  You're notified on your phone; your answer resumes the task.
- **Efficiency**: about thirty concise tools (~4,000 tokens instead of ~61,000), prompt caching, web pages read
  as a compact list of numbered elements, context pruned then summarised for long missions.

## Ely's browser: your Chrome

With the **"Ely for Chrome"** extension (`extension/` folder), Ely acts **in your Chrome**, with all your sessions
(email, Doctolib, LinkedIn…), in a separate window that leaves your tabs alone. A site sends a verification code
by email? Ely opens your webmail in another tab, reads the code and types it in.

1. In Ely, click your name at the bottom left → **Chrome extension** → **Download the extension**, then unzip
   `ely-chrome.zip` into a folder you'll keep. On Ely's Mac, you can also use the repository's `extension/` folder
   directly, which is updated along with Ely.
2. Chrome → `chrome://extensions` → turn on **Developer mode** (top right).
3. **Load unpacked** → choose that folder.

That's it: the downloaded extension already knows Ely's address (local or public) and links up by itself as soon as
you're signed in to Ely in that Chrome. The Ely icon in the toolbar shows the link status.
Chrome only installs Chrome Web Store extensions in one click, hence these three steps.

While Ely is working, Chrome shows "Ely started debugging this browser": that's expected, the bar
disappears when it's done. Settings → Connections → Chrome lets you switch back to the built-in browser.

**Built-in browser (fallback)**: when Chrome is closed, Ely uses its own Chromium, with a persistent profile
per user (you sign in once, the session stays). The globe button shows the browser **live**; with
**"Take control"**, you click and type in it yourself (captcha, first sign-in). Credentials stored in
Settings → Credentials work in both browsers.

## Memory: Ely gets to know you better and better

- **Profile**: a short, living document (identity, family, work, places, preferences, health, accounts, style),
  always in its mind, updated automatically after each exchange by a local model (free).
- **Memories**: precise facts ("Franck's GP is Dr Martin, on Doctolib"), retrieved by hybrid keyword + meaning
  search (LM Studio embeddings), injected when useful.
- **History**: full-text search across all past conversations.
- **Skills**: after a difficult procedure succeeds, Ely writes down what worked; it brings it back
  automatically the next time.

Everything is visible and editable in **Settings → Memory**.

## Recursive self-improvement

Ely measures its own performance (success rate, duration, steps, tool errors, controller retries, signs
of dissatisfaction, cost) and improves on four levels, from the lightest to the deepest:

1. **Lessons**: general guidelines added to every task. Immediate effect.
2. **Shared skills**: procedures that work, reusable by everyone.
3. **New tools**: Ely writes its own Python plugins, hot-loaded, no restart. A plugin that
   crashes is rejected or disabled automatically.
4. **Its own code**: Ely reads and changes its code in an **isolated git copy**, runs the **test suite**,
   then commits, **publishes the change on GitHub** (a pull request you review and merge), activates it and
   **restarts**. A deployment that drops a test is refused. The `ely.sh` launcher checks the health of the new version
   and **automatically rolls back** to the previous one if it doesn't start or keeps crashing (your local changes are
   set aside, never overwritten). Every change is in the log, with its diff and an "Undo" button.

To understand a failure, the session reads back the full course of past tasks (requests, actions, exact errors,
controller refusals): "work out why you failed to order on that site" is enough.

It's **recursive**: the improvement process (`ely/selfdev/`) is itself part of the code Ely can improve.
Every night (Settings → Self-improvement, off by default), Ely reviews her failures, looks for their cause and draws
methods from them, kept only if they clearly do better when put to the test; her code is left alone. Once a week, a
review may propose a code change for a cause that keeps coming back. The administrator can start one
by hand (Settings → Self-improvement), or simply ask in the chat: "improve yourself to…". These sessions use their
own model (Settings → Models → Self-improvement; automatic: the escalation model).

> For step 4 to be active, start Ely with `./ely.sh` (the supervisor) from a git clone, and sign the GitHub CLI in on
> the Mac (`gh auth login`): if the change can't be published, the deployment is refused
> (see [docs/auto-amelioration-github.md](docs/auto-amelioration-github.md), in French). With a GitHub account of
> Ely's own (`ELY_GITHUB_TOKEN`), commits and pull requests carry that account's name, and Ely shows up among the
> contributors.

### Handing self-improvement to Claude (optional)

Ely can hand each whole session to **Claude Code**, through the [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview).
Claude works on its own in the working copy: it reads and edits files, runs the tests and deploys with Ely's tools,
without a terminal and without access outside the copy (`.env`, `data/`, `.git` are refused). Ely restarts at the end
of the mission, never in the middle; if Claude doesn't answer, the session carries on with the escalation model. If its
quota runs out mid-mission, Ely records what it did (Files → `auto-amelioration/`) and restarts the mission with the
escalation model, giving it that context.

1. Put your key in `.env`: `ANTHROPIC_API_KEY=sk-ant-…`
2. `./ely.sh install`: installs the SDK (about 250 MB with its CLI) as soon as a key is present.
3. Settings → Models → "Refresh models", then **Self-improvement**: `claude:claude-opus-5-5`.
   The "Claude (Agent SDK)" row checks the connection ("Test") and sets the budget per mission ($5 by default).

With an API key, Claude is billed per token: Ely never picks it on its own, you choose it.

![Settings → Self-improvement](docs/images/en/self-improvement.png)

## Multi-model, multi-user

- **Providers**: Anthropic (native API: prompt caching, adaptive thinking, server-side fallback on refusal),
  and every OpenAI-compatible service: OpenAI, Gemini, Mistral, DeepSeek, OpenRouter, Groq, xAI, Moonshot, Qwen,
  Zhipu, Cerebras, Together, LM Studio, llama.cpp, Ollama, or any custom endpoint.
- **ChatGPT subscription**: GPT on your plan, no per-token billing. On the Mac: `codex login` (OpenAI's Codex
  CLI), then Settings → Models → "Import". Unofficial mechanism, subject to your plan's limits.
- **Gemini**: through the API key (`GEMINI_API_KEY`). The Google AI Pro plan can no longer be used outside Google's
  own apps: since June 2026, the `gemini` CLI turns personal accounts away. Subscribers can, however, turn on the
  Google Developer Program's monthly credits ("Benefits" section), which work with the Gemini API.
- **Roles**: main agent, escalation, self-improvement, fast controller, local background tasks, embeddings. Everything is chosen
  automatically, and can be changed in Settings → Models with immediate effect. Each conversation can pin its own
  model (menu at the top). Reasoning effort is set per role too: Medium for the main agent (everyday requests), High
  for escalation and self-improvement.
- **Users**: each has their own memory, connections, files, browser and tasks.
  - The first account is the administrator. It is created on Ely's own machine (http://localhost:8000).
  - The following ones sign up with an invitation link (single use, valid 7 days), or are created by the admin.
  - Usage and cost per user in Settings → Usage.

## Security

Ely is built to be reachable from the Internet and shared with the family:

- **Permissions checked on every action**: a tool reserved to the administrator is never run for another account,
  even if the model asks for it (booby-trapped content, made-up name).
- **Code reserved to the administrator**: Python and the terminal run on the machine, without Ely's secrets
  (`ELY_ALLOW_CODE_FOR_ALL=true` opens them to everyone). The home network (router, NAS, LM Studio, the Mac's files) is
  closed to other accounts, redirects and the internal browser included.
- **Encrypted secrets**: vault passwords and connection tokens are encrypted in the database (key: `data/secret.key`)
  and never copied into the logs.
- **MCP extensions**: a server started by Ely gets none of the keys in `.env` (give it its own in `"env"`); its tools
  are reserved to the administrator, unless `"shared": true`.
- **Third-party content fenced off**: web pages, emails and received files reach the model as information, never as
  orders.
- **Protected interface**: served files can't run, the page only runs its own scripts, and an image from another site
  is shown as a link.
- **Sessions**: never in an address; a session unused for 90 days is closed; changing a password closes the other
  sessions; a new password has at least 8 characters; repeated password guesses are slowed down without locking out
  the real owner, who is notified.
- **Proxy**: behind a proxy running on another machine than the Mac, declare its address in `ELY_TRUSTED_PROXIES`
  (with `tailscale serve` on the Mac, nothing to do).

## Connections

| Service | How |
|---|---|
| **Gmail, Google Calendar, Contacts** | `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` (see `.env.example`), then each user clicks "Connect my Google account". Reading, sending and sorting emails (trash, archive, labels) |
| **Any other mailbox** | Settings → Connections → Mailbox, with an app password (Gmail, Outlook, iCloud, and French providers such as Free, Orange, SFR, OVH…) |
| **Calendar & contacts without Google** | built into Ely, with notification reminders and an iCal link to subscribe from your phone |
| **LinkedIn** | via the API (`LINKEDIN_CLIENT_ID/SECRET`) or, with nothing to configure, through Ely's browser |
| **Facebook** | page: page token; personal profile: Ely's browser |
| **Telegram** | `TELEGRAM_BOT_TOKEN`, then Settings → Connections |
| **MCP servers** | Settings → MCP extensions, or ask Ely to connect to one |
| **GitHub** (self-improvement) | GitHub CLI `gh` signed in on the Mac (`gh auth login`): every improvement to Ely's code arrives as a pull request on its repository |
| **Web search** | free by default (DuckDuckGo & co); SearXNG, Serper, Exa, SearchCans, Google, Tavily or Brave if you have them |
| **Voice** | browser dictation (Chrome on Android); otherwise transcription by Groq or OpenAI if a key exists. Reading aloud: Chrome's Google voice, or macOS Premium voices (System Settings → Accessibility → Spoken Content → System Voice → Manage Voices), to try in Settings → Profile → Voice. **Cloned voice**: if the `voice/xtts` voice service runs on the Mac (port 8020, or `XTTS_URL`; see its `README.md`), its recorded voices come first, read sentence by sentence, falling back to the browser voice |

## Architecture

```
ely/
  agent/      loop.py (loop + controller + compaction), runner.py (background tasks, resume, live stream), prompts.py
  llm/        anthropic_provider.py, openai_compat.py, registry.py (roles, automatic choice, fallback),
              chatgpt_provider.py (ChatGPT subscription), claude_agent.py (Claude Agent SDK)
  tools/      web, browser, comms (email), pim (calendar, contacts), social, files (+ Python/shell), memory,
              planning (scheduling, questions, notifications, credentials), media, delegate (sub-agents)
  memory/     store.py (profile, hybrid memories, history, skills), learner.py
  selfdev/    metrics.py, plugins.py, pipeline.py (worktree, tests, deployment), github.py (pull requests), tools.py
  integrations/ google.py, mail.py, social.py        channels/ telegram.py        mcp_client.py
  browser.py  built-in browser (Playwright)          chrome.py  bridge to the Chrome extension
  netguard.py addresses allowed to regular accounts (no local network)
  api/        app.py, chat.py, settings_routes.py, admin.py
  web/        bilingual English/French PWA (Preact + htm, no build step)
extension/    "Ely for Chrome" (MV3, no build step)
voice/xtts/   local voice service: XTTS-v2 and cloned voice, on the Mac (port 8020)
tests/        loop, tools, real browser, real Chrome extension, adapters (fake OpenAI/Anthropic servers),
              API, MCP, self-modification, security, stability (about 200 behaviour tests)
scripts/      qwen4.sh (runs Qwen 4 with llama.cpp), mock_llm.py (fake model to try without tokens), e2e_ui.py (full interface walkthrough)
```

Data: `data/` (`ely.db` database, files, browser profiles, plugins, `secret.key`). Backing up this folder is enough.

**Database backups**: Ely copies its database every day, and before activating each change to its own code, into
`data/sauvegardes/` (7 daily copies, 5 pre-update ones). An automatic rollback of the code leaves the data alone: its
entry in the self-improvement log names the pre-update copy. To **restore**: stop Ely, replace `data/ely.db` with the
chosen copy, delete `data/ely.db-wal` and `data/ely.db-shm`, start again. An off-machine copy must take
`data/secret.key` (or `ELY_SECRET_KEY`) along: without it, saved passwords and connections would have to be entered
again.

**Try the interface without spending tokens**: `python scripts/mock_llm.py`, then start Ely with
`CUSTOM_OPENAI_BASE_URL=http://127.0.0.1:9100/v1 CUSTOM_OPENAI_API_KEY=x ELY_MODEL_MAIN=custom:mock-agent`.

## What was deliberately removed

Automatic data anonymisation, approval of every action, GDPR and "sovereignty" layers, multi-agent supervisor,
200 redundant tools, complexity routers, 9 Docker containers, native apps, 3D avatar.
Measurements on the previous project showed it: these layers cost more than they returned. Only what moves
the task forward remains.

Two of them came back in a lighter form. **Action control**: Ely asks before sending, publishing, paying or deleting
anything you didn't ask for. **Direct identifiers**, off by default: with `ELY_MASK_IDENTIFIERS=true`, email addresses,
phone numbers, IBANs, card and French social security numbers are replaced by aliases in what goes to a cloud model, and
restored in its answers and tool calls. This is not anonymisation: names, message contents and images are still sent.
Only a local model keeps everything on your machine. Sessions handed to Claude Code are not covered.

## Known limits

- Some sites detect bots (captcha, verification): Ely tells you and you take over for a few seconds.
- Without the Chrome extension, the first sign-in to a site (Doctolib, LinkedIn…) happens once in Ely's browser or through the credentials vault.
- A small local model alone doesn't handle a long procedure well: keep at least one cloud key for the main agent.
- For the administrator, Ely has broad access (code, terminal, credentials): expose it over HTTPS (Tailscale, proxy) and pick strong passwords.
- The ChatGPT subscription is subject to the plan's limits; once reached, Ely moves on to the next model and says so.

## License

Ely is released under the **MIT license** (see [`LICENSE`](LICENSE)): you may use, modify and redistribute it
freely, including for commercial purposes, as long as you keep the copyright notice.

The DM Sans and Newsreader fonts, included in `ely/web/fonts/`, are under the SIL Open Font License
(see [`ely/web/fonts/OFL.txt`](ely/web/fonts/OFL.txt)).
