# Hermes phone app

A phone chat app for your own Hermes agent. It uses the same sessions as the Hermes desktop app, CLI and Telegram. You can read and continue any session, watch a reply's tool steps live, guide a running reply, stop it, answer approval prompts with Face ID, and get an alert when Hermes needs you or finishes.

Everything the app does, in one list: [FEATURES.md](FEATURES.md).

It runs on the Mac that runs Hermes and is reachable only over your Tailscale tailnet. It is a web page added to the iPhone Home Screen. There is no App Store app and no cloud service.

## What you need

- macOS, with Hermes installed in `~/.hermes` and its gateway running. Tested on Hermes `v2026.9.24` and `v0.22.0`.
- Tailscale on the Mac and the iPhone, signed in to the same tailnet, with HTTPS certificates enabled for the tailnet (admin console → DNS → HTTPS Certificates).
- Alerts: web push to the Home Screen app needs nothing else (iOS 16.4+, best on 18.4+). Telegram (a bot already set up in Hermes) and Home Assistant also work, or no alerts.

## Install

```bash
git clone https://github.com/mstrangeguy/hermes-phone-app-kit.git ~/.hermes/phone-chat
cd ~/.hermes/phone-chat
./install.sh
```

Run `./install.sh` yourself, in a Terminal window on the Mac. It asks questions only you should answer, and it prints a Face ID setup code for your phone. Your Hermes can clone the repo, explain a question, or fix a failure, but if Hermes runs the installer itself it cannot answer the questions and takes every default.

Do not clone into iCloud Drive, Dropbox or OneDrive. Sync damages git folders, and the installer refuses those paths.

The installer asks before each change. In order, it:

1. Finds Hermes and its Python, and checks that the Python has `cryptography` (needed for Face ID). Older Hermes keeps it in `hermes-agent/venv`; current Hermes manages it itself. `scripts/py` finds either.
2. Checks the Hermes API server, which runs when `API_SERVER_KEY` in `~/.hermes/.env` is set (16+ characters). If it is not, it offers to add a random key and `API_SERVER_ENABLED=true`. The key is never shown. The gateway must restart to pick that up; the installer asks, because a restart ends any reply running at that moment, including on Telegram.
3. Reads your Tailscale login and writes it to `allowed-logins.txt`. Every request to the app must come from that login.
4. Writes `config.json` and asks where alerts go: web push (the default), Telegram (through the bot Hermes already uses), Home Assistant, or none. For Telegram it uses your Hermes home channel (`/sethome`), or else your private chat with the bot. It can send one test alert.
5. Installs a LaunchAgent, `com.hermes.phone-chat`, that keeps the proxy running on `127.0.0.1:8643`. It checks that the proxy answers and that it refuses a request without your login.
6. Publishes the proxy on your tailnet at `https://<this-mac>.<tailnet>.ts.net:8443/` with Tailscale Serve, tailnet only. It never uses Funnel. It stops if port 8443 is already used, and stops if adding it changed any other Serve or Funnel entry.
7. Sets up Face ID and prints a setup code, valid for 10 minutes.
8. Tests the optional phone-approvals plugin against your Hermes version and offers to install it only if the test passes.
9. Links `skill/` into `~/.hermes/skills`, so your Hermes knows how to look after the app.
10. Offers an hourly check that re-runs the tests after a Hermes update and alerts you once if something broke.

## On the iPhone

1. With Tailscale connected, open the URL the installer printed in Safari.
2. Share → Add to Home Screen. Open the app from the new icon.
3. Enter the setup code, then tap Set up Face ID. From then on the app unlocks with Face ID, and allowing a command needs Face ID again.
4. The menu button (or the word Hermes) opens a side panel with three screens, in the Hermes desktop sidebar's order, plus that screen's view options:

| Screen | What it shows |
|---|---|
| Sessions | Your own chats: ones started on the phone, in the desktop app or in a terminal. Pinned chats stay at the top whatever their source. Cron runs, Bot Chats and messaging-platform chats are left out, as in the desktop sidebar. |
| Bots | One row per profile the phone serves, opening that profile's Bot Chat (a dot shows when it is replying). A profile without one says "No Bot Chat yet"; Bot Chats are made in the desktop app. Below them, chats from messaging platforms (Telegram, Slack, ...) under one heading per platform, if there are any. |
| Cron jobs | One row per job with a state dot (accent scheduled, amber paused, grey finished, red failed). A job opens its schedule and its runs, newest first, labeled by time. A run opens its chat, or its saved output when there is no chat or the run failed. Read-only. |

View options → Show → **Cron runs and bot chats** (off by default, kept on the phone) puts cron runs and messaging chats back in the Sessions list, as before. The Source chips still filter on top of it.

Not on the phone (desktop only): Bot Mode group chats and rooms, bot avatars, creating or editing Bot Chats and cron jobs.

In a chat:

- **Refresh.** Pull down at the top of Sessions, Status, Bots or Cron jobs to reload it. A chat started on the desktop or in a terminal appears in Sessions within about 5 seconds of its first reply starting.
- **Search.** The box above the Sessions list searches chat titles and message text across every chat in the profiles in view, not just the loaded ones. Results replace the list until you clear the box.
- **Copy.** Double-tap a message; **Copy** under the reactions copies the whole message, even a folded one: your own as it shows, a reply in Markdown as the desktop's copy does. **Select text** beside it opens the message as plain text on a screen of its own, where you long-press and drag the handles to copy just a part; **Done** closes it. With reactions off the bar still opens, with Copy and Select text only.
- **Selecting in the chat.** Long-press works in the chat too. While text there is selected, the chat stops redrawing and scrolling (for up to a minute) so the handles stay put; a running reply keeps arriving and shows once you clear the selection.
- **Reactions.** Double-tap a message for the six Tapbacks (❤️ 👍 👎 😂 ‼️ ❓). Tap your own reaction to take it back. They are the desktop app's reactions, kept in Hermes, so both apps show them, and Hermes's own reactions appear too. Your reactions are passed to the agent with your next message, as the desktop does. They follow the desktop setting Settings → Appearance → message reactions (`display.message_reactions` in that profile's `config.yaml`); with it off, the phone hides them. The agent can react to messages sent from the phone on Hermes v0.23.0 and later; before that, Hermes looked the message up under the run, not the chat.
- **Long messages.** A message you sent (or guidance) that runs past 4 lines folds to 4 lines with a fade, like the desktop's; **Show all** under it opens it and **Show less** folds it again. Pictures and files under it stay in view, an opened message stays open until you fold it or leave the chat, and opening a chat from a search result opens the folded message holding the words. The button is separate from the double tap for reactions.
- **Task list.** When the agent keeps a task list, a card above the message box shows progress ("3/7") and the step in hand; tap it for the whole list. It shows while a reply runs, here or on the desktop, and stays after for that turn until you close it. Task-list steps in the chat read as progress and open as a checklist. The headline is a weighted % (steps Hermes marks as bigger count more) with the step count beside it, over a bar with one segment per step. It turns red with Stopped or Failed when a reply started on the phone ends early, yellow with Waiting on you when Hermes is waiting for your answer, green when done. The running step's stripes move, and a finished step fills in over a second.
- **Prompts in phone chats on Hermes v0.23+.** Hermes v0.23 reports a phone run's open approvals and questions in the run status (`pending_controls`) and keeps them only in memory, so the page reads them there and answers with the prompt id and its `execution_generation`; questions go to `/v1/runs/<id>/clarify`. For alerts and the session dot the proxy asks Hermes about runs its run store still calls running (`GET /v1/runs/<id>`, each profile with its own key, cached a few seconds). Older Hermes works as before.
- **Chats started on a Desktop, in a terminal or on a messaging app (Hermes v0.22+).** From v0.22.5 Hermes's HTTP API takes phone messages only in chats started on the phone or in Bot Chats. On those Hermes versions the phone sends into every other chat through the Hermes gateway instead, the way the desktop app does (`desktop_send.py`). Text and pictures both work. The reply appears when Hermes saves it: these messages have no live streaming, no Stop and no guidance, and the box waits until the reply is done. If the chat is open in a Desktop that connects to this Mac remotely, Hermes refuses and the phone says "This chat is open on another Desktop"; nothing is written to the chat. Send it from that Desktop, or quit Hermes there and try again in a minute. Chats started on the phone, and every chat on Hermes before v0.22, work as before.
- **One-tap answers.** When Hermes's last message asks a plain yes/no question ("Should I make it?", "Say go and I'll start"), two buttons show above the message box: **Yes, go ahead** and **Not now**. A tap sends exactly that text, as if typed. They never show for a question that mentions a lock, the alarm, the thermostat, heating or cooling, a garage door, a siren or a camera, for an either/or or open question, while a reply runs, or once you start typing.
- **When the Mac can't be reached** (Tailscale off on the phone, the Mac asleep, the proxy stopped), opening the app shows "Can't reach the Mac" with a Try again button instead of Safari's error. The page keeps only that screen, its stylesheets and the icon (`page/sw.js`, `page/offline.html`); never the app's scripts, an API answer or chat text. The app always loads from the Mac first.
- **Pin and Archive** are in the session menu, next to Rename, Fork and Delete. Open it with ••• or by tapping the chat's title (handy when a phone's camera sits over the top-right corner). Archived chats are under View → Show → Archived.

If the code expired: `cd ~/.hermes/phone-chat && scripts/py -I serve.py --setup-code`

If the page does not load with iCloud Private Relay on, add this to the tailnet policy file (admin console → Access controls → JSON editor), as its own section beside `acls`. Then turn Tailscale off and on again on the phone.

```json
"nodeAttrs": [
  { "target": ["autogroup:member"], "attr": ["disable-split-dns-when-no-custom-resolvers"] }
]
```

## Phone approvals (optional)

The plugin also brings the desktop's question cards to the phone (Hermes's clarify tool: one to five questions, with choices or free text). The card shows in that chat above the message box: tap a choice (several, where the question allows it), or type an Other answer, then Send. A question you leave blank is sent as skipped, and one already answered on the desktop keeps that answer. Once the phone's answers end the wait, the desktop's card closes. An unanswered question alerts the phone after 45 seconds, like a desktop approval.

Without the plugin, the phone answers approval prompts for replies it started. With it, the phone also answers prompts raised in the desktop app or on Telegram. A prompt in a terminal `hermes` chat is answered only in that terminal. Only Allow once and Deny are offered.

After the installer links the plugin:

1. Let any running reply finish, then quit the desktop app (Cmd-Q).
2. `hermes plugins enable phone-approvals`
3. `hermes gateway restart`, so Telegram prompts are covered too.
4. Reopen the desktop app.

The plugin uses Hermes internals (`tools.approval.list_gateway_approvals` and `resolve_gateway_approval`). A Hermes update can change them. If it does, a prompt answered from the phone is not applied and the prompt times out to Deny, as it would if nobody answered. The hourly check catches this.

## Settings: `config.json`

Written by the installer. Edit it by hand to change alerts; the alerts block is re-read every few seconds, so no restart is needed.

| Key | Meaning |
|---|---|
| `app_name` | Name shown in the app, on the Home Screen icon and in alerts, e.g. `Hermes Work`. Default `Hermes`. Up to 30 characters. Needs a proxy restart, then delete and re-add the Home Screen icon. |
| `accent_color` | Accent color for buttons, highlights and the app name in the list header, as `#rrggbb`, e.g. `#e5a50a`. Default blue, with a white name. Needs a proxy restart. |
| `clock` | `"24h"` or `"12h"` for every time the app shows (message times, cron, refresh). Unset follows the phone's language default. Use it to match a Desktop set to a 24-hour clock. Read on each app open. |
| `port` | Local proxy port. Default 8643. Needs a proxy restart. |
| `upstream_port` | Hermes API port. Default 8642. |
| `hermes_home` | Hermes home. Default `~/.hermes`. |
| `faceid_grace_minutes` | Face ID grace period: leave the app (app switcher, Home, screen off) and come back within this many minutes without Face ID, while the app stays open in the background. Swiping it away in the app switcher, or iOS closing it, means Face ID next time. Whole minutes, 0 to 15; above 15 counts as 15, anything else as 0. Default 0: the app locks the moment it leaves the screen. Read on each request. |
| `desktop_image_refs` | `true` also adds the phone's `@image:` lines to messages sent into Desktop chats on Hermes v0.22+, for Desktops older than v0.22 that show only those. Off by default: with it on, the model may get each picture twice. Read on each send. |
| `status` | Optional Status screen, e.g. `{"enabled": true}`. Off when missing. When on, it is first in the side panel and the screen the app opens on (unless `"start": false`). It shows cards from a local file (`"file"`, default `status-cards.json` here) that something on this Mac writes, plus two cards of the proxy's own: Recent alerts and cron jobs whose last run failed. Read on each request. See "Status screen" below. |
| `desk` | Optional Desk screen, e.g. `{"enabled": true, "command": ["/path/to/helper"]}`. Off when missing. When on, it takes the Status screen's place (drawer entry "Desk", the same start-screen rule). The proxy runs your own helper for its data and actions. See "Desk screen" below. |
| `alerts.channel` | `webpush`, `telegram`, `homeassistant` or `none`. |
| `alerts.chat_id` | Telegram chat id. Empty means your Hermes home channel (`TELEGRAM_HOME_CHANNEL`, set with `/sethome`). |
| `alerts.notify` | Home Assistant notify service, e.g. `mobile_app_my_iphone`. Uses `HASS_URL` and `HASS_TOKEN` from `.env`. |
| `alerts.url` | Link opened from the alert. Web push needs it: the Mac's `https://` address for this app. |
| `alerts.preview` | Web push only, optional. `true` puts the first sentence of a finished reply (up to 140 characters, as plain text) in the alert instead of "Reply finished." It shows on the lock screen unless iPhone Settings → Notifications → (this app) → Show Previews is set to When Unlocked. Default off. Telegram and Home Assistant alerts stay generic. |
| `alerts.subject` | Web push only, optional. The contact Apple sees for this sender, `mailto:` or `https:`. Default: the origin of `alerts.url`. Apple refuses made-up contacts (`localhost`, `.invalid`). |

Telegram and Home Assistant alerts are generic, for example "Hermes is waiting for your approval." No commands, file names or chat text are sent through them.

### Web push

`webpush` sends alerts straight to the Home Screen app, with no other account. Turn it on from the phone: open the app from the Home Screen icon (iOS offers notifications only there, not in a Safari tab), tap the menu, **Notifications: on**, allow, then **Send test**. Each phone that turns it on gets every alert; **Notifications: off** stops it for that phone.

- Each alert shows the session's title and a short line (Reply finished, Waiting for your approval, Could not finish the reply). Tapping it opens that session, after Face ID. No commands or reply text are sent.
- The alert is encrypted on the Mac for the phone's own key (RFC 8291) and signed with a key made on this Mac (VAPID, RFC 8292). Apple's push service carries it but cannot read it. The Mac only connects out to the push service; nothing reaches the Mac from the internet.
- The Home Screen icon shows a badge with the number of unread sessions.
- iOS 18.4 or later shows the alert with no script running (Declarative Web Push). Older browsers use `page/sw.js`, which every phone also registers for the offline page; on iOS 18.4+ its push handler steps aside.
- iOS gives web push no Time Sensitive level, so these alerts do not break through a Focus. Approval alerts are sent with high urgency.
- If Tailscale is off on the phone, the alert still arrives, but the app opens only once Tailscale is back on.
- Deleting the Home Screen icon ends that phone's subscription. Turn notifications on again after re-adding it.
- The keys and the list of phones are in `webpush.json` (mode 600, never committed). Deleting it makes a new key; every phone must turn notifications on again.

### Status screen

A read-only screen of cards, one per thing worth a glance. It is off until `config.json` has `"status": {"enabled": true}`. The app makes two cards of its own: **Recent alerts** (the last 10 alerts from the alert log below; tap one to open its chat) and **Cron jobs** (failed jobs across the profiles it serves). The rest come from a JSON file any local script or monitor can write:

```json
{"updated": "2026-11-01T20:30:00-08:00",
 "cards": [{"id": "house", "title": "Home", "state": "ok", "summary": "Connected",
            "lines": ["No open incidents"], "link": "#s=<session id>&p=<profile>"}]}
```

`state` is `ok`, `warn`, `bad` or `info`. `link` (optional) opens a chat (`#s=…`), a cron job (`#cron=<id>&p=<profile>`), `#cron` or `#bots`; any other link is dropped. Text is shown as plain text, never as HTML. Up to 12 cards, 8 lines each. If `updated` is more than 5 minutes old, the screen says the writer may have stopped. The page refreshes it every minute while it is open.

### Desk screen

For owners who run a desk app on the Mac (a to-do list plus a feed of what Hermes sent). It replaces the Status screen with four tabs: **Recaps**, **Chats**, **My list** and **Focus**. `config.json` names a local helper; the proxy runs it with one extra argument, no shell, with a time limit:

- `<command...> snapshot` prints the screen's JSON: `recaps`, `chats`, `list`, `focus` (see `page/desk.js` for the fields it reads). The proxy adds the Status screen's **Recent alerts** and **Cron jobs** cards, shown at the end of Recaps. A helper that also sends `bots` gets a **Bot Recap** tab in place of Recaps, one line per issue with an answer box, and chats sent with `todos` open in place with their task list and a reply box (extra actions: `bots_look`, `bots_answer`, `bots_close`, `chat_reply`).
- `<command...> action` reads one JSON object on stdin (`{"action": "...", ...}`) and prints `{"ok": true}` or `{"ok": false, "error": "..."}`. The page sends `recap_read`, `chat_seen`, `task_add`, `task_update`, `focus`, `catchup` and `rerank`; the helper decides what each does.

The helper's output is shown as plain text, never as HTML. The log names an action but never its content. The page refreshes the screen every 15 seconds while it is open.

## Security

This app is a remote control for an agent that can run commands on your Mac. Read this before installing.

- The proxy listens on `127.0.0.1` only. The only way in from outside is Tailscale Serve on your tailnet. There is no public URL.
- Every request must carry an allowed Tailscale login, which Tailscale Serve sets and clients cannot forge. Devices shared into your tailnet, or tagged devices, are refused.
- With Face ID enrolled, the phone never holds the Hermes API key. The Mac adds it to each request. Opening the app runs Face ID with no tap (iOS allows one such prompt per page load; if it refuses, tap Unlock). The app locks as soon as it leaves the screen, and after 10 minutes without a touch; replies keep running on the Mac. With `faceid_grace_minutes` set (1 to 15), leaving the app and coming back within that time needs no Face ID: the app carries on where it was, and a plain cover hides the chat from the app switcher meanwhile. The cover goes up on the first sign of leaving (with or without a grace period), but it is best effort: iOS may still show the last screen in the app switcher, because a Home Screen web app isn't told before iOS takes that picture. serve.log notes which signal put it up (`face id: away (cover via blur|pagehide|hidden, N ms early)`). The grace applies only while the app stays open in the background: swiping it away in the app switcher means Face ID the next time it opens. The page can't tell a swipe-away from iOS closing a background app to save memory, so if iOS closes it on its own, coming back also asks for Face ID, even within the grace. The Mac keeps the time itself and ends the unlock once the grace is past; after that it is Face ID again. The Mac also ends an unlock after 30 minutes idle or 12 hours. Allow once needs a fresh Face ID check tied to that one prompt. Deny never needs it.
- The page loads nothing from other sites. Its content policy blocks inline scripts, and model output is cleaned before display.
- Attachments (the + in the message box opens the iOS picker: Photo Library, Take Photo, Choose File) are saved where the Hermes desktop app saves its own: pictures in `<Hermes home>/images/`, other files in `<Hermes home>/attachments/` under their own name (never overwriting; files 600). A photo is shrunk on the phone first, which also drops its location data. Files are sent unchanged, up to 25 MB. The message lists them as the desktop's `@image:` / `@file:` lines, so both apps show them from history; Hermes opens a file with its own tools when it reads the message. Delete old ones there whenever you like. Pictures Hermes sends back (`MEDIA:/path` in a reply) are fetched through the proxy: image files only, judged by their contents, from your home or temp folders only, behind the same login and Face ID checks. Paths are never logged.
- Messages into Desktop chats on Hermes v0.22+ go through `desktop_send.py`, which the proxy runs as a separate process on Hermes's Python. It connects to the gateway the way the desktop app and `hermes chat --resume` do: as the same macOS user, through the gateway's private socket, with no password or key. It passes on only pictures this page uploaded. `serve.log` gets one line per send, with no text, paths or chat id.
- The proxy reads Hermes's session database directly for the list extras, cron runs and search (read-only), and writes to it in one place only: the reactions field of a message, when you react. Hermes's own API has no reaction or full-text search routes. Search queries are not logged.
- Every alert the proxy sends or fails to send is written to `alert-log.jsonl` here: time, kind, channel, the alert's title and text as sent, the chat link, and whether it arrived. Kept 30 days, owner-only (600), never committed. Alert titles are chat titles, which can hold names you'd keep private; that is why the file stays on this Mac. No keys or tokens are logged.
- If this Mac is managed by an employer, check with them before opening a remote path into it.

## Everyday commands

```bash
cd ~/.hermes/phone-chat
launchctl kickstart -k gui/$(id -u)/com.hermes.phone-chat     # restart the proxy
tail -f serve.log                                              # proxy log, every line timestamped (no keys or logins are logged)
tail -5 alert-log.jsonl                                        # the last 5 alerts: time, chat, text, delivered or not
scripts/py -I serve.py --notify "test"                        # send a test alert
scripts/py -I serve.py --notify "body" --title "T" --urgent   # same, with a title; another local monitor can use this as its backup channel
scripts/update-check.sh --force                               # run every test now
git pull && launchctl kickstart -k gui/$(id -u)/com.hermes.phone-chat   # update
```

Run a single test suite (each one needs an empty scratch folder):

```bash
scripts/py -I tests/plugin_test.py "$PWD" "$(mktemp -d)"
```

## Uninstall

`./uninstall.sh` removes the LaunchAgent, the Tailscale port (only if it points at this proxy), the plugin and skill links, and the cron job. It leaves Hermes, `.env` and this folder alone. On the iPhone, delete the Home Screen icon and, in Settings → Passwords, the passkey for this Mac.

## Files

| Path | What |
|---|---|
| `serve.py` | The proxy: serves the page, checks the login and Face ID, forwards to Hermes, sends alerts. |
| `faceid.py` | Passkey checks. |
| `desktop_send.py` | Sends a phone message into a Desktop chat through the Hermes gateway (Hermes v0.22+). |
| `webpush.py` | Web push: encryption, signing, the list of subscribed phones. |
| `page/` | The app: HTML, JS, CSS, icon, plus local copies of marked and DOMPurify. |
| `plugin/phone-approvals/` | Optional Hermes plugin. |
| `scripts/` | `py` (finds Hermes's Python), installer helpers, the update check. |
| `tests/` | Offline tests. None of them contacts a real phone, bot, push service or Home Assistant. |
| `skill/SKILL.md` | Instructions for your Hermes agent to maintain this app. |
| `FEATURES.md` | What the app does, in plain words. |

This app is MIT licensed (see `LICENSE`). Third-party code: marked (MIT) and DOMPurify (Apache-2.0 / MPL-2.0), licences in `page/vendor/`. The icon is Hermes's own (MIT), licence in `page/icon-LICENSE`.
