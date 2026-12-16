# Reel pipeline

A single-user Telegram bot that turns photos and clips plus a short brief into a finished
9:16 Instagram Reel or Story. Everything runs on Modal; media lives in Cloudflare R2.

**Status:** milestone 1 of 6. The bot answers its owner, stores photos and videos in R2, and
takes large files through an upload link. Editing, previews and publishing are not built yet.

## One-time setup

You do these by hand because they involve your own accounts. Never send a password or token
to the bot or put one in this repository.

### 1. Telegram

1. In Telegram, open **@BotFather**, send `/newbot`, and follow the prompts. Copy the token.
2. Open **@userinfobot** and send it any message. Copy your numeric ID.
3. Make up a webhook secret: 32 or more letters and digits (`python -c "import secrets; print(secrets.token_hex(24))"`).

### 2. Cloudflare R2

1. Create a Cloudflare account, open **R2**, and create a bucket (for example `reels`).
2. **R2 > Manage API tokens > Create token**, permission **Object Read & Write**, limited to that
   bucket. Copy the Access Key ID and Secret Access Key. Your Account ID is on the R2 overview page.
3. Bucket **Settings > CORS policy**: add the policy below so the upload page can send files
   straight to R2. Replace the origin after your first deploy if you want it locked to your URL.

   ```json
   [{"AllowedOrigins": ["*"], "AllowedMethods": ["PUT"], "AllowedHeaders": ["content-type"], "MaxAgeSeconds": 3600}]
   ```

### 3. Anthropic

Create an API key at console.anthropic.com and set a monthly spend limit. It is not used until
milestone 3, but it lives in the same secret.

### 4. Modal

1. Create a Modal account and set a spending cap or budget alert in its settings.
2. `pip install modal` then `modal setup`.
3. Create one secret named `reel-pipeline` (Modal dashboard > Secrets > Custom) with:

   | Variable | Value |
   |---|---|
   | `TELEGRAM_BOT_TOKEN` | from BotFather |
   | `TELEGRAM_WEBHOOK_SECRET` | the secret you made up |
   | `OWNER_TELEGRAM_ID` | your numeric ID |
   | `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET` | from Cloudflare |
   | `ANTHROPIC_API_KEY`, `PLANNER_MODEL` | from milestone 3 |
   | `META_APP_ID`, `META_APP_SECRET`, `IG_USER_ID`, `GRAPH_API_VERSION` | from milestone 5; leave out until then |

## Deploy

```bash
modal deploy -m app.modal_app             # prints the web URL
modal run -m app.modal_app::set_webhook   # once, and again if the URL changes
```

## Using the bot

| Command | What it does |
|---|---|
| `/new` | Starts an edit. Sending a photo or clip with no edit open starts one too |
| `/upload` | Replies with a link for files over 20 MB. Works once, for 30 minutes, up to 30 files of 5 GB each |
| `/status` | Shows the current edit |
| `/cancel` | Cancels the current edit |
| `/go` | Will start the edit (milestone 4) |

Text sent while an edit is collecting files is added to its brief. Messages from anyone but the
owner are ignored and logged.

Action-camera and phone clips are usually over 20 MB, so `/upload` is the normal route for video.
Send photos as files (not compressed photos) if you want full quality.

## Develop

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python tests/fixtures/make_fixtures.py   # only if you need to regenerate fixtures; needs FFmpeg
pytest
```

Tests use fakes for Telegram and R2 and never call a live service.

## Layout

```
app/modal_app.py     Modal app, image, web endpoint
app/gateway.py       FastAPI routes: Telegram webhook, upload page
app/orchestrator.py  job state machine
app/telegram.py      Bot API helpers
app/storage.py       R2 helpers
app/db.py            SQLite access (file on a Modal Volume)
app/config.py        settings from environment variables
spike/               milestone 0 renderer report and check scripts
tests/               pytest suite and tiny fixtures
```
