import json
import os
import re
import subprocess
from datetime import datetime
from spotipy.exceptions import SpotifyException

COLLECTIONS_DIR = "collections"
ALBUM_CACHE_FILE = "album_cache.json"

DEFAULT_AI_INSTRUCTIONS = (
    "Keep only original song releases. Exclude remixes, sped-up or slowed edits, "
    "instrumentals, live recordings, karaoke/commentary tracks, and alternate-language "
    "re-recordings (such as English, Japanese, or Korean versions) of songs that already exist."
)

DEFAULT_MEDIA_SCORE_AI_INSTRUCTIONS = (
    "Keep original soundtrack and orchestral/instrumental score tracks. "
    "Exclude remixes, sped-up or slowed edits, commentary tracks, and duplicate re-recordings "
    "of tracks that already exist."
)

# Regex patterns to strip trailing variant annotations for base-title clustering
_TRAILING_PARENS_RE = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]\s*$")
_TRAILING_DASH_RE = re.compile(r"\s+-\s+.+$")
_NON_WORD_RE = re.compile(r"[^\w\s]", flags=re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")


def slugify_name(name):
    """Converts a collection name into a clean lowercase filesystem slug."""
    slug = name.strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    slug = slug.strip("-")
    return slug or "collection"


def extract_artist_id(artist_input):
    """Extracts a Spotify artist ID from a URL, URI, or raw ID string."""
    val = artist_input.strip()
    if "spotify.com/artist/" in val:
        parts = val.split("artist/")
        if len(parts) > 1:
            return parts[1].split("?")[0].split("/")[0]
    elif val.startswith("spotify:artist:"):
        return val.split("spotify:artist:")[1].strip()
    return val


def extract_album_id(album_input):
    """Extracts a Spotify album ID from a URL, URI, or raw ID string."""
    val = album_input.strip()
    if "spotify.com/album/" in val:
        parts = val.split("album/")
        if len(parts) > 1:
            return parts[1].split("?")[0].split("/")[0]
    elif val.startswith("spotify:album:"):
        return val.split("spotify:album:")[1].strip()
    return val


def parse_release_date(date_str):
    """Parses Spotify release_date (YYYY, YYYY-MM, or YYYY-MM-DD) into a sortable tuple."""
    if not date_str:
        return (9999, 12, 31)
    parts = str(date_str).strip().split("-")
    try:
        year = int(parts[0])
        if len(parts) == 1:
            return (year, 12, 31)
        month = int(parts[1])
        day = int(parts[2]) if len(parts) > 2 else 28
        return (year, month, day)
    except (ValueError, IndexError):
        return (9999, 12, 31)


def extract_base_title(title):
    """Strips trailing parenthetical, bracket, and dash annotations to compute a base title.

    Returns (normalized_base_title, has_variant_suffix).
    """
    if not title:
        return ("", False)

    working = title.strip()
    has_suffix = False

    # Strip trailing (...), [...], and " - ..." iteratively
    while True:
        prev = working
        if _TRAILING_PARENS_RE.search(working):
            candidate = _TRAILING_PARENS_RE.sub("", working).strip()
            if candidate:
                working = candidate
                has_suffix = True
        if _TRAILING_DASH_RE.search(working):
            candidate = _TRAILING_DASH_RE.sub("", working).strip()
            if candidate:
                working = candidate
                has_suffix = True
        if working == prev:
            break

    normalized = _NON_WORD_RE.sub(" ", working.lower())
    normalized = _WHITESPACE_RE.sub(" ", normalized).strip()
    return (normalized, has_suffix)


def load_collection(slug):
    """Loads a collection config JSON file by slug if it exists."""
    if not slug:
        return None
    filepath = os.path.join(COLLECTIONS_DIR, f"{slug}.json")
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: Failed to load collection '{slug}': {e}")
    return None


def save_collection(config):
    """Saves a collection config JSON file to COLLECTIONS_DIR and returns its path."""
    slug = config.get("slug") or slugify_name(config.get("name", "collection"))
    config["slug"] = slug
    os.makedirs(COLLECTIONS_DIR, exist_ok=True)
    filepath = os.path.join(COLLECTIONS_DIR, f"{slug}.json")
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    print(f"Saved collection config to: {filepath}")
    return filepath


def list_collections():
    """Returns a sorted list of all saved collection configs."""
    if not os.path.exists(COLLECTIONS_DIR):
        return []
    collections = []
    for filename in os.listdir(COLLECTIONS_DIR):
        if filename.endswith(".json"):
            filepath = os.path.join(COLLECTIONS_DIR, filename)
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if "slug" not in data:
                        data["slug"] = filename[:-5]
                    collections.append(data)
            except Exception:
                pass
    collections.sort(key=lambda c: c.get("name", c.get("slug", "")).lower())
    return collections


def fetch_artist_info(sp, artist_id):
    """Fetches basic artist metadata (id, name) from Spotify."""
    artist = sp._get(f"artists/{artist_id}")
    return {"id": artist["id"], "name": artist.get("name", "").strip()}


def search_artists(sp, query, limit=5):
    """Searches Spotify for artists matching a query string."""
    res = sp._get("search", q=query, type="artist", limit=limit)
    items = res.get("artists", {}).get("items", [])
    return [
        {
            "id": a["id"],
            "name": a.get("name", "").strip(),
            "url": a.get("external_urls", {}).get("spotify", f"https://open.spotify.com/artist/{a['id']}"),
        }
        for a in items
    ]


def suggest_associated_artists(artist_name):
    """Uses Antigravity CLI (agy) to suggest soloists, sub-units, or member artist names."""
    prompt = (
        f"List any soloists, group members with solo Spotify artist profiles, or official sub-units "
        f"directly associated with the music artist/group '{artist_name}'.\n"
        f"If '{artist_name}' is a solo artist with no sub-units or member projects, return an empty list.\n"
        f"Return ONLY raw JSON (no markdown backticks, no explanations) matching this exact format:\n"
        f"{{\"artists\": [\"Artist Name 1\", \"Artist Name 2\"]}}\n"
    )
    print(f"  Checking for associated sub-artists/soloists for '{artist_name}' (via agy, ~10-15s)...")
    try:
        result = subprocess.run(
            ["agy", "--effort", "low", "--disable-slash-commands", "-p", prompt],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=45,
            check=True,
        )
        raw = result.stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        return []

    first_brace = raw.find("{")
    last_brace = raw.rfind("}")
    if first_brace == -1 or last_brace == -1:
        return []

    try:
        data = json.loads(raw[first_brace : last_brace + 1])
    except json.JSONDecodeError:
        return []

    names = data.get("artists", [])
    return [str(n).strip() for n in names if isinstance(n, str) and n.strip()]


def fetch_artist_albums(sp, artist_id, include_groups=None):
    """Fetches all albums/singles for an artist with pagination."""
    if include_groups is None:
        include_groups = ["album", "single"]
    groups_str = ",".join(include_groups)

    albums = []
    seen_ids = set()
    # Spotify enforces a maximum limit of 10 on artists/{id}/albums
    results = sp._get(
        f"artists/{artist_id}/albums",
        include_groups=groups_str,
        limit=10,
    )

    while results:
        for item in results.get("items", []):
            aid = item.get("id")
            if not aid or aid in seen_ids:
                continue
            seen_ids.add(aid)
            albums.append({
                "id": aid,
                "name": item.get("name", ""),
                "album_type": item.get("album_type", ""),
                "album_group": item.get("album_group", ""),
                "release_date": item.get("release_date", ""),
                "release_date_precision": item.get("release_date_precision", ""),
                "total_tracks": item.get("total_tracks", 0),
            })
        if results.get("next"):
            results = sp.next(results)
        else:
            results = None

    return albums


def load_album_cache():
    """Loads locally cached immutable album tracklists from ALBUM_CACHE_FILE."""
    if os.path.exists(ALBUM_CACHE_FILE):
        try:
            with open(ALBUM_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception as e:
            print(f"Warning: Failed to read album cache '{ALBUM_CACHE_FILE}': {e}")
    return {}


def save_album_cache(cache):
    """Persists album tracklist cache to ALBUM_CACHE_FILE."""
    try:
        with open(ALBUM_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"Warning: Failed to save album cache '{ALBUM_CACHE_FILE}': {e}")


def fetch_album_tracks(sp, album, album_cache=None):
    """Fetches all tracks for an album (using local cache when available) and attaches release metadata."""
    album_id = album["id"]
    if album_cache is not None and album_id in album_cache:
        return album_cache[album_id]

    tracks = []
    results = sp._get(f"albums/{album_id}/tracks", limit=50)

    while results:
        for item in results.get("items", []):
            if not item or item.get("is_local") or not item.get("id"):
                continue
            artists = [a["name"].strip() for a in item.get("artists", []) if a.get("name")]
            artist_ids = [a["id"] for a in item.get("artists", []) if a.get("id")]
            tracks.append({
                "id": item["id"],
                "name": item.get("name", ""),
                "artists": artists,
                "artist_ids": artist_ids,
                "uri": item.get("uri") or f"spotify:track:{item['id']}",
                "disc_number": item.get("disc_number", 1),
                "track_number": item.get("track_number", 0),
                "duration_ms": item.get("duration_ms", 0),
                "album_id": album_id,
                "album_name": album.get("name", ""),
                "album_type": album.get("album_type", ""),
                "release_date": album.get("release_date", ""),
            })
        if results.get("next"):
            results = sp.next(results)
        else:
            results = None

    if album_cache is not None:
        album_cache[album_id] = tracks
    return tracks


def fetch_album_info(sp, album_id):
    """Fetches basic album metadata from Spotify."""
    alb = sp._get(f"albums/{album_id}")
    return {
        "id": alb["id"],
        "name": alb.get("name", ""),
        "release_date": alb.get("release_date", ""),
        "album_type": alb.get("album_type", "album"),
        "total_tracks": alb.get("total_tracks", 0),
        "artists": [a["name"] for a in alb.get("artists", [])],
        "url": alb.get("external_urls", {}).get("spotify", f"https://open.spotify.com/album/{alb['id']}"),
    }


def search_albums(sp, query, limit=8):
    """Searches Spotify for albums matching a query string."""
    res = sp._get("search", q=query, type="album", limit=limit)
    items = res.get("albums", {}).get("items", [])
    return [
        {
            "id": a["id"],
            "name": a.get("name", ""),
            "release_date": a.get("release_date", ""),
            "album_type": a.get("album_type", "album"),
            "total_tracks": a.get("total_tracks", 0),
            "artists": [ar["name"] for ar in a.get("artists", [])],
            "url": a.get("external_urls", {}).get("spotify", f"https://open.spotify.com/album/{a['id']}"),
        }
        for a in items
    ]


def suggest_media_soundtracks(media_query):
    """Uses Antigravity CLI (agy) to suggest official vocal soundtrack album titles for a media franchise."""
    prompt = (
        f"List the official vocal soundtrack album titles on Spotify for the film, TV show, anime, or game '{media_query}' "
        f"(across all released seasons, parts, or sequels).\n"
        f"Prefer vocal soundtracks / original soundtracks over purely orchestral score albums unless the franchise is score-only.\n"
        f"Return ONLY raw JSON (no markdown backticks, no explanations) matching this exact format:\n"
        f"{{\"albums\": [\"Official Soundtrack Title 1\", \"Official Soundtrack Title 2\"]}}\n"
    )
    print(f"  Checking for official soundtrack albums for '{media_query}' (via agy, ~10-15s)...", flush=True)
    try:
        result = subprocess.run(
            ["agy", "--effort", "low", "--disable-slash-commands", "-p", prompt],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=45,
            check=True,
        )
        raw = result.stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        return []

    first_brace = raw.find("{")
    last_brace = raw.rfind("}")
    if first_brace == -1 or last_brace == -1:
        return []

    try:
        data = json.loads(raw[first_brace : last_brace + 1])
    except json.JSONDecodeError:
        return []

    names = data.get("albums", [])
    return [str(n).strip() for n in names if isinstance(n, str) and n.strip()]


def discover_media_albums(sp, media_query, existing_album_ids=None, ignored_album_ids=None, use_ai=True):
    """Discovers candidate soundtrack albums for a media franchise via Spotify search and optional agy suggestions."""
    skip_ids = set(existing_album_ids or []) | set(ignored_album_ids or [])
    candidates_by_id = {}

    queries = [f"{media_query} soundtrack", media_query]
    if use_ai:
        suggested = suggest_media_soundtracks(media_query)
        queries = suggested + queries

    for q in queries:
        try:
            hits = search_albums(sp, q, limit=5)
            for alb in hits:
                aid = alb["id"]
                if aid not in skip_ids and aid not in candidates_by_id:
                    candidates_by_id[aid] = alb
        except Exception:
            pass

    candidates = list(candidates_by_id.values())
    candidates.sort(key=lambda a: (parse_release_date(a.get("release_date", "")), a.get("name", "").lower()))
    return candidates


def fetch_media_collection_tracks(sp, albums, ignored_album_ids=None):
    """Fetches all tracks across approved soundtrack albums without seed-artist filtering."""
    ignored_albums = set(ignored_album_ids or [])
    active_albums = [a for a in albums if a.get("id") and a["id"] not in ignored_albums]
    sorted_albums = sorted(
        active_albums,
        key=lambda a: (parse_release_date(a.get("release_date", "")), a.get("name", "").lower()),
    )

    album_cache = load_album_cache()
    cache_dirty = False
    all_tracks = []
    seen_track_ids = set()
    total_releases = len(sorted_albums)
    width = len(str(total_releases)) if total_releases > 0 else 1
    print(f"Scanning tracks across {total_releases} soundtrack album(s)...", flush=True)

    try:
        for idx, alb in enumerate(sorted_albums, 1):
            was_cached = alb["id"] in album_cache
            album_tracks = fetch_album_tracks(sp, alb, album_cache=album_cache)
            if not was_cached:
                cache_dirty = True
            added_count = 0
            for t in album_tracks:
                if t["id"] not in seen_track_ids:
                    seen_track_ids.add(t["id"])
                    all_tracks.append(t)
                    added_count += 1
            rdate = alb.get("release_date") or "unknown"
            atype = alb.get("album_type") or "album"
            cache_tag = " [cached]" if was_cached else ""
            print(
                f"  [{idx:>{width}}/{total_releases}] {rdate:<10} | {alb.get('name', '')} ({atype}){cache_tag} "
                f"-> +{added_count} track(s) (total: {len(all_tracks)})",
                flush=True,
            )
    finally:
        if cache_dirty:
            save_album_cache(album_cache)

    print(
        f"Finished scanning {total_releases} soundtrack album(s): collected {len(all_tracks)} unique track(s).",
        flush=True,
    )
    return all_tracks


def fetch_collection_discography(
    sp,
    artists,
    include_groups=None,
    ignored_album_ids=None,
    skip_appears_on_compilations=True,
):
    """Fetches full discography tracks across all configured artists and sub-artists."""
    ignored_albums = set(ignored_album_ids or [])
    seed_artist_ids = {a["id"] for a in artists if a.get("id")}

    albums_by_id = {}
    skipped_compilations = 0
    for artist in artists:
        aid = artist.get("id")
        if not aid:
            continue
        artist_name = artist.get("name", aid)
        print(f"Fetching releases for '{artist_name}'...", flush=True)
        artist_albums = fetch_artist_albums(sp, aid, include_groups=include_groups)
        print(f"  Found {len(artist_albums)} release(s) for '{artist_name}'.", flush=True)
        for alb in artist_albums:
            if (
                skip_appears_on_compilations
                and alb.get("album_group") == "appears_on"
                and alb.get("album_type") == "compilation"
            ):
                skipped_compilations += 1
                continue
            if alb["id"] not in ignored_albums and alb["id"] not in albums_by_id:
                albums_by_id[alb["id"]] = alb

    if skipped_compilations:
        print(
            f"Skipped {skipped_compilations} third-party 'appears_on' compilation album(s) to save API quota.",
            flush=True,
        )

    sorted_albums = sorted(
        albums_by_id.values(),
        key=lambda a: (parse_release_date(a.get("release_date", "")), a.get("name", "").lower()),
    )

    album_cache = load_album_cache()
    cache_dirty = False
    all_tracks = []
    seen_track_ids = set()
    total_releases = len(sorted_albums)
    width = len(str(total_releases)) if total_releases > 0 else 1
    print(f"Scanning tracks across {total_releases} unique release(s)...", flush=True)

    try:
        for idx, alb in enumerate(sorted_albums, 1):
            was_cached = alb["id"] in album_cache
            album_tracks = fetch_album_tracks(sp, alb, album_cache=album_cache)
            if not was_cached:
                cache_dirty = True
            added_count = 0
            for t in album_tracks:
                # When appears_on is enabled, ensure at least one seed artist is credited on the track
                if seed_artist_ids and not (set(t.get("artist_ids", [])) & seed_artist_ids):
                    continue
                if t["id"] not in seen_track_ids:
                    seen_track_ids.add(t["id"])
                    all_tracks.append(t)
                    added_count += 1
            rdate = alb.get("release_date") or "unknown"
            atype = alb.get("album_type") or "release"
            cache_tag = " [cached]" if was_cached else ""
            print(
                f"  [{idx:>{width}}/{total_releases}] {rdate:<10} | {alb.get('name', '')} ({atype}){cache_tag} "
                f"-> +{added_count} credited track(s) (total: {len(all_tracks)})",
                flush=True,
            )
    finally:
        if cache_dirty:
            save_album_cache(album_cache)

    print(
        f"Finished scanning {total_releases} release(s): collected {len(all_tracks)} unique credited track(s).",
        flush=True,
    )
    return all_tracks


def cluster_and_dedupe_tracks(tracks, pinned_track_ids=None, ignored_track_ids=None):
    """Stage 1: Groups tracks by base title and keeps the earliest, cleanest release.

    Returns (selected_tracks_chronological, skipped_variants).
    """
    pinned = set(pinned_track_ids or [])
    ignored = set(ignored_track_ids or [])

    clusters = {}
    skipped_variants = []

    for track in tracks:
        tid = track.get("id")
        if not tid:
            continue
        if tid in ignored and tid not in pinned:
            skipped_variants.append({
                "track": track,
                "reason": "ignored_track_id",
            })
            continue

        base_title, has_suffix = extract_base_title(track.get("name", ""))
        key = base_title or tid
        clusters.setdefault(key, []).append((track, has_suffix))

    selected = []
    selected_ids = set()

    for base_key, items in clusters.items():
        # Sort by earliest release date, prefer unsuffixed original title, then disc/track order
        items.sort(
            key=lambda pair: (
                parse_release_date(pair[0].get("release_date", "")),
                1 if pair[1] else 0,
                pair[0].get("disc_number", 1),
                pair[0].get("track_number", 0),
                pair[0].get("album_id", ""),
            )
        )

        winner_track, _ = items[0]
        selected.append(winner_track)
        selected_ids.add(winner_track["id"])

        for track, _ in items[1:]:
            if track["id"] in pinned and track["id"] not in selected_ids:
                selected.append(track)
                selected_ids.add(track["id"])
            else:
                skipped_variants.append({
                    "track": track,
                    "reason": f"variant_of:{winner_track['name']}",
                })

    # Final chronological ordering
    selected.sort(
        key=lambda t: (
            parse_release_date(t.get("release_date", "")),
            t.get("disc_number", 1),
            t.get("track_number", 0),
            t.get("name", "").lower(),
        )
    )

    return selected, skipped_variants


def query_ai_for_variant_filter(candidate_tracks, existing_tracks=None, ai_instructions=None):
    """Stage 2: Uses Antigravity CLI (agy) to semantically filter remaining non-original variants.

    Returns (kept_tracks, excluded_entries). Falls back to keeping all candidates on error.
    """
    if not candidate_tracks:
        return [], []

    instructions = ai_instructions or DEFAULT_AI_INSTRUCTIONS

    existing_str = ""
    if existing_tracks:
        lines = [
            f"- {t['name']} ({t.get('release_date', 'unknown')})"
            for t in existing_tracks
        ]
        existing_str = "Already Included Original Tracks:\n" + "\n".join(lines) + "\n\n"

    candidates_lines = []
    for t in candidate_tracks:
        artists = ", ".join(t.get("artists", []))
        candidates_lines.append(
            f"- ID: {t['id']} | Title: {t['name']} | Artists: {artists} | "
            f"Album: {t.get('album_name', '')} | Release Date: {t.get('release_date', '')}"
        )
    candidates_str = "\n".join(candidates_lines)

    prompt = (
        f"You are filtering candidate Spotify tracks for a discography collection playlist.\n\n"
        f"Rules:\n{instructions}\n\n"
        f"{existing_str}"
        f"Candidate Tracks to Review:\n{candidates_str}\n\n"
        f"Return ONLY raw JSON (no markdown backticks, no explanations) matching this exact format:\n"
        f"{{\n"
        f"  \"keep_ids\": [\"track_id_1\"],\n"
        f"  \"exclude\": [\n"
        f"    {{\"id\": \"track_id_2\", \"reason\": \"short reason\"}}\n"
        f"  ]\n"
        f"}}\n"
    )

    print(f"\nQuerying Antigravity CLI (agy) to review {len(candidate_tracks)} candidate track(s)...")
    try:
        result = subprocess.run(
            ["agy", "--effort", "low", "--disable-slash-commands", "-p", prompt],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=90,
            check=True,
        )
        raw_output = result.stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as e:
        print(f"Warning: agy review unavailable ({e}). Keeping all candidates for manual review.")
        return candidate_tracks, []

    # Extract outermost JSON block
    first_brace = raw_output.find("{")
    last_brace = raw_output.rfind("}")
    if first_brace == -1 or last_brace == -1:
        print("Warning: Could not parse JSON from agy response. Keeping all candidates for manual review.")
        return candidate_tracks, []

    try:
        data = json.loads(raw_output[first_brace : last_brace + 1])
    except json.JSONDecodeError as e:
        print(f"Warning: Invalid JSON from agy ({e}). Keeping all candidates for manual review.")
        return candidate_tracks, []

    exclude_map = {}
    for entry in data.get("exclude", []):
        if isinstance(entry, dict) and entry.get("id"):
            exclude_map[str(entry["id"]).strip()] = entry.get("reason", "excluded by ai")

    keep_ids = {str(x).strip() for x in data.get("keep_ids", [])}

    kept = []
    excluded = []
    for t in candidate_tracks:
        tid = t["id"]
        if tid in exclude_map and tid not in keep_ids:
            excluded.append({"track": t, "reason": exclude_map[tid]})
        else:
            kept.append(t)

    return kept, excluded


def serialize_track_summary(track):
    """Returns a compact, human-readable track summary for git-tracked collection state."""
    return {
        "id": track.get("id"),
        "name": track.get("name", ""),
        "artists": track.get("artists", []),
        "release_date": track.get("release_date", ""),
        "album_name": track.get("album_name", track.get("album", "")),
    }


def build_collection_description(config):
    """Builds a lowercase Spotify playlist description with a timestamp."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    if config.get("collection_type") == "media":
        media_label = config.get("media_query") or config.get("name", "")
        return f"[ai collection] media soundtrack: {media_label} (last synced: {now_str})".lower()
    artist_names = ", ".join(a.get("name", "") for a in config.get("artists", []) if a.get("name"))
    return f"[ai collection] complete discography: {artist_names} (last synced: {now_str})".lower()


def display_sync_preview(config, new_tracks, stage1_skipped, ai_excluded, total_final_count):
    """Displays a readable preview of proposed collection changes."""
    print("\n" + "=" * 60)
    print(f"  COLLECTION SYNC PREVIEW: {config['name']}")
    print("=" * 60)
    print(f"  Total tracks after sync:       {total_final_count}")
    print(f"  New tracks to add:             {len(new_tracks)}")
    print(f"  Skipped (Stage 1 clustering):  {len(stage1_skipped)}")
    print(f"  Skipped (Stage 2 AI review):   {len(ai_excluded)}")

    if new_tracks:
        print("\nNew Tracks to Add:")
        for idx, t in enumerate(new_tracks, 1):
            artists = ", ".join(t.get("artists", []))
            rdate = t.get("release_date", "unknown")
            print(f"  [{idx}] {rdate} | {t['name']} - {artists} ({t.get('album_name', '')})")

    if ai_excluded:
        print("\nExcluded by AI Review:")
        for item in ai_excluded:
            t = item["track"]
            print(f"  - {t.get('release_date', '')} | {t['name']} ({item.get('reason', '')})")

    print("=" * 60)


def _format_rate_limit_message(exc):
    """Formats a human-readable Spotify HTTP 429 rate-limit message."""
    headers = getattr(exc, "headers", None) or {}
    retry_after = headers.get("Retry-After") or headers.get("retry-after")
    if retry_after and str(retry_after).isdigit():
        secs = int(retry_after)
        hours, rem = divmod(secs, 3600)
        mins = rem // 60
        return f"Spotify API rate limit reached (HTTP 429). Retry after {secs}s (~{hours}h {mins}m)."
    return f"Spotify API rate limit reached (HTTP 429): {exc}"


def sync_collection(
    sp,
    config,
    replace_playlist_tracks_fn,
    add_playlist_items_fn,
    git_prompt_fn=None,
    dry_run=False,
):
    """Runs the full two-stage sync for an artist or media collection."""
    rules = config.get("rules", {})
    col_type = config.get("collection_type", "artist")

    try:
        if col_type == "media":
            albums = list(config.get("albums", []))
            media_query = config.get("media_query")
            if media_query and not dry_run and config.get("target_playlist_id"):
                check_new = input(f"Check Spotify for newly released '{media_query}' soundtrack albums? (y/n) [n]: ").strip().lower()
                if check_new == "y":
                    existing_ids = {a["id"] for a in albums if a.get("id")}
                    found = discover_media_albums(
                        sp,
                        media_query,
                        existing_album_ids=existing_ids,
                        ignored_album_ids=config.get("ignored_album_ids", []),
                        use_ai=rules.get("use_ai_variant_filter", True),
                    )
                    if found:
                        print(f"\nFound {len(found)} additional album(s):")
                        for idx, alb in enumerate(found, 1):
                            rdate = alb.get("release_date") or "unknown"
                            artists_str = ", ".join(alb.get("artists", [])) or "Unknown"
                            print(f"  [{idx}] {rdate} | {alb['name']} — {artists_str} ({alb.get('total_tracks', 0)} tracks) - {alb.get('url', '')}")
                        sel = input("Add albums? ('all', comma-separated numbers, or Enter to skip): ").strip().lower()
                        if sel:
                            chosen = list(range(len(found))) if sel == "all" else [
                                int(p.strip()) - 1
                                for p in sel.split(",")
                                if p.strip().isdigit() and 0 <= int(p.strip()) - 1 < len(found)
                            ]
                            for idx in chosen:
                                alb = found[idx]
                                albums.append({
                                    "id": alb["id"],
                                    "name": alb["name"],
                                    "release_date": alb.get("release_date", ""),
                                    "album_type": alb.get("album_type", "album"),
                                })
                                print(f"  Added album: {alb['name']}")
                            config["albums"] = albums

            raw_tracks = fetch_media_collection_tracks(
                sp,
                albums,
                ignored_album_ids=config.get("ignored_album_ids", []),
            )
        else:
            include_groups = list(rules.get("include_groups", ["album", "single"]))
            if rules.get("include_appears_on") and "appears_on" not in include_groups:
                include_groups.append("appears_on")

            raw_tracks = fetch_collection_discography(
                sp,
                config.get("artists", []),
                include_groups=include_groups,
                ignored_album_ids=config.get("ignored_album_ids", []),
                skip_appears_on_compilations=rules.get("skip_appears_on_compilations", True),
            )
    except SpotifyException as e:
        if getattr(e, "http_status", None) == 429:
            print(f"\n{_format_rate_limit_message(e)}")
            print("Progress cached in album_cache.json; re-run this sync once the rate limit clears.")
            return False
        raise

    if not raw_tracks:
        print("No tracks found for the configured collection sources.")
        return False

    selected_tracks, stage1_skipped = cluster_and_dedupe_tracks(
        raw_tracks,
        pinned_track_ids=config.get("pinned_track_ids", []),
        ignored_track_ids=config.get("ignored_track_ids", []),
    )
    print(
        f"Stage 1 clustering complete: kept {len(selected_tracks)} original candidate(s), "
        f"skipped {len(stage1_skipped)} variant(s)/duplicate(s).",
        flush=True,
    )

    known_ids = set(config.get("track_ids", []))
    existing_tracks = [t for t in selected_tracks if t["id"] in known_ids]
    new_candidates = [t for t in selected_tracks if t["id"] not in known_ids]

    ai_excluded = []
    if new_candidates and rules.get("use_ai_variant_filter", True):
        new_candidates, ai_excluded = query_ai_for_variant_filter(
            new_candidates,
            existing_tracks=existing_tracks,
            ai_instructions=rules.get("ai_instructions"),
        )

    final_tracks = existing_tracks + new_candidates
    order_mode = rules.get("order_mode", "chronological")
    if order_mode == "chronological":
        final_tracks.sort(
            key=lambda t: (
                parse_release_date(t.get("release_date", "")),
                t.get("disc_number", 1),
                t.get("track_number", 0),
                t.get("name", "").lower(),
            )
        )

    display_sync_preview(config, new_candidates, stage1_skipped, ai_excluded, len(final_tracks))

    if not new_candidates and config.get("target_playlist_id"):
        print("\nCollection is already up to date.")
        return True

    if dry_run:
        print("\nDry run complete. No changes were made to Spotify or local state.")
        return True

    while True:
        choice = input(
            "\nApply changes? [y] Accept all, [r] Reject specific tracks, [n] Cancel: "
        ).strip().lower()

        if choice == "r":
            if not new_candidates:
                print("No new tracks to reject.")
                continue
            raw_nums = input("Enter track numbers to reject (comma-separated, e.g. 2,5): ").strip()
            rejected_indices = set()
            for part in raw_nums.split(","):
                part = part.strip()
                if part.isdigit():
                    idx = int(part) - 1
                    if 0 <= idx < len(new_candidates):
                        rejected_indices.add(idx)

            if not rejected_indices:
                print("No valid track numbers entered.")
                continue

            ignored_ids = list(config.get("ignored_track_ids", []))
            ignored_tracks = list(config.get("ignored_tracks", []))
            remaining_new = []
            for idx, track in enumerate(new_candidates):
                if idx in rejected_indices:
                    if track["id"] not in ignored_ids:
                        ignored_ids.append(track["id"])
                        ignored_tracks.append(serialize_track_summary(track))
                    print(f"  Rejected and ignored: {track['name']}")
                else:
                    remaining_new.append(track)

            config["ignored_track_ids"] = ignored_ids
            config["ignored_tracks"] = ignored_tracks
            new_candidates = remaining_new
            final_tracks = existing_tracks + new_candidates
            if order_mode == "chronological":
                final_tracks.sort(
                    key=lambda t: (
                        parse_release_date(t.get("release_date", "")),
                        t.get("disc_number", 1),
                        t.get("track_number", 0),
                        t.get("name", "").lower(),
                    )
                )
            display_sync_preview(config, new_candidates, stage1_skipped, ai_excluded, len(final_tracks))
            continue

        if choice != "y":
            print("\nCollection sync cancelled. Spotify was not modified.")
            return False
        break

    # Apply to Spotify
    description = build_collection_description(config)
    target_pl_id = config.get("target_playlist_id")
    final_track_ids = [t["id"] for t in final_tracks]

    if not target_pl_id:
        playlist_name = config["name"].strip().lower()
        print(f"\nCreating new private Spotify playlist '{playlist_name}'...")
        new_pl = sp._post(
            "me/playlists",
            payload={
                "name": playlist_name,
                "public": False,
                "collaborative": False,
                "description": description,
            },
        )
        target_pl_id = new_pl["id"]
        config["target_playlist_id"] = target_pl_id
        print(f"Created playlist: {new_pl['external_urls']['spotify']}")

        uris = [f"spotify:track:{tid}" for tid in final_track_ids]
        for i in range(0, len(uris), 100):
            add_playlist_items_fn(sp, target_pl_id, uris[i : i + 100])
    else:
        if order_mode == "chronological":
            print(f"\nUpdating playlist '{config['name']}' in chronological order ({len(final_track_ids)} tracks)...")
            replace_playlist_tracks_fn(sp, target_pl_id, final_track_ids)
        else:
            new_uris = [f"spotify:track:{t['id']}" for t in new_candidates]
            print(f"\nAppending {len(new_uris)} new track(s) to '{config['name']}'...")
            for i in range(0, len(new_uris), 100):
                add_playlist_items_fn(sp, target_pl_id, new_uris[i : i + 100])

        try:
            sp.playlist_change_details(target_pl_id, description=description)
        except Exception as e:
            print(f"Warning: Could not update playlist description: {e}")

    config["track_ids"] = final_track_ids
    config["tracks"] = [serialize_track_summary(t) for t in final_tracks]
    config.setdefault("ignored_tracks", [])
    config["last_synced"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    filepath = save_collection(config)
    print("\nCollection sync completed successfully!")

    if git_prompt_fn:
        git_prompt_fn(filepath, f"Update collection '{config['name']}'")

    return True


def manage_collection_excludes(
    sp,
    config,
    remove_playlist_items_fn,
    get_playlist_tracks_fn=None,
    git_prompt_fn=None,
):
    """Interactive manager to manually exclude tracks from a collection or restore ignored tracks."""
    tracks = list(config.get("tracks", []))
    target_pl_id = config.get("target_playlist_id")

    # Backfill readable track summaries from Spotify if an older state only stored track_ids
    if not tracks and target_pl_id and get_playlist_tracks_fn:
        print(f"Loading current tracks for '{config['name']}' from Spotify...")
        fetched = get_playlist_tracks_fn(sp, target_pl_id)
        tracks = [serialize_track_summary(t) for t in fetched]
        config["tracks"] = tracks
        config["track_ids"] = [t["id"] for t in tracks if t.get("id")]

    ignored_ids = list(config.get("ignored_track_ids", []))
    ignored_tracks = list(config.get("ignored_tracks", []))
    ignored_by_id = {t["id"]: t for t in ignored_tracks if t.get("id")}
    for tid in ignored_ids:
        if tid not in ignored_by_id:
            entry = {"id": tid, "name": tid, "artists": [], "release_date": "", "album_name": ""}
            ignored_tracks.append(entry)
            ignored_by_id[tid] = entry

    print("\n" + "=" * 60)
    print(f"  MANUAL EXCLUDES: {config['name']}")
    print("=" * 60)
    print(f"  Tracks in collection: {len(tracks)}")
    print(f"  Ignored tracks:       {len(ignored_ids)}")
    print("\nSelect action:")
    print("  [1] Exclude tracks from collection (remove from Spotify + ignore permanently)")
    print("  [2] View / restore ignored tracks")
    print("  [3] Cancel")
    action = input("Select an option (1-3): ").strip()

    if action == "1":
        if not tracks:
            print("No tracks currently saved in this collection. Run a sync first.")
            return False

        filter_text = input("\nOptional search filter (e.g. song/artist name, or Enter to list all): ").strip().lower()
        indexed_matches = []
        for idx, t in enumerate(tracks, 1):
            haystack = f"{t.get('name', '')} {' '.join(t.get('artists', []))} {t.get('album_name', '')}".lower()
            if not filter_text or filter_text in haystack:
                indexed_matches.append((idx, t))

        if not indexed_matches:
            print(f"No tracks matched '{filter_text}'.")
            return False

        print("\nCollection Tracks:")
        for idx, t in indexed_matches:
            artists = ", ".join(t.get("artists", []))
            rdate = t.get("release_date") or "unknown"
            print(f"  [{idx}] {rdate} | {t.get('name', '')} - {artists}")

        raw_nums = input("\nEnter track numbers to exclude (comma-separated, e.g. 3,7,12, or Enter to cancel): ").strip()
        if not raw_nums:
            print("Cancelled.")
            return False

        exclude_indices = set()
        for part in raw_nums.split(","):
            part = part.strip()
            if part.isdigit():
                i = int(part) - 1
                if 0 <= i < len(tracks):
                    exclude_indices.add(i)

        if not exclude_indices:
            print("No valid track numbers selected.")
            return False

        to_exclude = [tracks[i] for i in sorted(exclude_indices)]
        print(f"\nWill exclude {len(to_exclude)} track(s):")
        for t in to_exclude:
            print(f"  - {t.get('name', '')} ({t.get('id')})")

        confirm = input("Confirm excluding these track(s)? (y/n): ").strip().lower()
        if confirm != "y":
            print("Cancelled.")
            return False

        exclude_id_set = {t["id"] for t in to_exclude if t.get("id")}
        if target_pl_id and exclude_id_set:
            uris = [f"spotify:track:{tid}" for tid in exclude_id_set]
            print(f"Removing {len(uris)} track(s) from Spotify playlist...")
            for i in range(0, len(uris), 100):
                remove_playlist_items_fn(sp, target_pl_id, uris[i : i + 100])
            try:
                sp.playlist_change_details(target_pl_id, description=build_collection_description(config))
            except Exception as e:
                print(f"Warning: Could not update playlist description: {e}")

        remaining_tracks = [t for i, t in enumerate(tracks) if i not in exclude_indices]
        for t in to_exclude:
            tid = t.get("id")
            if tid and tid not in ignored_ids:
                ignored_ids.append(tid)
                ignored_tracks.append(serialize_track_summary(t))

        config["tracks"] = remaining_tracks
        config["track_ids"] = [t["id"] for t in remaining_tracks if t.get("id")]
        config["ignored_track_ids"] = ignored_ids
        config["ignored_tracks"] = ignored_tracks
        filepath = save_collection(config)
        print(f"Excluded {len(to_exclude)} track(s) and saved state.")

        if git_prompt_fn:
            git_prompt_fn(filepath, f"Update manual excludes for collection '{config['name']}'")
        return True

    elif action == "2":
        if not ignored_tracks:
            print("No ignored tracks in this collection.")
            return False

        print("\nIgnored Tracks:")
        for idx, t in enumerate(ignored_tracks, 1):
            artists = ", ".join(t.get("artists", []))
            label = f"{t.get('name', t.get('id'))}" + (f" - {artists}" if artists else "")
            print(f"  [{idx}] {label} ({t.get('id')})")

        raw_nums = input("\nEnter track numbers to restore (comma-separated, or Enter to cancel): ").strip()
        if not raw_nums:
            print("Cancelled.")
            return False

        restore_indices = set()
        for part in raw_nums.split(","):
            part = part.strip()
            if part.isdigit():
                i = int(part) - 1
                if 0 <= i < len(ignored_tracks):
                    restore_indices.add(i)

        if not restore_indices:
            print("No valid track numbers selected.")
            return False

        restored_ids = {ignored_tracks[i]["id"] for i in restore_indices if ignored_tracks[i].get("id")}
        config["ignored_tracks"] = [t for i, t in enumerate(ignored_tracks) if i not in restore_indices]
        config["ignored_track_ids"] = [tid for tid in ignored_ids if tid not in restored_ids]
        filepath = save_collection(config)
        print(f"Restored {len(restored_ids)} track(s). Run a sync to add them back to Spotify.")

        if git_prompt_fn:
            git_prompt_fn(filepath, f"Restore ignored tracks for collection '{config['name']}'")
        return True

    else:
        print("Cancelled.")
        return False


def _create_media_collection_interactive(
    sp,
    name,
    slug,
    replace_playlist_tracks_fn,
    add_playlist_items_fn,
    git_prompt_fn=None,
    dry_run=False,
):
    """Interactive flow for creating a media/film/TV soundtrack collection."""
    media_query = input(f"Enter media/show/film title to search [{name}]: ").strip() or name
    ai_discover = input("Use AI (agy) to discover soundtrack album titles across seasons/sequels? (y/n) [y]: ").strip().lower() != "n"

    albums = []
    seen_album_ids = set()

    candidates = discover_media_albums(sp, media_query, use_ai=ai_discover)
    if candidates:
        print(f"\nFound {len(candidates)} candidate album(s) for '{media_query}':")
        for idx, alb in enumerate(candidates, 1):
            rdate = alb.get("release_date") or "unknown"
            artists_str = ", ".join(alb.get("artists", [])) or "Unknown"
            print(f"  [{idx}] {rdate:<10} | {alb['name']} — {artists_str} ({alb.get('total_tracks', 0)} tracks) - {alb.get('url', '')}")
        sel = input("\nSelect albums to include ('all', comma-separated numbers like '1,3', or Enter to skip): ").strip().lower()
        if sel:
            chosen = list(range(len(candidates))) if sel == "all" else [
                int(p.strip()) - 1
                for p in sel.split(",")
                if p.strip().isdigit() and 0 <= int(p.strip()) - 1 < len(candidates)
            ]
            for idx in chosen:
                alb = candidates[idx]
                if alb["id"] not in seen_album_ids:
                    albums.append({
                        "id": alb["id"],
                        "name": alb["name"],
                        "release_date": alb.get("release_date", ""),
                        "album_type": alb.get("album_type", "album"),
                    })
                    seen_album_ids.add(alb["id"])
                    print(f"  Added: {alb['name']}")
    else:
        print(f"No soundtrack albums found automatically for '{media_query}'.")

    print("\nOptionally add more soundtrack albums manually (URL, URI, ID, or search query).")
    while True:
        entry = input("Enter album URL, URI, ID, or search term (or press Enter when done): ").strip()
        if not entry:
            if albums:
                break
            print("Add at least one soundtrack album.")
            continue

        if "spotify.com/album/" in entry or entry.startswith("spotify:album:"):
            aid = extract_album_id(entry)
            try:
                alb = fetch_album_info(sp, aid)
                if alb["id"] not in seen_album_ids:
                    albums.append({
                        "id": alb["id"],
                        "name": alb["name"],
                        "release_date": alb.get("release_date", ""),
                        "album_type": alb.get("album_type", "album"),
                    })
                    seen_album_ids.add(alb["id"])
                    print(f"  Added: {alb['name']} ({alb['id']})")
            except Exception as e:
                print(f"  Could not fetch album '{aid}': {e}")
        else:
            matches = search_albums(sp, entry, limit=5)
            if not matches:
                print(f"  No albums found for '{entry}'.")
                continue
            print("  Matches:")
            for idx, alb in enumerate(matches, 1):
                rdate = alb.get("release_date") or "unknown"
                artists_str = ", ".join(alb.get("artists", [])) or "Unknown"
                print(f"    [{idx}] {rdate:<10} | {alb['name']} — {artists_str} ({alb.get('total_tracks', 0)} tracks) - {alb.get('url', '')}")
            pick = input("  Select number (or Enter to skip): ").strip()
            if pick.isdigit():
                idx = int(pick) - 1
                if 0 <= idx < len(matches):
                    alb = matches[idx]
                    if alb["id"] not in seen_album_ids:
                        albums.append({
                            "id": alb["id"],
                            "name": alb["name"],
                            "release_date": alb.get("release_date", ""),
                            "album_type": alb.get("album_type", "album"),
                        })
                        seen_album_ids.add(alb["id"])
                        print(f"  Added: {alb['name']} ({alb['id']})")

    is_score = input("\nIs this an instrumental/orchestral score collection? (y/n) [n]: ").strip().lower() == "y"
    ai_choice = input("Enable AI (agy) semantic variant filter for edge cases? (y/n) [y]: ").strip().lower()
    use_ai_filter = ai_choice != "n"
    ai_instructions = DEFAULT_MEDIA_SCORE_AI_INSTRUCTIONS if is_score else DEFAULT_AI_INSTRUCTIONS

    config = {
        "slug": slug,
        "name": name.lower(),
        "collection_type": "media",
        "media_query": media_query,
        "target_playlist_id": None,
        "albums": albums,
        "rules": {
            "dedupe_strategy": "first_appearance",
            "order_mode": "chronological",
            "use_ai_variant_filter": use_ai_filter,
            "ai_instructions": ai_instructions,
        },
        "ignored_track_ids": [],
        "ignored_tracks": [],
        "ignored_album_ids": [],
        "pinned_track_ids": [],
        "track_ids": [],
        "tracks": [],
        "last_synced": None,
    }

    save_collection(config)

    run_now = input("\nRun initial sync and preview tracks now? (y/n) [y]: ").strip().lower()
    if run_now != "n":
        sync_collection(
            sp,
            config,
            replace_playlist_tracks_fn=replace_playlist_tracks_fn,
            add_playlist_items_fn=add_playlist_items_fn,
            git_prompt_fn=git_prompt_fn,
            dry_run=dry_run,
        )
    return config


def create_collection_interactive(
    sp,
    replace_playlist_tracks_fn,
    add_playlist_items_fn,
    git_prompt_fn=None,
    dry_run=False,
):
    """Interactive wizard to define a new artist or media/soundtrack collection."""
    print("\n" + "=" * 50)
    print("         CREATE NEW COLLECTION")
    print("=" * 50)
    print("Select collection type:")
    print("  [1] Artist / sub-artist discography (e.g. LE SSERAFIM + HUH YUNJIN)")
    print("  [2] Album series / media / film / TV soundtrack (e.g. Arcane, YOASOBI THE BOOK, Studio Ghibli)")
    type_choice = input("Select an option (1-2) [1]: ").strip() or "1"

    name = input("Enter collection playlist name (e.g. 'le sserafim' or 'arcane'): ").strip()
    if not name:
        print("Error: Collection name cannot be empty.")
        return None
    slug = slugify_name(name)

    if type_choice == "2":
        return _create_media_collection_interactive(
            sp,
            name,
            slug,
            replace_playlist_tracks_fn=replace_playlist_tracks_fn,
            add_playlist_items_fn=add_playlist_items_fn,
            git_prompt_fn=git_prompt_fn,
            dry_run=dry_run,
        )

    def _offer_associated_artists(seed_name):
        suggested_names = suggest_associated_artists(seed_name)
        if not suggested_names:
            return
        resolved = []
        seen_suggested_ids = set(seen_artist_ids)
        for sname in suggested_names:
            try:
                hits = search_artists(sp, sname, limit=1)
                if hits and hits[0]["id"] not in seen_suggested_ids:
                    resolved.append(hits[0])
                    seen_suggested_ids.add(hits[0]["id"])
            except Exception:
                pass
        if not resolved:
            return
        print(f"\n  Suggested sub-artists/soloists for '{seed_name}':")
        for idx, m in enumerate(resolved, 1):
            print(f"    [{idx}] {m['name']} - {m['url']}")
        sel = input("  Add suggested sub-artists? ('all', comma-separated numbers, or Enter to skip): ").strip().lower()
        if not sel:
            return
        if sel == "all":
            chosen_indices = list(range(len(resolved)))
        else:
            chosen_indices = [
                int(p.strip()) - 1
                for p in sel.split(",")
                if p.strip().isdigit() and 0 <= int(p.strip()) - 1 < len(resolved)
            ]
        for idx in chosen_indices:
            m = resolved[idx]
            if m["id"] not in seen_artist_ids:
                artists.append({"id": m["id"], "name": m["name"]})
                seen_artist_ids.add(m["id"])
                print(f"  Added: {m['name']} ({m['id']})")

    artists = []
    seen_artist_ids = set()
    print("\nAdd seed artists (main artist and any sub-artists/soloists).")
    while True:
        entry = input("Enter artist name, Spotify URL, URI, or ID (or press Enter when done): ").strip()
        if not entry:
            if artists:
                break
            print("Add at least one artist.")
            continue

        added_artist = None
        if "spotify.com/artist/" in entry or entry.startswith("spotify:artist:"):
            aid = extract_artist_id(entry)
            try:
                info = fetch_artist_info(sp, aid)
                if info["id"] not in seen_artist_ids:
                    artists.append(info)
                    seen_artist_ids.add(info["id"])
                    added_artist = info
                    print(f"  Added: {info['name']} ({info['id']})")
            except Exception as e:
                print(f"  Could not fetch artist '{aid}': {e}")
        else:
            matches = search_artists(sp, entry, limit=5)
            if not matches:
                print(f"  No artists found for '{entry}'.")
                continue
            print("  Matches:")
            for idx, m in enumerate(matches, 1):
                print(f"    [{idx}] {m['name']} - {m['url']}")
            pick = input("  Select number (or Enter to skip): ").strip()
            if pick.isdigit():
                idx = int(pick) - 1
                if 0 <= idx < len(matches):
                    chosen = {"id": matches[idx]["id"], "name": matches[idx]["name"]}
                    if chosen["id"] not in seen_artist_ids:
                        artists.append(chosen)
                        seen_artist_ids.add(chosen["id"])
                        added_artist = chosen
                        print(f"  Added: {chosen['name']} ({chosen['id']})")

        if added_artist:
            _offer_associated_artists(added_artist["name"])

    appears_choice = input(
        "\nInclude 'appears_on' (guest features on other artists' albums/singles)? (y/n) [y]: "
    ).strip().lower()
    include_appears_on = appears_choice != "n"

    ai_choice = input("Enable AI (agy) semantic variant filter for edge cases? (y/n) [y]: ").strip().lower()
    use_ai_filter = ai_choice != "n"

    config = {
        "slug": slug,
        "name": name.lower(),
        "collection_type": "artist",
        "target_playlist_id": None,
        "artists": artists,
        "rules": {
            "include_groups": ["album", "single"],
            "include_appears_on": include_appears_on,
            "dedupe_strategy": "first_appearance",
            "order_mode": "chronological",
            "use_ai_variant_filter": use_ai_filter,
            "ai_instructions": DEFAULT_AI_INSTRUCTIONS,
        },
        "ignored_track_ids": [],
        "ignored_tracks": [],
        "ignored_album_ids": [],
        "pinned_track_ids": [],
        "track_ids": [],
        "tracks": [],
        "last_synced": None,
    }

    save_collection(config)

    run_now = input("\nRun initial sync and preview tracks now? (y/n) [y]: ").strip().lower()
    if run_now != "n":
        sync_collection(
            sp,
            config,
            replace_playlist_tracks_fn=replace_playlist_tracks_fn,
            add_playlist_items_fn=add_playlist_items_fn,
            git_prompt_fn=git_prompt_fn,
            dry_run=dry_run,
        )
    return config
