# Reel pipeline

A single-user Telegram bot that turns your photos and clips plus a short brief into a finished
9:16 Instagram Reel or Story. You only ever use Telegram. The code runs on Modal, media lives in
Cloudflare R2, Claude plans each edit, and FFmpeg renders it.

**To set it up, follow [SETUP.md](SETUP.md).** It is a step-by-step guide with a test for every
feature and a list of what has not been verified against live services yet.

## How it works

1. You send media and a brief, then `/go`.
2. A worker probes each file and extracts small frames.
3. Claude looks at the frames and the brief and writes an edit spec (JSON). It never touches media.
4. A worker renders a low-resolution preview; the bot sends it with Approve, Revise and Cancel.
5. A change request in plain words produces a new spec version and a new preview.
6. Approve renders the full-quality file.
7. You choose: publish as a Reel, publish as a Story, or receive the file.

Nothing is published without two taps on that specific render, and a publish is never retried
automatically.

## Layout

```
app/modal_app.py     Modal app: web endpoint, worker function, daily scheduled function
app/gateway.py       FastAPI routes: Telegram webhook, upload page, internal callbacks
app/orchestrator.py  job state machine and the pipeline that drives it
app/stages.py        analyse, plan, render, beats, publish: plain functions run by workers
app/planner.py       prompt building, Claude call, validation, one repair attempt
app/spec.py          pydantic models and validation for the edit spec
app/render/probe.py  ffprobe, keyframes, upright JPEG copies of photos
app/render/build.py  edit spec -> one FFmpeg command (single pass)
app/render/beats.py  beat detection: ffmpeg-skill first, librosa fallback
app/instagram.py     Graph API client
app/storage.py       R2 helpers
app/db.py            SQLite access (file on a Modal Volume)
app/telegram.py      Bot API helpers
app/config.py        settings from environment variables
scripts/setup_secret.py   creates the Modal secret from prompts
spike/               milestone 0 renderer report and check scripts
tests/               pytest suite and tiny fixtures
```

## Design notes

- **Renderer.** Our own single-pass FFmpeg builder: one encode, per-clip framing, mixed cuts and
  crossfades, HDR phone footage converted to standard colour. `kajisho5/ffmpeg-skill` (MIT,
  pinned to commit `041d3f3`) is installed in the worker image for beat detection and a Reels
  compliance check. See `spike/REPORT.md` for the comparison.
- **One database writer.** Only the web container writes SQLite. Workers get everything they need
  in their payload and report back through an authenticated internal route.
- **Large media.** FFmpeg reads sources through presigned URLs and fetches only the parts it
  needs, so a 4 GB clip is not downloaded to trim two seconds from it.
- **Secrets.** All in one Modal secret, read from environment variables. The Instagram token lives
  in the database. Tokens are kept out of logs, errors and Telegram replies.

## Develop

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

Tests need FFmpeg 6.1 or later and use stand-ins for Telegram, R2, Anthropic and Meta. No test
can publish. Two extras:

```bash
python tests/fixtures/make_fixtures.py     # regenerate the fixtures
python -m app.render.build tests/fixtures/spec_basic.json \
  --asset a1=tests/fixtures/clip_landscape.mp4 --asset a2=tests/fixtures/clip_portrait.mp4 \
  --asset a3=tests/fixtures/photo.jpg -o out.mp4            # render a spec from the command line
```

Beat-detection tests run when `FFMPEG_SKILL_DIR` points at a checkout of ffmpeg-skill or when
`librosa` is installed; otherwise they are skipped.
