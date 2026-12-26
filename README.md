# MusicBot

[![CI](https://github.com/shaygrizz/MusicBot/actions/workflows/ci.yml/badge.svg)](https://github.com/shaygrizz/MusicBot/actions/workflows/ci.yml)

Telegram bot that finds and delivers music, with a companion Mini App dashboard for favorites, stats and playback.

Search by title, artist, a remembered lyric line, a link, or a voice/video message. Typos are tolerated.

## Features

- **Smart search.** Queries run across YouTube Music, SoundCloud, Audius and catalog APIs (Deezer, iTunes) in parallel and are verified against the catalog.
- **Exact tracks first.** Original studio versions rank above covers, remixes, live takes and truncated uploads. Ambiguous titles resolve to the most popular song.
- **Lyrics and typo tolerance.** Find a song from a line you remember; misspelled titles and artist names are corrected.
- **Recognition.** Identify a song from voice, audio, video, or a TikTok/Instagram link (ShazamIO).
- **Resilient downloads.** Each track falls back through multiple sources, and the downloaded file length is checked against the catalog.
- **Playlists and albums.** Send a YouTube, YouTube Music or Spotify playlist or album link: the bot lists the songs, sends them to the chat in batches (with Stop) or adds them all to favorites.
- **Songs from other bots.** Forward audio from other bots or chats; the bot collects them and adds them to favorites, playing them from Telegram's own copy.
- **Mini App dashboard.** Favorites, listening stats, a full player with repeat, and hand-off to chat playback.
- **Languages.** English, Russian and Italian in the bot and the Mini App. `/start` asks for the language first;
  it can be changed later in `/settings` or in the Mini App profile (one choice for both).

## Stack

Python 3.12 · aiogram 3 · yt-dlp · ytmusicapi · aiohttp · SQLite · ffmpeg

## Quick start

```bash
git clone https://github.com/shaygrizz/MusicBot.git
cd MusicBot
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                  # set BOT_TOKEN
python -m musicbot
```

`run.sh` (Linux/macOS) and `run.bat` (Windows) do the same in one step.
Without `WEBAPP_URL`, the bot opens a Cloudflare tunnel for the dashboard automatically.
Song recognition additionally needs `shazamio` (see `requirements-docker.txt`).

## Configuration

| Variable | Purpose |
|---|---|
| `BOT_TOKEN` | Token from @BotFather (required) |
| `ALLOWED_USERS` | Comma-separated Telegram IDs allowed to use the bot; empty means everyone |
| `ADMIN_USERS` | Telegram IDs with access to `/admin` |
| `WEBAPP_URL` | Permanent HTTPS address of the dashboard; empty starts a tunnel |
| `AUDIO_QUALITY` | `fast` for smaller, quicker files |
| `DATA_DIR` | Where the database, avatars, favorites cache and `cookies.txt` live |
| `SEARCH_FAST_DEADLINE` | Seconds to wait for fast sources (default `3`); raise it on slow hosts |
| `PLAYLIST_BATCH` | Songs sent per tap from a playlist (default `10`) |
| `PLAYLIST_MAX` | Most songs read from one playlist link (default `200`) |
| `PLAYLIST_JOBS` | Playlists sent at the same time across all users (default `2`) |
| `AUDIO_CACHE_MB` | Shared disk cache in MiB (default `1000`). Set to `0` to disable caching and automatic full-track prefetch in chat. |
| `FAV_CACHE_MB` | Disk space for the favorites audio cache (default `1500`) |

## Download behavior

The bot reuses Telegram file IDs and local audio before contacting a source. Keep `DATA_DIR` on persistent storage so these caches and the seven-day button records survive deployments. Leave room for SQLite and temporary downloads.

Simultaneous requests for the same track share a download in each bot process. During a YouTube verification or rate-limit pause, both eligible backup providers start immediately, preferring SoundCloud and Audius. Otherwise the second provider starts after the first fails or takes 350 ms. At most two backup providers compete for one track. Playlists report missed tracks and continue without waiting for the pause to expire. An unavailable cover can add up to 250 ms after audio processing.

On a disk miss, the Mini App, Wave and favorites can recover a previously delivered file from Telegram by YouTube video ID or an unambiguous indexed catalog match. The bot checks file size and duration before caching it again. Private forwarded files are excluded. Favorites backfill and Wave's five-track lookahead remain enabled.

Standard MP3 and M4A files that fit the bot's size limit keep their quality. Large audio files can be converted to MP3 at a lower bitrate, down to 64 kbps. If even that exceeds the budget, the bot reports a size error.

Check the logs for `скачано способом` (source and elapsed time), `аудио: диск` (disk cache) and `отправка` (total time after callback acknowledgement). Source availability depends on the host and the track. A successful search does not guarantee a downloadable recording.

## Project layout

```
musicbot/
  bot.py            Telegram handlers and startup
  playlist_bot.py   playlist links and forwarded songs (handlers)
  playlists.py      reading YouTube, YouTube Music and Spotify playlists
  search/           queries, catalogs, exact-track ranking, lyrics, versions, fetch with fallbacks
  download/         fallback chain, YouTube access, media checks
  providers/        hitmotop and Audius clients
  web/              Mini App server (app.py) and page (static/)
  db.py, paths.py, favorites.py, favcache.py, recognize.py, tunnel.py, texts.py
tests/              offline unit tests
docs/               architecture notes
```

See [docs/architecture.md](docs/architecture.md) for how the parts fit together.

## Development

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check .
pytest
```

Tests run offline: catalog and source responses are faked, so they are fast and stable.

## Deployment

A `Dockerfile` is included. The image bundles Python 3.12, Node.js (yt-dlp's JS runtime) and ffmpeg. The bot now runs on Bothost: mount persistent storage at `/data` and set `BOT_TOKEN` and the other variables (`DATA_DIR`, `WEBAPP_HOST`, `WEBAPP_PORT`, `WEBAPP_URL`, `ADMIN_USERS`, `SEARCH_FAST_DEADLINE`) in the host's settings.

A YouTube verification challenge or HTTP 429 pauses player access for 2 minutes. Repeated refusals double the delay up to 30 minutes. The next user request tests recovery. The admin Search tab shows the last observed player state and the remaining pause. Metadata search, local files and other audio providers continue to work. A personal YouTube session is not required and may expose your account to restrictions.

The optional `DATA_DIR/cookies.txt` is a private Netscape-format file. Keep it out of Git and logs. The bot reads only unexpired YouTube-domain entries (including session entries) into a separate in-memory copy for each yt-dlp request. The startup log reports file status only. `loaded` does not verify login or guarantee access. Do not attach a personal account to a public bot.

During player pauses the normal search returns a named, duration-checked alternative as soon as the catalog confirms it. Deep search keeps its broader search window. If a Telegram restore is still running after 250 ms during a pause, the normal backups start alongside it. A cache miss starts them immediately.

## Disclaimer

A personal project. Some fallback sources are third-party aggregators that are not licensed by rights holders; use the bot only for content you have the right to download, and respect each service's terms.

## License

[MIT](LICENSE)

### Recognition and rare-track checks

A matched recording immediately gets an audio button. The bot looks for a source in the background when prefetch is enabled. The full list of versions remains available on demand. A source may be unavailable even after a correct identification.

The recognition worker processes up to three excerpts within a 24-second budget including queue time. On a first no-match it can try the older fingerprint generator in ShazamIO 0.8.1. Both generators use the same service. Up to two recognition jobs run at once. The last 128 successful audio fingerprints are cached in memory. When recognition fails, a title in the audio tags or a structured filename can trigger a clearly labelled text search. These searches send the artist and title to the configured providers.

Run these from the project root after installation. Offline tests use synthetic search results. The live benchmark contacts external services only when explicitly selected.

```bash
pytest
python -m tools.rare_music --list
python -m tools.rare_music --live
python -m tools.rare_music --live --deep --case kuunatic
```

For one case, add `--sample /path/to/clip.ogg` to check recognition or `--fetch` to test an authorized download in a temporary directory. The report separates metadata matches, rank, source, and file checks. Search latency excludes recognition, file transfer and Telegram. It exits with status 1 if any requested case misses. No bot token or paid account is required.

### MusicBot 1.1

- Exact catalog tracks sent through the bot can be found again by artist and title in SQLite. The index checks duration, preserves version names, and uses ISRC when supplied. Concurrent requests for one URL share the first Telegram upload. New forwards saved to favorites use an owner-specific key. Existing cache rows are retained and are not bulk-indexed.
- An empty regular search triggers deep search. This includes Internet Archive audio marked CC0 or public domain. The downloader rechecks access, license, selected file and size before accepting a recording. The same upload and duration limits apply to all sources.
- After normal recognition misses, clips from 5 to under 25 seconds can also be checked for 0.9× and 1.1× playback. The same 24-second overall budget applies.
- The admin panel has a Search analytics tab. Search measures non-empty bot results, download measures retrieval when a button needs a file, and delivery measures successful audio sends through those buttons. Each series retains 500 outcomes in memory and resets on restart. Provider rows show results or accepted files, failures, and temporary pauses after repeated access errors. Set ADMIN_SEARCH_MISSES=1 only if the admin should see recent unsuccessful text queries.
- Keep the existing persistent DATA_DIR and bot token. Startup creates the recording index and leaves user tables in place. GET /healthz reports the running version. No new dependencies are needed for the hosted Docker build.

Run `python -m tools.rare_music --validate` for 1,000 offline query variants over 200 recordings. These tests assume a provider returned the intended candidate. They test filtering and ranking only. Run `python -m tools.rare_music --suite --live --limit 18` for a paced sample with actual providers. Match checking is deliberately strict and can miss alternate spellings.
