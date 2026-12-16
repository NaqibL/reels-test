# Setup guide

Everything you need to go from this repository to a working bot. Plan on about 45 minutes for
Part 1 (edits delivered as files) and another 45 for Part 2 (publishing to Instagram). Part 2 can
wait: the bot works fully without it and simply hides the publish buttons.

**Never paste a password, token or key into Telegram, a chat with an AI, or this repository.**
The only places they go are the prompts of `scripts/setup_secret.py` and the Modal dashboard.

## What you will have set up

| Service | What it is for | Cost |
|---|---|---|
| Telegram bot | The only interface you use | Free |
| Modal | Runs the code; scales to zero when idle | Monthly free credit, then pay per use. Set a budget in step 4 |
| Cloudflare R2 | Stores your clips and renders | Free up to 10 GB stored; media is deleted 7 days after an edit ends |
| Anthropic API | Plans each edit | Paid per use. My estimate is 10 to 30 US cents per plan or revision with the default model. Set a spend limit in step 3 |
| Meta developer app | Publishing and Instagram audio (Part 2) | Free |

## Part 1: the bot, edits and previews

### 0. On your computer

You need Python 3.12 and this repository.

```bash
git clone https://github.com/NaqibL/reels-test.git
cd reels-test
git checkout claude/build-spec-project-fgfgoe
python3.12 -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
```

### 1. Telegram (5 minutes)

1. In Telegram, open **@BotFather**, send `/newbot`, choose a name and a username. Keep the
   token it gives you (it looks like `1234567890:AAH...`).
2. Open **@userinfobot** and send it any message. Keep the number after `Id:`.

### 2. Cloudflare R2 (10 minutes)

1. Create a Cloudflare account and open **R2 Object Storage**. R2 asks for a payment card even on
   the free tier.
2. **Create bucket**. Name it, for example, `reels`. Keep the name.
3. On the R2 overview page, copy your **Account ID**.
4. **Manage R2 API Tokens > Create API token**. Permission **Object Read & Write**, applied to
   your bucket only. Keep the **Access Key ID** and **Secret Access Key**; they are shown once.
5. Open the bucket, **Settings > CORS policy > Add**, and paste this. It lets the upload page send
   large files from your phone straight to storage:

   ```json
   [{"AllowedOrigins": ["*"], "AllowedMethods": ["PUT"], "AllowedHeaders": ["content-type"], "MaxAgeSeconds": 3600}]
   ```

### 3. Anthropic (5 minutes)

1. Sign in at console.anthropic.com, add credit, and under **Limits** set a monthly spend limit.
2. **API keys > Create key**. Keep the key.

### 4. Modal (10 minutes)

1. Create an account at modal.com. In **Settings > Usage and billing**, set a budget.
2. In your terminal: `modal setup` and follow the browser prompt.
3. Create the secret by answering prompts. What you type is not shown or stored on disk:

   ```bash
   python scripts/setup_secret.py
   ```

   Press Enter at the Meta question to skip Instagram for now. The script also invents the
   webhook secret for you. The default planner model is `claude-opus-5-5`.

### 5. Deploy (5 minutes)

```bash
modal deploy -m app.modal_app
modal run -m app.modal_app::set_webhook
```

The first deploy builds two images and takes several minutes. `set_webhook` prints the URL
Telegram will call. Run it again only if that URL ever changes.

### 6. Try it

Work down this list. Each line is something a milestone promised.

1. Send the bot `/start`. It replies with its commands.
2. Ask a friend to message the bot. They get no reply. (`modal app logs reel-pipeline` shows
   `ignored update`.)
3. Send one photo and one short clip (under 20 MB), then `/status`. It shows 1 video and 1 photo.
4. Send `/upload`, open the link on your phone, pick a clip over 20 MB, and press Upload. The bot
   confirms the file was added.
5. Type what you want, for example `Niseko powder day, fast cuts, title "Japan 2027"`, then `/go`.
6. After a few minutes a preview video arrives with **Approve**, **Revise** and **Cancel**.
7. Reply in plain words, for example `shorter, and start with the jump`. A new preview arrives.
8. Tap **Approve**. Then tap **Send me the file**. The full-quality MP4 arrives as a document;
   save it and post it from the Instagram app, adding music there.

### How to get good results

- Action-camera and phone videos are almost always over 20 MB, so `/upload` is the normal way to
  send video. One link takes up to 30 files of up to 5 GB each.
- Send photos **as files** (paperclip > File) to keep full quality. iPhone HEIC photos work.
- The brief can be one line. Say the place, the mood, anything that must be in, and a length if
  you care. With no length given, a Reel comes out at 12 to 20 seconds.
- Write `story` in the brief to get a Story-length edit.
- The file has no music unless you chose a saved Instagram audio (Part 2). Its sound is either
  silent or the clips' own sound.

## Part 2: publishing to Instagram

Instagram's rules for this: the account must be a **Creator or Business** account **linked to a
Facebook Page**, and the app must use **Facebook Login**. Only tracks that Instagram clears for
apps can be found or attached, so some songs you see in the app will not appear.

> I could not open Meta's documentation while building this, so the Instagram code follows the
> build spec and steps 9 to 11 below are written from memory of Meta's dashboard. Menu names may
> differ. Where they do, the two pages to trust are **Content Publishing** and **Instagram Audio
> API** under developers.facebook.com/docs/instagram-platform. See "Not yet verified" at the end.

### 7. Instagram account

1. Instagram app: **Settings > Account type and tools > Switch to professional account**, choose
   Creator or Business.
2. Create a Facebook Page if you have none, then link it: Instagram app > **Edit profile > Page**.

### 8. Meta developer app

1. Go to developers.facebook.com, register as a developer, and **Create app**. Choose the use
   case that covers managing Instagram content, with **Facebook Login** (not "Instagram Login").
2. In the app dashboard, add the **Instagram** product if it is not already there.
3. **App settings > Basic**: copy the **App ID** and **App secret**.
4. Leave the app in **Development** mode. You are its admin, which is expected to be enough for
   your own account (this is one of the unverified points).

### 9. Find your Instagram account ID and a user token

1. Open **Tools > Graph API Explorer**. Select your app.
2. Under permissions, add `instagram_basic`, `instagram_content_publish`, `pages_show_list`,
   `pages_read_engagement` and `business_management`, plus any permission the Instagram Audio API
   page lists. Click **Generate Access Token** and approve it for your Page and Instagram account.
3. In the query box run `me/accounts?fields=name,instagram_business_account{id,username}`.
   The `id` inside `instagram_business_account` is your **IG_USER_ID**.
4. Note the API version shown next to the query box (for example `v24.0`). That is your
   **GRAPH_API_VERSION**.
5. Keep the access token from step 2 on screen for step 11. It only lasts about an hour.

### 10. Add the Meta values and redeploy

```bash
python scripts/setup_secret.py        # answer everything again, this time including the Meta values
modal deploy -m app.modal_app
```

### 11. Hand the token to the bot

```bash
modal run -m app.modal_app::connect_instagram --token "PASTE_THE_TOKEN_HERE"
```

The bot swaps it for a long-lived token (about 60 days), stores it in its database, and messages
you `Instagram connected as @yourname`. A daily job renews it once fewer than 14 days remain and
messages you if that ever fails. To clear the token from your shell history afterwards:
`history -d $(history 1)` in bash, or start the command with a space in zsh.

### 12. Try it

Use a throwaway edit and be ready to delete the post. **This publishes for real.**

1. Make an edit as in step 6 and approve it. The delivery message now also shows **Publish as
   Reel** and **Publish as Story**.
2. Tap **Publish as Reel**. The bot shows the caption, audio and mix. Nothing is posted yet.
   Send new text if you want a different caption, then tap **Publish as Reel** again.
3. Tap **Publish now**. A minute or two later the bot replies with the post's link.
4. Repeat with **Publish as Story**.
5. To see the failure alert work: `modal run -m app.modal_app::housekeeping --force-refresh`
   renews the token now. To force a failure, change `META_APP_SECRET` to a wrong value in the
   Modal secret, redeploy, run it again, and the bot messages you the reason. Then put it back.

### 13. Instagram audio and cutting to the beat

1. `/audio blinding lights` searches. The bot lists up to five matches and sends a playable
   preview for those Instagram provides one for.
2. `/saveaudio 1 gym` saves match 1 under the nickname `gym` and measures its beat.
3. `/audios` lists what you have saved.
4. In a brief, write `use my gym track`. The edit is cut to that track's beat, the preview has a
   stand-in copy of the track mixed in, and publishing as a Reel attaches the real audio.

Things to know about audio:

- Instagram always plays an attached track **from its start**. There is no way to choose a section.
- Instagram offers no preview of a Reel with its real audio. The bot's preview uses the track's
  preview file as a stand-in, so treat your first few published Reels as the real test of whether
  the cuts land on the beat, and tell me if they are consistently early or late.
- A track with no preview file can still be attached, but the edit cannot be cut to its beat.
- Audio cannot be attached to Stories.
- If a search finds nothing, make the edit without music, take the file, and add the audio in the
  Instagram app.

## Everyday commands

| Command | What it does |
|---|---|
| `/new` | Start an edit. Sending media with none open starts one too |
| `/upload` | Link for files over 20 MB |
| `/go` | You have sent everything; make the edit |
| `/status` | Where the current edit is |
| `/retry` | Run a failed step again |
| `/cancel` | Drop the current edit |
| `/audio <name>` | Search Instagram audio |
| `/saveaudio <number> <nickname>` | Save a search result |
| `/audios` | List saved audio |

Plain text means different things at different moments: while collecting it is added to the
brief; after a preview it is a change request; after the final render it sets the post caption.

## When something goes wrong

| Symptom | What to check |
|---|---|
| The bot never replies | Run `modal run -m app.modal_app::set_webhook` again. Check `OWNER_TELEGRAM_ID` is your number, not the bot's |
| Upload page says "storage refused the file" | The CORS policy from step 2.5 is missing on the bucket |
| "Reading your files failed" | One file is not a readable photo or video. `/cancel`, start again without it, or `/retry` |
| "Planning the edit failed (… HTTP 401)" | The Anthropic key is wrong or out of credit |
| "Planning the edit failed (… HTTP 404)" | `PLANNER_MODEL` names a model your key cannot use |
| A step seems stuck for over 15 minutes | `/cancel` and start again; `modal app logs reel-pipeline` shows why |
| "Instagram rejected the access token" | Repeat steps 9 and 11 |
| "Publishing did not finish … It may still have been posted" | Look at your Instagram profile before tapping publish again. The bot never retries a publish on its own |

Logs: `modal app logs reel-pipeline`. Costs: the Modal and Anthropic dashboards.

## Not yet verified

These could not be checked from where the code was written. None stops Part 1.

| Item | Why it matters | What to do |
|---|---|---|
| Nothing has run on Modal, Telegram, R2 or Anthropic yet | All 60 automated tests use stand-ins for those services | Step 6 is the first real run; send me any error text |
| Instagram endpoints and field names | Built from the spec, not from Meta's live docs | Compare `app/instagram.py` with the two Meta pages before step 12 |
| Whether a Development-mode app can publish and search audio for its own admin | If not, Meta app review is needed | Step 12 will show an error naming the missing permission |
| Token lifetime and the renewal call | The daily renewal assumes the long-lived token exchange can be repeated | Step 12.5 tests it |
| `should_loop_audio` | Appears in Meta's example but not its field table; the bot does not send it | Nothing, unless looping matters to you |
| Telegram's 20 MB bot download limit | Taken from memory | If small videos are refused, use `/upload` |
| Reel and Story limits | Coded as 3 s to 3 min for Reels and up to 60 s for Stories | Check against the Content Publishing page |
| Beat detection on real songs | Tested on a synthetic 120 BPM track only | Listen to the first previews with a saved audio |
