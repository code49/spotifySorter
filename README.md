# Spotify Playlist Sorter

An intelligent, stateful Spotify utility that reads a playlist and sorts its tracks into smaller, vibe-categorized sub-playlists using AI grouping recommendations from the Antigravity CLI (`agy`).

It supports full, initial sorting as well as smart **incremental syncs**—allowing you to add or remove tracks in your source playlist and cleanly update your target playlists without duplication.

---

## Features

- **Spotify Web API Compliance**: Implements the modern `/v1/playlists/{id}/items` and `/v1/me/playlists` endpoints, bypassing deprecated endpoints to ensure reliable operations.
- **AI-Powered Categorization**: Leverages the Antigravity CLI (`agy`) to analyze track metadata and logically group them by genre, vibe, or energy.
- **Custom Sort Queries**: Direct the AI's sorting criteria using customized rules (e.g., `group by decade` or `separate into chill pop, acoustic, and high-energy rock`).
- **Stateful Incremental Syncing**: Saves sorting state files in a local `states/` directory (tracked under Git). Subsequent runs identify additions or removals on the source playlist, letting you incrementally update your sorted sub-playlists on Spotify.
- **Complete Playlist Re-sorting**: Allows you to perform a full re-sort from scratch—automatically deleting existing sub-playlists on Spotify, re-scanning the unsorted playlist, obtaining fresh AI grouping proposals, and creating updated sub-playlists with new descriptions, titles, and track assignments.
- **Artist & Sub-Artist Collections**: Builds and semi-automatically maintains chronological discography playlists across one or more artists and sub-artists, keeping first-appearance original releases via base-title clustering and optional `agy` semantic filtering.
- **Mixes (Combined Collections + Similar Artists)**: Combines multiple saved collections into a single Spotify playlist (`interleaved`, `chronological`, or `grouped`) and uses `agy` to suggest stylistically similar artists to add as linked collections.
- **Out-of-Sync Verification**: Automatically detects if you've made manual modifications to target playlists directly on Spotify. Offers choices to either revert Spotify to match your local state or update your local state to adopt your Spotify changes.
- **Timestamps**: Programmatically maintains a `(Last sorted: YYYY-MM-DD HH:MM)` tag at the end of every sub-playlist's description, keeping you informed of when edits occurred.
- **NixOS Dev Support**: Native, reproducible development environment via `shell.nix`.

---

## Project Structure
- **[spotify_sorter.py](spotify_sorter.py)**: The main script handling Spotify Web API requests, CLI parsing, AI prompt formatting, diffing logic, and state management.
- **[collections_manager.py](collections_manager.py)**: Collection management module handling artist discography scans, chronological sorting, base-title clustering, and semantic variant filtering.
- **[mixes_manager.py](mixes_manager.py)**: Mix management module combining multiple saved collections and suggesting stylistically similar artists via `agy`.
- **[shell.nix](shell.nix)**: The Nix shell configuration pinning Python and its dependencies (`spotipy` and `python-dotenv`).
- **[requirements.txt](requirements.txt)**: Python package dependencies (for non-Nix users).
- **[states/](states/)**: Dedicated folder tracking the sorted track states mapped to their Spotify playlist IDs.
- **[collections/](collections/)**: Folder storing per-collection artist configs, rules, and sync state files.
- **[mixes/](mixes/)**: Folder storing combined mix configs and sync state files.
- **[playlist_tracks.json](playlist_tracks.json)**: Cache containing details of the last fetched playlist (excluded from version control).

---

## Setup Instructions

### 1. Create a Spotify Developer App
1. Go to the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) and log in.
2. Click **Create App** and fill in the details.
3. **Critical**: Set **Redirect URI** to `http://localhost:8888/callback`.
4. Go to **Settings** and retrieve your **Client ID** and **Client Secret**.

### 2. Configure Environment Variables
Copy `.env.template` to `.env` and fill in your developer credentials:
```bash
cp .env.template .env
```

### 3. Enter Environment
Choose one of the two options depending on your setup:

- **Option A: NixOS (`nix-shell`)** — *Recommended*
  ```bash
  nix-shell
  ```
- **Option B: Traditional Python Virtual Environment**
  ```bash
  python3 -m venv .venv
  source .venv/bin/activate
  pip install -r requirements.txt
  ```

---

## Usage Guide

The script can be run in two modes: **Interactive Menu** (recommended for general use) or **Direct Command Line**.

---

### Mode A: Interactive Menu (Recommended)

Simply run the script without any playlist arguments to bring up the interactive console:
```bash
python spotify_sorter.py
```
This displays a menu allowing you to:
1. **Manage / Re-sort** previously-sorted playlists: Choose between **Incremental sync** or **Complete re-sort**.
2. **Load from cache** (using details from the last fetched playlist).
3. **Sort a new playlist** by inputting a Spotify URL, URI, or ID.

---

### Mode B: Direct Command Line

If you prefer bypass-menu automation or want to pass specific flags:

#### Step 1: Capture & Cache Playlist Details
Fetches all track data and saves a local cache:
```bash
python spotify_sorter.py https://open.spotify.com/playlist/YOUR_PLAYLIST_ID_HERE
```
*Note: On your first run, your browser will open to ask you to authorize your app.*

#### Step 2: Sort the Tracks
Run the script in sorting mode. You can specify custom sorting instructions or let the AI automatically decide:
```bash
# Let AI automatically decide the categories
python spotify_sorter.py --sort

# Or specify custom sorting instructions
python spotify_sorter.py --query "group by decade"
```
The script will display a preview of the proposed sub-playlists. Type `y` when prompted to create them as **private playlists** on your Spotify account.

#### Step 3: Run Incremental Syncs
If you add or delete tracks in your source playlist over time, re-run with the playlist URL or use the interactive menu. The script compares the updated source tracks against your saved state files under `states/` and will guide you through:
1. **Cleanups**: Removing any tracks on Spotify that were deleted from the source playlist.
2. **Incremental Sorting**: Sending *only* the new tracks to `agy` along with a list of your existing categories to place them.
3. **Sync Reconciliation**: Prompting you to revert or accept changes if the sorted playlists on Spotify were edited manually.

#### Step 4: Completely Re-sort a Playlist
To purge existing sub-playlists from Spotify and re-sort all tracks from scratch:
```bash
python spotify_sorter.py https://open.spotify.com/playlist/YOUR_PLAYLIST_ID_HERE --resort
```
This will:
1. Re-scan the source playlist for all current tracks.
2. Query AI for a fresh sorting breakdown with updated names, descriptions, and song assignments.
3. Display the proposed sub-playlists and prompt for confirmation.
4. Create the new sub-playlists on Spotify, then delete the previously created sub-playlists and update your local state.

---

## Collections (Artist Discographies & Media Soundtracks)

Create and sync chronological playlists for either **artist/sub-artist discographies** (e.g., LE SSERAFIM + HUH YUNJIN + KIM CHAEWON) or **media/film/TV soundtracks** (e.g., Arcane Season 1 & 2):
```bash
# Open the interactive collections menu
python spotify_sorter.py --collection

# Create a new collection interactively
python spotify_sorter.py --collection-new

# Sync a saved collection by slug (add --dry-run to preview without modifying Spotify)
python spotify_sorter.py --collection le-sserafim --dry-run

# Manually exclude tracks from a saved collection or restore previously ignored tracks
python spotify_sorter.py --collection-exclude le-sserafim
```

Collections use a two-stage original-release filter:
1. **Base-Title Clustering**: Groups tracks by normalized base title (stripping trailing parentheses, brackets, and dash suffixes) and keeps the earliest, cleanest release (so an earlier single wins over a later album re-release, remix, or alternate-language version).
2. **Semantic AI Review (`agy`)**: Reviews newly discovered candidates to catch remaining non-original variants (such as translated titles with different base words or standalone commentary tracks).

During preview, you can accept all additions (`y`), reject specific tracks into a persistent `ignored_track_ids` list (`r`), or cancel (`n`).

---

## Mixes (Combined Collections)

Combine multiple saved collections (e.g., `jn` + `sh`) into one Spotify playlist with `interleaved`, `chronological`, or `grouped` ordering, and discover stylistically similar artists via `agy`:
```bash
# Open the interactive mixes menu
python spotify_sorter.py --mix

# Create a new mix interactively
python spotify_sorter.py --mix-new

# Sync a saved mix by slug (add --dry-run to preview)
python spotify_sorter.py --mix indie-dream --dry-run

# Suggest similar artists for an existing mix
python spotify_sorter.py --mix-suggest indie-dream
```

---

## Running Tests

Run the unit test suite inside the Nix shell (or activated virtual environment):
```bash
nix-shell --run "python -m unittest discover -v"
```
