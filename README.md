# Curator

A self-hosted web app that tidies music and audiobooks before they reach Plex.

Drop new files into an inbox folder. Curator identifies them, fixes their tags and file names, throws out duplicates (keeping the best copy) and moves them into your Plex library. Anything it isn't sure about waits in a review queue in the web UI.

![Dashboard: running imports, review counts, storage and recent events](docs/screenshots/dashboard.png)

## Music

- **Identifies** each album on MusicBrainz using its tags and, when the files have none, AcoustID audio fingerprints. Matching, tagging and moving are done by [beets](https://beets.io).
- **Names files the way MusicBrainz Picard does**, so new albums sit next to existing ones: `Artist/Album/[disc-]NN [Track Artist - ]Title.ext`.
- **Adds cover art, lyrics and ReplayGain** while importing.
- **Imports partial albums as they are.** Missing tracks alone never send an album to review.
- **Removes duplicates.** A duplicate is *the same track of the same release*, such as `Song.mp3` + `Song (1).mp3`, or an album imported twice. Live versions, remasters and compilation appearances are different releases and are never touched. The best copy wins:
  complete > lossless > bit depth > sample rate > bitrate > tidy file name.
  The other copies go to quarantine, not the bin.
- **Cleans up the existing library on demand.** The first start reads the library's tags, writing and moving nothing. **Duplicates → Scan library** then lists every duplicate group and every album split across folders (e.g. `Voulez-Vous` vs `Voulez‐vous`). You quarantine and merge them from the UI.
- **Fills in Plex artist photos and bios** where Plex has none, from MusicBrainz, Wikidata and Wikipedia, plus fanart.tv if you add a key. This runs nightly.

![Duplicates: each group lists every copy, with the one to keep ticked](docs/screenshots/duplicates.png)

## Audiobooks

- **Identifies each book on Audible** by title, author and running time. The running time tells apart abridged and unabridged editions, full-cast remakes and so on.
  An optional local LLM (Ollama) reads messy names like `Tom Clancy - Threat Vector - Mark Greaney` or `Jack Reacher 04 - Running Blind [Lee Child.2000]`.
- **Builds one tagged `.m4b` per book** in `Author/Book/Book.m4b`:
  - Multi-file MP3 books are merged.
  - Chapter names come from Audible when the length matches, otherwise one chapter per file.
  - Cover art and series info are embedded.
- **The artist is always the author.** The narrator is stored as composer and in a `NARRATOR` tag.
- **Sets author photos and bios in Plex** from Audible (Audnexus) or Open Library, and adds each book's summary.
- **Adds genres** from Audible (broad ones like *Science Fiction & Fantasy*) after `Audiobook`, in the file and in Plex. **Audiobooks → Scan & update genres** does the whole library.
- **Duplicates:** the same book (Audible ASIN) is kept once, best copy first.
- **Migrates an old audiobook folder** (`BOOKS_LEGACY`) without touching it, so the old Plex library keeps working until you remove it.

When a match isn't certain, the review page shows the Audible candidates side by side, with your copy's running time against each:

![Audiobook review: three Audible candidates with scores and running times](docs/screenshots/review-audiobook.png)

![Audiobooks: every built book with its series, genres, narrator, length and Plex status](docs/screenshots/audiobooks.png)

## Quarantine

Removed files are moved to a quarantine folder that mirrors their original location. Restore or delete them on the Quarantine page. After `QUARANTINE_DAYS` (default 30) they're deleted automatically.

## Setup

Run it with Docker (see [docker-compose.yml](docker-compose.yml)). Mount your media **at the same paths Plex sees**, so Curator can tell Plex exactly which folder to rescan. Keep the inbox and quarantine on the same disk as the library, so moves are instant renames.

| Variable | Meaning |
|---|---|
| `MUSIC_LIBRARY` | Folder your Plex music library points at |
| `MUSIC_INBOX`, `MUSIC_QUARANTINE` | Where you drop music / where removed files go |
| `BOOKS_LIBRARY` | Folder for the (new) Plex audiobook library |
| `BOOKS_INBOX`, `BOOKS_QUARANTINE` | Same for audiobooks |
| `BOOKS_LEGACY` | Optional old audiobook folder to migrate from (never modified) |
| `PLEX_URL`, `PLEX_TOKEN` | Plex server (use `http://` and the LAN address) |
| `ADMIN_PASSWORD` | Password for the web UI |
| `AUDIBLE_REGION` | `us` (default), `ca`, `uk`, `au`, `de`, ... |
| `OLLAMA_URL`, `OLLAMA_MODEL` | Optional local LLM for audiobook names (default model `qwen3.5:9b`) |
| `FANART_API_KEY` | Optional, better artist photos |
| `ACOUSTID_API_KEY` | Optional, your own AcoustID key |
| `MUSIC_AUTO_DISTANCE` | MusicBrainz distance accepted without review (default `0.06`) |
| `BOOK_AUTO_SCORE` | Audible match score accepted without review (default `0.82`) |
| `QUARANTINE_DAYS` | Days before quarantined files are deleted (default 30) |
| `SETTLE_SECONDS` | Wait this long after the last change before importing a drop (default 120) |
| `SYNC_AT` | Nightly library sync + artist art time, `HH:MM` (default `04:00`) |
| `BOOK_WORKERS` | Audiobooks converted in parallel (default 1) |
| `LYRICS`, `REPLAYGAIN` | `false` to turn these off |

The web UI listens on port 8585.

### Plex audiobook library

**Settings → Create Plex audiobook library** creates a Music-type library at `BOOKS_LIBRARY` with these settings:

- On: *Prefer local metadata*, *Store track progress*.
- Off: lyrics, reviews, popular tracks and sonic analysis.

## How it decides

- **Music:** beets' MusicBrainz distance. At or below `MUSIC_AUTO_DISTANCE`, with beets' "strong" recommendation, the album is imported automatically. Otherwise the candidates are shown for you to pick, paste a release URL, or import with the current tags.
- **Audiobooks:** a score from title (50%), author (30%) and running time (20%). A book is built automatically only when the score is at least `BOOK_AUTO_SCORE` and all of the following hold:
  - the title matches closely,
  - the author matches,
  - the length is within 20% of Audible's.

  When the length differs by more than 10%, Audible's narrator isn't trusted, because it's probably a different recording.

In a test on 35 books from a real library, about 85% were identified automatically. The rest were abridged editions, books missing from Audible, or bundles.

## Development

```
python -m venv .venv && .venv/Scripts/pip install -r requirements.txt pytest
python -m pytest tests
DATA_DIR=./data MUSIC_LIBRARY=... python -m curator serve
```

You need `ffmpeg` to build audiobooks and `fpcalc` (Chromaprint) for fingerprints. The Docker image includes both.

The screenshots above use made-up books and artists. `python docs/screenshots/make_screenshots.py` regenerates them (needs Chrome or Edge).

## License

GPL-3.0. Curator uses beets (MIT), MusicBrainz, AcoustID, Audnexus and the Audible catalogue API. Please respect their rate limits and terms.
