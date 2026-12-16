# Milestone 0: renderer spike report

Tested `kajisho5/ffmpeg-skill` at commit `041d3f3a8ef97c76a248ea68db72eff2271f3cf9`
(version 4.40.16, 12 Dec 2026) on Ubuntu 24.04, FFmpeg 6.1.1, Python 3.12, 16 Dec 2026.

## Checks

| Check | Result | Evidence |
|---|---|---|
| Runs headless with FFmpeg 6.1+ | Pass, with one gap | Ran as subprocesses with `--json`; standard library only. Not run inside Modal itself (needs the owner's account). |
| Two clips + still with slow zoom + crossfade + caption, 1080x1920 at 30 fps | Pass, with a pre-step | The still is not accepted inside `project.json`; `insert.py --zoom in` first turns it into a clip. Output: H.264 High, yuv420p, AAC 48 kHz stereo, faststart, passes its own `check.py --platform reels`. |
| Beat times with a confidence value | Pass | 120 BPM fixture: 120.0 BPM, 33 beats, confidence 0.68, worst error 0.7 ms. Takes 0.4 s. |
| Snapped cuts within 40 ms of a beat | Pass | `cut.py --snap beats` moved 0.58 s and 2.91 s to 0.5007 s and 3.0007 s. A render with cuts placed on beats had every cut on the grid. |
| 15 s Reel in under two minutes on two cores | Pass, thin margin | 74 s for `render.py`, 112 s including the per-clip pre-pass the edit spec needs. A single-pass FFmpeg command for the same edit took 28 s. |
| Licence at the pinned commit is MIT | Pass | `LICENSE` |
| Deterministic (project rule) | Pass | Two renders of one project gave identical SHA-256. |

## Gaps between `project.json` and this project's edit spec

- **One transition for the whole edit.** The edit spec sets `transition_in` per segment. Mixing cuts
  and crossfades needs several `join.py` calls, each one more re-encode.
- **No per-clip `fit` or `focus`.** `project.json` has one frame-wide fit. Per-clip focus crop
  (`fit.py --crop-x/--crop-y`) and contain-on-blur (`fit.py --fit blur`) both work, as a pre-pass per segment.
- **Five or more lossy encodes per render** (clips, join, fit, overlays, export, plus the pre-pass).
  This is why it is about four times slower than one pass.
- **Captions via `overlays[].text`** ignore the Instagram safe area unless a margin is set, and the
  margin applies to all sides, so text wraps early. Needs care in the adapter.
- **`--snap beats` snaps source in/out points**, not timeline positions. Placing cuts on the music's
  beats is arithmetic on the beat list in our own validator; only the beat detection is reused.
- **Fixture caveat.** Beat detection was tested on a synthetic kick track only. Real songs are harder;
  milestone 6 should compare against `librosa` on a real preview file.
- **Modal image.** Debian bookworm ships FFmpeg 5.1, below the 6.1 the tool needs. The image must use
  a newer base or a static FFmpeg build.

## Recommendation

By the spec's rule every check passes, so the default outcome is **adopt**.

My recommendation is **partial use** instead: ffmpeg-skill for beat detection, probing and the Reels
compliance check; our own single-pass builder in `render/build.py` for the render. The edit spec maps
onto one FFmpeg filter graph directly, it renders in a quarter of the time with one lossy encode
instead of five or more, and the adapter for full adoption would be about as much code as the builder.
This departs from the spec's adopt rule, so it is the owner's decision.

## Reproduce

    python tests/fixtures/make_fixtures.py
    python spike/check_output.py <render.mp4> --duration 15
    python spike/check_beats.py --cuts 0.5,2.0 --beats <beats.json> --expect-bpm 120
