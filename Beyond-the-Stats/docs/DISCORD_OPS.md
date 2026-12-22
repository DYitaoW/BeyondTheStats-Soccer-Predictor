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

4. Restart the backend (`python startbts` on the Mac Mini).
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
3. Enable **Message Content Intent**.
4. **OAuth2** → **URL Generator**: scopes `bot`; permissions **Send Messages**, **Embed Links**, **Read Message History**.
5. Invite the bot to your server.
6. Enable Discord Developer Mode, right-click the channel → **Copy Channel ID**.
7. Add to `.env`:

```bash
DISCORD_BOT_TOKEN=...
DISCORD_CHANNEL_ID=...
# Optional: also DM this user id
# DISCORD_OPS_USER_ID=...
BTS_API_BASE=http://127.0.0.1:8000
```

8. Install deps if needed (`discord.py` is in `requirements.txt`) and start the bot:

```bash
cd Beyond-the-Stats
./.venv2/bin/python scripts/discord_ops_bot.py
```

Keep that process running beside the backend (a second launchd / systemd
unit with `KeepAlive` / `Restart=always` works well). Webhook-only setups
can run the health watcher without Gateway commands:

```bash
./.venv2/bin/python scripts/discord_ops_bot.py --poll-only
```

## Commands

| Command | Result |
|---|---|
| `!bts ping` | Bot is alive |
| `!bts status` | `/api/health` + last pipeline refresh |
| `!bts help` | Command list |

The prefix is `DISCORD_COMMAND_PREFIX` (default `!bts`). Commands are
accepted in `DISCORD_CHANNEL_ID`, and in a DM from `DISCORD_OPS_USER_ID`.

## Events

| Event | When |
|---|---|
| Backend started | `run_backend.py` boots, including launchd restart |
| Backend stopped | Graceful shutdown |
| Daily refresh started / finished | 02:00 America/New_York scheduler (full retrain Tue/Fri) |
| Manual refresh / retrain | `/api/refresh`, `/api/retrain` |
| Pipeline skipped / failed / timed out | Memory budget, `PIPELINE_ENABLED=0`, non-zero exit |
| Fixture watcher refresh failed | Light upcoming-matchweek step failed |
| Backend unreachable / recovered | Ops bot health poll (two failed probes) |

Set `DISCORD_OPS_ENABLED=0` to mute posts without removing credentials.
