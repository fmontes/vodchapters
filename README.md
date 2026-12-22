# vodchapters

Adds chapters to recorded livestreams on YouTube. For each video it gets a transcript, generates chapter points with Codex, Hermes, or Antigravity, checks them against YouTube's rules and the published video, and writes them into the chapter section of the video description.

```
CHAPTERS

00:00 Welcome and guest introduction
05:18 Why designers resist AI tools
09:52 Automating design system documentation with an LLM
1:07:36 How the guest built their site with Cursor
```

It is built to be run unattended by an agent or a scheduler: every run can report as JSON, exit codes say what kind of problem occurred, and nothing waits on a browser unless you ask it to.

## How it works

For each video, newest first:

1. **Transcript.** If the stream went out through [Restream](https://restream.io), its transcript is downloaded from Restream's API. Otherwise the audio is downloaded with `yt-dlp` and transcribed on your machine with Whisper.
2. **Chapters.** The tool sends the instructions in `CHAPTER_PROMPT.md` to `codex`, `hermes`, or `agy` in `CHAPTER_BACKEND` order. It uses the first answer that can be normalized to the chapter format and passes YouTube's rules. There must be at least three chapters, starting at 00:00 in ascending order, with each chapter lasting at least 10 seconds.
3. **Publish.** The chapters are checked against the length of the published video, then written as the last section of the description under a `CHAPTERS` heading. A later run replaces that section and leaves everything above it as it was.

Every step saves its result, so a transcript is never fetched twice and an interrupted run continues where it stopped.

## Requirements

- A Mac for local transcription; mlx-whisper needs Apple silicon. The Restream path and publishing work anywhere Python does.
- Python 3.9 or newer, and `ffmpeg` on `PATH`.
- At least one configured chapter generation CLI. The tool looks for `codex` at `/opt/homebrew/bin/codex`, `hermes` on `PATH`, and `agy` at `~/.local/bin/agy`.
- A Google Cloud project with the YouTube Data API v3 enabled, for publishing.
- [Deno](https://deno.com), for the token provider that audio downloads need.
- One transcription engine for videos without a Restream transcript: MacWhisper's `mw` CLI, or mlx-whisper, which this project can install.

## Install

```bash
git clone https://github.com/fmontes/vodchapters.git
cd vodchapters
python -m venv .venv
.venv/bin/pip install -e .          # add '.[mlx]' to include mlx-whisper
cp .env.example .env
```

This puts the `vodchapters` command in `.venv/bin`. Run it by path, `.venv/bin/vodchapters`, or as `.venv/bin/python -m vodchapters`. It works from any directory.

YouTube requires Proof-of-Origin tokens for media downloads. Install the provider that creates them once:

```bash
mkdir -p vendor
git clone --depth 1 --branch 1.3.2 \
  https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git \
  vendor/bgutil-ytdlp-pot-provider
cd vendor/bgutil-ytdlp-pot-provider/server
deno install --allow-scripts=npm:canvas --frozen
cd ../../..
```

No YouTube account cookies or proxies are used for downloads.

## Configure

All settings live in `.env`; `.env.example` documents each one. Relative paths are relative to the project folder.

### YouTube (required to publish)

1. In Google Cloud, create an OAuth client of type "Desktop app" and download it as `client_secret.json` into the project folder.
2. On the OAuth consent screen, set the publishing status to "In production". While it is "Testing", Google revokes the login every 7 days. You do not need to submit the app for verification to use it yourself.
3. Set `YOUTUBE_CHANNEL_URL` to the channel's videos or streams page, and `YOUTUBE_CHANNEL_ID` to the channel that owns the videos.
4. Run `.venv/bin/vodchapters --auth` and approve access in the browser. It saves `token.json` and confirms the account can edit that channel's videos.

An API key is not enough: only OAuth can change a description.

### Restream (optional)

Create an application in Restream's developer portal with the scopes `stream.read` and `storage.read`, set `RESTREAM_CLIENT_ID`, `RESTREAM_CLIENT_SECRET` and `RESTREAM_REDIRECT_URI` in `.env`, then run:

```bash
.venv/bin/python -m vodchapters.restream --authorize
```

Open the authorization URL printed by the command and approve access.

Without Restream every video uses the audio path.

### Archive Restream recordings

Use `events` to list recent events newest first and `recordings` to check which files Restream has for an event. Both commands return JSON by default and accept `--text` for a table. Recording metadata includes filenames and expiry times.

```bash
.venv/bin/python -m vodchapters.restream events --limit 10
.venv/bin/python -m vodchapters.restream recordings --event-id 25741782-c7cb-4e28-aa01-13a9d903faad
```

Run the Restream module on its own to check OAuth refresh and fetch an available transcript. Use `acquire` to archive an event by its Restream UUID. Preview the local files first.

```bash
.venv/bin/python -m vodchapters.restream acquire \
  --event-id 25741782-c7cb-4e28-aa01-13a9d903faad \
  --date 2026-12-15 --slug devrel-con-un-ejercito-de-agentes --plan
```

`--plan` works offline and leaves the archive untouched. It lists recordings to verify or download and cameras to verify, import or download from Restream. Omit `--plan` to check the byte count and SHA-256 of each archived file and restore missing recordings. A mismatch stops the run. Repeating the command resumes interrupted recording transfers when the server confirms the saved ETag and range. The date and slug are optional and default to the event date and a slug derived from the title for new recordings.

Omit `--plan` and `acquire` also downloads each participant's isolated camera from Restream. The event recordings use the configured OAuth grant; the split cameras use the Restream session in your Chrome profile.

**Split cameras from the Chrome session.** No browser is launched. `acquire` copies Chrome's cookie store — `~/Library/Application Support/Google/Chrome/Default`, or `VODCHAPTERS_CHROME_PROFILE` if set — reads only the `restream.io` rows from that throwaway copy, decrypts them in memory with the system `openssl` tool and a key it reads from the login Keychain, and keeps cookies and access tokens on the running process. Nothing but the archive is written to disk; the cron's session cache is written only by the import command below. Chrome's own cookie file is never modified.

The Chrome session is opened lazily, on the first camera request, so `--plan` never touches Chrome, the Keychain or the network.

macOS asks for permission the first time a run reads `Chrome Safe Storage` from the Keychain. Approve it once and choose **Always Allow** so later runs are silent. The read requires your logged-in GUI session, such as a launchd `LaunchAgent` under `gui/$UID`. In a background daemon, `security` fails with `errSecInteractionNotAllowed` (36) even for an item you already approved. `acquire` verifies or restores the event recordings and writes `masters.json` before trying the camera source. If that source is unavailable and there are no local split-camera files for the event, `acquire` prints one actionable line to stderr and exits with code `3`. The weekly runner treats code `3` as **cameras pending**.

**The cache the cron uses.** The weekly run does not execute in your GUI session, so it cannot read that Keychain item (`security` exits 36 there). Import the session once from a GUI terminal — Terminal.app or a Herdr terminal — instead:

```bash
.venv/bin/python -m vodchapters.restream web-session-cache
```

That decrypts the same cookies from Chrome and writes only `refreshToken` and `refreshXsrfToken`, with their expiry, to `data/restream_web_session.json` (mode 0600). `acquire` still tries the Keychain first and falls back to this cache when the Keychain is unreadable; after a refresh it rewrites the cache when Restream rotates the refresh token. The cache holds no access token and no download URL. `web-session-cache --status` prints the cookie names and expiry without reading Chrome, the Keychain or the network. The cache *is* the cron's session: when the refresh token expires, sign in at <https://restream.io> in Chrome and rerun the import from the GUI session.

If the camera source rejects the session as expired, `acquire` reports `Restream camera source authorization expired. Renew access and rerun acquire.` Sign in once at <https://restream.io> in Chrome, then rerun. When Chrome holds no Restream session at all, the message names the profile it looked at and asks you to sign in through Chrome.

Cookie values, the Keychain password, access tokens and signed download URLs are never printed, logged or persisted; download URLs live in memory for the transfer only.

Manual downloads still work and still win for their participant: open **Restream Storage → Recordings → Download → Split video tracks**, save that Camera MKV as `restream-split/<slug>--<participant>--camera.mkv` under the archive directory — the same event slug as `acquire`, with kebab-case participant names such as `anibal-rojas` — and rerun `acquire` with the same event arguments. It imports the local file for that participant, verifies its byte count and SHA-256, and downloads the remaining cameras from the Chrome session. A second run verifies the same files without changing the archive.

Python callers can pass their own `camera_source` to `restream_archive.acquire()`; the source supplies `recordings()`, `metadata(suid)`, and `download_url(suid, file_name)`. `vodchapters.restream.WebSession` is the Chrome-backed one. The archive prefers existing local cameras and checks downloaded tracks against the source's file size.

`acquire` accepts `--dest DIR`. The default is `VODCHAPTERS_RESTREAM_DEST` if set, otherwise `~/Developer/business/ocorres/clips/masters`. Keep this directory private and outside version control. The archive requires a system with `flock`, hard links and `ffprobe`.

| Path under the archive | Contents |
| --- | --- |
| `video/` | Composite recordings and audio |
| `restream-split/<slug>--<participant>--camera.mkv` | One camera per participant, with names like `anibal-rojas` |
| `masters.json` | Recording metadata, file locations, sizes, checksums and camera lists |
| `.state/<event_id>-cameras.json` | Expected camera names saved before import so a retry requires the full set |
| `.acquire.lock` | Lock for archive updates |

### Transcription engine

| `TRANSCRIBER` | Engine | Notes |
| --- | --- | --- |
| `mw` (default) | MacWhisper's `mw` CLI | Uses the model selected in MacWhisper unless `TRANSCRIBER_MODEL` is set. |
| `mlx` | mlx-whisper on the Apple GPU | Defaults to Whisper large-v3-turbo, a 1.6 GB download on first use. |

On an M2 Max, mlx-whisper transcribed Spanish audio at about 38 times real time, roughly 2 minutes for a 75-minute video.

## Use

```bash
vodchapters --dry-run             # make chapters for the next 5 videos, publish nothing
vodchapters                       # process and publish the next 5 videos
vodchapters --batch-size 3
vodchapters --video VIDEO_ID      # one video
vodchapters --retry-failed        # include videos that failed before
vodchapters status                # counts, plus every video that is not completed
```

A dry run leaves the chapters in the data folder. Review or edit them there; the publishing run uses the saved file as it is.

To redo a video that is already completed:

```bash
vodchapters --video VIDEO_ID --force
```

`--force` needs `--video` and reuses the saved transcript and chapters. To regenerate the chapters, delete that video's file in the data folder's `chapters/` first.

### When the upload was trimmed

Restream records the whole stream, including any countdown that is later cut from the upload. Chapters timed against the full recording would all land late, so before publishing the tool compares the video's length with the transcript's. A video more than 60 seconds shorter fails and nothing is published.

Find out how much was cut, then move the saved chapters and publish:

```bash
vodchapters shift VIDEO_ID --seconds -309
vodchapters --video VIDEO_ID
```

`shift` drops chapters that fell inside the cut, refuses to write a result that breaks YouTube's rules, and changes only local files. If the cut was at the end, the timestamps are still right; publish with `--skip-trim-check` instead. Dry runs do not contact YouTube, so they skip this check.

### When Restream is still transcribing

Restream needs some minutes after a stream to produce its transcript. Until then the video is reported as `waiting` and skipped; run again later. To transcribe the YouTube audio now instead, add `--audio-fallback`.

## Running it from an agent or a script

Add `--json` to get exactly one JSON document on stdout. Progress text goes to stderr.

```json
{
  "ok": false,
  "exit_code": 2,
  "dry_run": false,
  "processed": 1,
  "completed": 0,
  "ready": 0,
  "waiting": 0,
  "failed": 1,
  "stopped": null,
  "next_action": "Read each failed episode's error and next_action.",
  "episodes": [
    {
      "video_id": "VIDEO_ID",
      "title": "The video's title",
      "status": "failed",
      "stage": "publish",
      "transcript_source": "restream",
      "transcript_note": null,
      "chapters_source": "cached",
      "audio_downloaded": false,
      "description_updated": false,
      "error": "published video is 309s shorter than its transcript; ...",
      "next_action": "Measure the real cut ..., then: ... shift VIDEO_ID --seconds -CUT ..."
    }
  ]
}
```

Each episode has a `status` of `completed`, `ready` (chapters exist after a dry run), `waiting`, `failed` or `blocked`, the `stage` it reached (`transcript`, `chapters` or `publish`), and a `next_action` that says what to do, including the exact command.

| Exit code | Meaning | What to do |
| --- | --- | --- |
| 0 | Every selected video finished | Nothing |
| 2 | A video failed, or the run could not start | Read `error` and `next_action` per episode |
| 3 | The YouTube login is missing, expired or revoked | A person runs `vodchapters --auth` |
| 4 | YouTube throttling or quota stopped the run, or Restream is still transcribing | Run again later; videos continue from where they stopped |

Only `--auth` opens a browser. Any other run with a dead login exits with code 3 within a second.

`status` and `shift` also take `--json`. `status` opens the database read-only.

## Changing how chapters are written

Edit `CHAPTER_PROMPT.md` for editorial rules, chapter title style, and what to skip. Keep the `{{TRANSCRIPT_PATH}}` and `{{EPISODE_TITLE}}` placeholders. Codex and Antigravity receive `chapter_schema.json`. The tool normalizes responses from all three backends and validates YouTube's chapter rules before saving.

To keep your own version out of git, copy it to a file ending in `.local.md`, which is ignored, and point `CHAPTER_PROMPT_PATH` at it.

- `CHAPTER_BACKEND` selects the backend order. Leave it blank or set it to `auto` to try `codex`, `hermes`, then `agy`. Use a single name or a comma-separated list such as `hermes,agy` to choose exactly which backends to try and in what order.
- `CHAPTER_TIMEOUT_SECONDS` sets the timeout for each backend attempt. The default is `900` seconds.

## Where things are kept

Transcripts live in the shared podcast data root at `~/Developer/business/ocorres/clips/transcripts`. Set `VODCHAPTERS_TRANSCRIPTS` to use another directory. The chapters, temporary files, state database, and Restream login live in the project's git-ignored `data/` folder by default. Set `CHAPTERS_DATA_DIR` to move those files elsewhere. The Restream recording archive has its own destination.

| Path | Contents |
| --- | --- |
| `~/Developer/business/ocorres/clips/transcripts/VIDEO_ID.json` | The transcript as segments with start and end in seconds. |
| `~/Developer/business/ocorres/clips/transcripts/restream/` | Restream's original transcript files. |
| `chapters/VIDEO_ID.json` | The chapters, plus `shift_seconds`, the offset `shift` has applied to them. |
| `state.sqlite3` | One row per video: `pending`, `completed`, `failed` or `blocked`, the stage it reached, and the error. |
| `restream_token.json` | The Restream login. |
| `restream_web_session.json` | The Chrome Restream session cache (0600) that the weekly run uses for split cameras. |

## Development

```bash
.venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest
```

The tests use a temporary data folder and a fake YouTube client; they never contact YouTube or Restream.

| Module | Responsibility |
| --- | --- |
| `cli.py` | Arguments, output, exit codes, and the `status` and `shift` commands. |
| `pipeline.py` | Selecting videos and taking each one through transcript, chapters and publish. |
| `transcripts.py` | Restream transcripts and the local Whisper engines. |
| `chapters.py` | Chapter generation with fallback, validation, shifting, and formatting. |
| `backends.py` | CLI runners, backend order, and chapter answer normalization. |
| `youtube.py` | Channel listing and audio download with `yt-dlp`, and the YouTube Data API. |
| `restream.py`, `auth.py` | Restream and Google logins. |
| `restream_archive.py` | Recording verification, resumable downloads and local import of split cameras. |
| `state.py`, `settings.py` | The progress database, and paths, constants and shared errors. |

## Limits

- Local transcription runs only on a Mac. There is no hosted-API engine yet.
- Audio downloads depend on `yt-dlp` keeping up with YouTube, and break from time to time when YouTube changes.
- The trim check can tell that a video was shortened, not where. Finding the exact cut is manual.

## License

MIT. See `LICENSE`.
