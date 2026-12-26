# Discord ops notifications

The backend can post to Discord when it starts, stops, or runs a pipeline
refresh. A small companion bot answers status commands and notices when
`/api/health` goes down.

Credentials live in `Beyond-the-Stats/.env` (gitignored). Restart the
backend after changing them.

## Fastest setup: incoming webhook

1. In Discord, open the channel → **Edit Channel** → **Integrations** → **Webhooks** → **New Webhook**.
2. Copy the webhook URL.
3. Add it to `.env`:

```bash
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
```

4. Restart with `python startbts` on the Mac Mini. That starts the webhook health watcher first, then reloads the backend.
5. Send a test post:

```bash
cd Beyond-the-Stats
./.venv2/bin/python scripts/discord_ops_bot.py --test
```

You should see **Discord ops test**, then **Backend started** after the restart.

## Full bot: commands and downtime alerts

The webhook covers events the backend itself can see. A hard crash or host
reboot cannot post **Backend stopped**. Run the bot as a separate process
so it can poll `/api/health`.

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) → **New Application**.
2. **Bot** → **Reset Token** → copy the token.
3. Leave **Message Content Intent** off unless you specifically want `!bts ping`
   typed in a channel. The bot stays online with slash commands (`/bts ping`)
   and does not request that privileged intent by default.
4. **OAuth2** → **URL Generator**: scopes `bot` and `applications.commands`; permissions **Send Messages**, **Embed Links**, **Read Message History**.
5. Invite the bot to your server. If `/bts` does not appear, re-invite with those scopes.
6. Enable Discord Developer Mode, right-click the channel → **Copy Channel ID**.
7. Add to `.env`:

```bash
DISCORD_BOT_TOKEN=...
DISCORD_CHANNEL_ID=...
# Optional: also DM this user id
# DISCORD_OPS_USER_ID=...
BTS_API_BASE=http://127.0.0.1:8000
```

8. Install deps if needed (`discord.py` and `certifi` are in `requirements.txt`).
   On macOS, the bot loads certifi and the system CA store so Discord HTTPS
   works even when the python.org certificate store is empty. The bot log
   should include a `[discord] TLS ca=... certs=` line before Gateway login.
   If `CERTIFICATE_VERIFY_FAILED` remains, confirm that line is present,
   install certifi into the same virtualenv `startbts` uses, and restart.
9. Restart with `python startbts` or `python startbts.py` (same program).
   The Discord bot starts **first**, then the backend reloads. A bot token
   starts the full command bot. A webhook-only setup starts `--poll-only`.
   Launchd / reboot also starts the bot at the beginning of backend boot.
   `startbts` prints Discord log lines from the current start only. An older
   `CERTIFICATE_VERIFY_FAILED` traceback left in `discord_ops_bot.log` is not
   a new failure if the bot is online and `/bts ping` answers.

`python startbts stop` stops the backend and the bot. `python startbts status`
shows whether the bot process is running. Only one bot process is kept, so a
second copy cannot kick the first one offline. Logs go to
`Output/Logs/discord_ops_bot.log`. Type `/bts ping` in
`DISCORD_CHANNEL_ID`. Prefix commands such as `!bts ping` work when
Message Content Intent is enabled, or when you mention the bot.

You can still run the bot by hand:

```bash
cd Beyond-the-Stats
./.venv2/bin/python scripts/discord_ops_bot.py
./.venv2/bin/python scripts/discord_ops_bot.py --poll-only
```

## Commands

| Command | Result |
|---|---|
| `/bts ping` or `!bts ping` | Bot is alive |
| `/bts status` or `!bts status` | `/api/health` + last pipeline refresh |
| `/bts lastrefresh` or `!bts lastrefresh` | Last refresh date and time in ET |
| `/bts help` or `!bts help` | Command list |
| `/bts restart` or `!bts restart` | Reload the backend with `startbts` |
| `/bts refresh` or `!bts refresh` | `POST /api/refresh` |
| `/bts retrain` or `!bts retrain` | `POST /api/retrain` |
| `/bts pipeline` or `!bts pipeline` | Last pipeline step results |
| `/bts logs` or `!bts logs` | Recent pipeline log lines, plus the latest fixture-watcher error excerpt when a watcher log exists |
| `/bts nfl status` or `/nfl status` or `!bts nfl status` | NFL store counts and model holdout accuracy |
| `/bts nfl matchup` or `/nfl matchup` or `!bts nfl matchup BUF MIA` | Head-to-head win odds, quarterbacks, and offense/defense ranks |
| `/bts nfl team` or `/nfl team` or `!bts nfl team BUF` | Team offense, defense, season rank, and quarterback |
| `/bts nfl tables` or `/nfl tables` or `!bts nfl tables AFC East` | Division and conference records with playoff odds |
| `/bts nfl playoffs` or `/nfl playoffs` or `!bts nfl playoffs` | Playoff, conference, and Super Bowl odds |
| `/bts nfl refresh` or `/nfl refresh` | Refresh NFL data after soccer is idle. Ops user only. |
| `/bts nfl retrain` or `/nfl retrain` or `/nfl train` | Force an NFL retrain. Ops user only. |

Start the backend with `python3 startbts`. That command restarts the Discord bot from the launchd install, reloads the backend, waits until `/api/health` and `/api/nfl/status` answer, and queues the NFL refresh. It also waits for the slash-command sync and prints the result. The log should include `/bts nfl` and `/nfl`. A backend restart also restarts the bot when the script hash no longer matches the process that is already running. The bot syncs those commands to the ops server and replaces the previous global command list, so Discord is not left showing an older `/bts` menu.

The prefix is `DISCORD_COMMAND_PREFIX` (default `!bts`). Public commands are
accepted in `DISCORD_CHANNEL_ID`, and in a DM from `DISCORD_OPS_USER_ID`.
Admin commands run only when the author id matches `DISCORD_OPS_USER_ID`.
Set that id in `.env` (Developer Mode → right-click your name → Copy User ID).
Refresh and retrain also need `MUTATION_API_TOKEN`.

## Events

| Event | When |
|---|---|
| Backend started / bot ping | Manual `startbts` or backend boot |
| Backend stopped | Graceful shutdown |
| Daily refresh failed | 02:00 America/New_York scheduler, only if the run fails |
| Manual refresh / retrain | `/api/refresh`, `/api/retrain`, or `!bts refresh` |
| Pipeline skipped / failed / timed out | Memory budget, `PIPELINE_ENABLED=0`, non-zero exit |
| Fixture watcher refresh failed | Light upcoming-matchweek step failed; the embed names the region and script, the watcher log path, and the last error excerpt from that log |
| Backend unreachable / recovered | Ops bot health poll (failing for at least 60 seconds, so a slow start is not reported) |
| NFL refresh / retrain started and finished | Manual NFL runs only (`/nfl refresh|retrain`, `POST /api/nfl/refresh|retrain`, `startbts nfl-refresh|nfl-retrain`) |
| NFL pipeline failed | Any NFL run that fails, including the daily and startup runs |

Set `DISCORD_OPS_ENABLED=0` to mute posts without removing credentials.
