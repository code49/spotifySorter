import json
import os
import subprocess
from datetime import datetime
from spotipy.exceptions import SpotifyException

import collections_manager as cm

MIXES_DIR = "mixes"


def default_mix_name(source_slugs):
    """Builds a clean lowercase dash-joined default mix name from source collection slugs."""
    cleaned = [cm.slugify_name(s) for s in source_slugs if s and str(s).strip()]
    return "-".join(cleaned) or "mix"


def load_mix(slug):
    """Loads a mix config JSON file by slug if it exists."""
    if not slug:
        return None
    filepath = os.path.join(MIXES_DIR, f"{slug}.json")
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: Failed to load mix '{slug}': {e}")
    return None


def save_mix(config):
    """Saves a mix config JSON file to MIXES_DIR and returns its path."""
    slug = config.get("slug") or cm.slugify_name(config.get("name", "mix"))
    config["slug"] = slug
    os.makedirs(MIXES_DIR, exist_ok=True)
    filepath = os.path.join(MIXES_DIR, f"{slug}.json")
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    print(f"Saved mix config to: {filepath}")
    return filepath


def list_mixes():
    """Returns a sorted list of all saved mix configs."""
    if not os.path.exists(MIXES_DIR):
        return []
    mixes = []
    for filename in os.listdir(MIXES_DIR):
        if filename.endswith(".json"):
            filepath = os.path.join(MIXES_DIR, filename)
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if "slug" not in data:
                        data["slug"] = filename[:-5]
                    mixes.append(data)
            except Exception:
                pass
    mixes.sort(key=lambda m: m.get("name", m.get("slug", "")).lower())
    return mixes


def merge_collection_tracks(source_slugs, order_mode="interleaved", ignored_track_ids=None):
    """Merges locally stored tracks from multiple saved collections.

    Returns (merged_tracks, source_counts, missing_slugs).
    """
    ignored = set(ignored_track_ids or [])
    per_source_tracks = []
    source_counts = {}
    missing_slugs = []
    seen_ids = set()

    for slug in source_slugs:
        col = cm.load_collection(slug)
        if not col:
            missing_slugs.append(slug)
            continue

        col_tracks = []
        raw_tracks = col.get("tracks", [])
        if raw_tracks:
            for t in raw_tracks:
                tid = t.get("id")
                if not tid or tid in ignored or tid in seen_ids:
                    continue
                seen_ids.add(tid)
                entry = dict(t)
                entry["source_collection"] = slug
                col_tracks.append(entry)
        else:
            for tid in col.get("track_ids", []):
                if not tid or tid in ignored or tid in seen_ids:
                    continue
                seen_ids.add(tid)
                col_tracks.append({
                    "id": tid,
                    "name": tid,
                    "artists": [],
                    "release_date": "",
                    "album_name": "",
                    "source_collection": slug,
                })

        source_counts[slug] = len(col_tracks)
        per_source_tracks.append(col_tracks)

    if order_mode == "interleaved":
        merged = []
        max_len = max((len(lst) for lst in per_source_tracks), default=0)
        for i in range(max_len):
            for lst in per_source_tracks:
                if i < len(lst):
                    merged.append(lst[i])
    elif order_mode == "chronological":
        merged = [t for lst in per_source_tracks for t in lst]
        merged.sort(
            key=lambda t: (
                cm.parse_release_date(t.get("release_date", "")),
                t.get("name", "").lower(),
            )
        )
    else:
        # grouped: preserve source_slugs order
        merged = [t for lst in per_source_tracks for t in lst]

    return merged, source_counts, missing_slugs


def suggest_similar_artists_for_mix(source_slugs):
    """Uses Antigravity CLI (agy) to suggest stylistically similar artists for a mix."""
    seed_names = []
    for slug in source_slugs:
        col = cm.load_collection(slug)
        if not col:
            continue
        if col.get("collection_type") == "media":
            seed_names.append(col.get("media_query") or col.get("name", slug))
        else:
            for a in col.get("artists", []):
                if a.get("name") and a["name"] not in seed_names:
                    seed_names.append(a["name"])

    if not seed_names:
        return []

    seeds_str = ", ".join(seed_names)
    prompt = (
        f"Suggest 6 music artists with a similar sonic style, mood, and vibe to: {seeds_str}.\n"
        f"Do NOT include any of the seed artists already listed.\n"
        f"Return ONLY raw JSON (no markdown backticks, no explanations) matching this exact format:\n"
        f"{{\n"
        f"  \"suggestions\": [\n"
        f"    {{\"name\": \"Artist Name\", \"reason\": \"short 1-line style match\"}}\n"
        f"  ]\n"
        f"}}\n"
    )

    print(f"\nQuerying Antigravity CLI (agy) for artists similar to {seeds_str} (~10-15s)...", flush=True)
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
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as e:
        print(f"Warning: Could not fetch similar artist suggestions ({e}).")
        return []

    first_brace = raw.find("{")
    last_brace = raw.rfind("}")
    if first_brace == -1 or last_brace == -1:
        return []

    try:
        data = json.loads(raw[first_brace : last_brace + 1])
    except json.JSONDecodeError:
        return []

    suggestions = []
    for item in data.get("suggestions", []):
        if isinstance(item, dict) and item.get("name"):
            suggestions.append({
                "name": str(item["name"]).strip(),
                "reason": str(item.get("reason", "")).strip(),
            })
    return suggestions


def build_mix_description(config):
    """Builds a lowercase Spotify playlist description for a mix with a timestamp."""
    slugs_str = ", ".join(config.get("source_collections", []))
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    return f"[ai mix] combines collections: {slugs_str} (last synced: {now_str})".lower()


def display_mix_preview(config, merged_tracks, source_counts, missing_slugs):
    """Displays a readable preview of a mix sync."""
    print("\n" + "=" * 60)
    print(f"  MIX SYNC PREVIEW: {config['name']}")
    print("=" * 60)
    print(f"  Order mode:    {config.get('order_mode', 'interleaved')}")
    print(f"  Total tracks:  {len(merged_tracks)}")
    print("  Sources:")
    for slug, cnt in source_counts.items():
        print(f"    - {slug}: {cnt} track(s)")
    if missing_slugs:
        print(f"  Warning - missing collection config(s): {', '.join(missing_slugs)}")
    empty_slugs = [slug for slug, cnt in source_counts.items() if cnt == 0]
    if empty_slugs:
        print(f"  Warning - unsynced (0-track) collection(s): {', '.join(empty_slugs)}")

    if merged_tracks:
        print("\nTrack Order Preview (first 15):")
        for idx, t in enumerate(merged_tracks[:15], 1):
            artists = ", ".join(t.get("artists", []))
            rdate = t.get("release_date") or "unknown"
            src = t.get("source_collection", "")
            print(f"  [{idx}] [{src}] {rdate} | {t.get('name', '')} - {artists}")
        if len(merged_tracks) > 15:
            print(f"  ... and {len(merged_tracks) - 15} more track(s).")
    print("=" * 60)


def sync_mix(
    sp,
    config,
    replace_playlist_tracks_fn,
    add_playlist_items_fn,
    git_prompt_fn=None,
    dry_run=False,
):
    """Merges source collections and creates or updates the combined Spotify mix playlist."""
    source_slugs = config.get("source_collections", [])
    merged_tracks, source_counts, missing_slugs = merge_collection_tracks(
        source_slugs,
        order_mode=config.get("order_mode", "interleaved"),
        ignored_track_ids=config.get("ignored_track_ids", []),
    )

    empty_slugs = [slug for slug, cnt in source_counts.items() if cnt == 0]
    if empty_slugs and not dry_run:
        print(f"\nDetected {len(empty_slugs)} unsynced source collection(s): {', '.join(empty_slugs)}")
        auto_sync = input("Sync these unsynced source collection(s) first? (y/n) [y]: ").strip().lower()
        if auto_sync != "n":
            for eslug in empty_slugs:
                ecol = cm.load_collection(eslug)
                if ecol:
                    cm.sync_collection(
                        sp,
                        ecol,
                        replace_playlist_tracks_fn=replace_playlist_tracks_fn,
                        add_playlist_items_fn=add_playlist_items_fn,
                        git_prompt_fn=git_prompt_fn,
                        dry_run=False,
                    )
            merged_tracks, source_counts, missing_slugs = merge_collection_tracks(
                source_slugs,
                order_mode=config.get("order_mode", "interleaved"),
                ignored_track_ids=config.get("ignored_track_ids", []),
            )

    display_mix_preview(config, merged_tracks, source_counts, missing_slugs)

    if not merged_tracks:
        print("\nNo tracks available across source collections. Sync the source collections first.")
        return False

    if dry_run:
        print("\nDry run complete. No changes were made to Spotify or local state.")
        return True

    confirm = input("\nApply this mix to Spotify? (y/n): ").strip().lower()
    if confirm != "y":
        print("Mix sync cancelled.")
        return False

    description = build_mix_description(config)
    final_track_ids = [t["id"] for t in merged_tracks]
    target_pl_id = config.get("target_playlist_id")

    try:
        if not target_pl_id:
            pl_name = config["name"].strip().lower()
            print(f"\nCreating new private Spotify playlist '{pl_name}'...")
            new_pl = sp._post(
                "me/playlists",
                payload={
                    "name": pl_name,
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
            print(f"\nUpdating mix playlist '{config['name']}' ({len(final_track_ids)} tracks)...")
            replace_playlist_tracks_fn(sp, target_pl_id, final_track_ids)
            try:
                sp.playlist_change_details(target_pl_id, description=description)
            except Exception as e:
                print(f"Warning: Could not update playlist description: {e}")
    except SpotifyException as e:
        if getattr(e, "http_status", None) == 429:
            print(f"\n{cm._format_rate_limit_message(e)}")
            return False
        raise

    config["track_ids"] = final_track_ids
    config["tracks"] = [cm.serialize_track_summary(t) for t in merged_tracks]
    config["last_synced"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    filepath = save_mix(config)
    print("\nMix sync completed successfully!")

    if git_prompt_fn:
        git_prompt_fn(filepath, f"Update mix '{config['name']}'")

    return True


def discover_similar_artists_interactive(
    sp,
    config,
    replace_playlist_tracks_fn,
    add_playlist_items_fn,
    git_prompt_fn=None,
    dry_run=False,
):
    """Suggests similar artists for a mix, creates collection configs for approved picks, and links them."""
    suggestions = suggest_similar_artists_for_mix(config.get("source_collections", []))
    if not suggestions:
        print("No similar artist suggestions returned.")
        return False

    print(f"\nSuggested similar artists for mix '{config['name']}':")
    for idx, s in enumerate(suggestions, 1):
        reason = f" — {s['reason']}" if s.get("reason") else ""
        print(f"  [{idx}] {s['name']}{reason}")

    sel = input("\nAdd artists as linked collections? ('all', comma-separated numbers, or Enter to skip): ").strip().lower()
    if not sel:
        return False

    chosen_indices = list(range(len(suggestions))) if sel == "all" else [
        int(p.strip()) - 1
        for p in sel.split(",")
        if p.strip().isdigit() and 0 <= int(p.strip()) - 1 < len(suggestions)
    ]
    if not chosen_indices:
        print("No valid selections.")
        return False

    added_slugs = []
    source_slugs = list(config.get("source_collections", []))

    for idx in chosen_indices:
        artist_name = suggestions[idx]["name"]
        new_slug = cm.slugify_name(artist_name)

        existing_col = cm.load_collection(new_slug)
        if existing_col:
            print(f"  Reusing existing collection '{new_slug}'.")
        else:
            try:
                hits = cm.search_artists(sp, artist_name, limit=1)
            except SpotifyException as e:
                if getattr(e, "http_status", None) == 429:
                    print(f"\n{cm._format_rate_limit_message(e)}")
                    break
                raise
            if not hits:
                print(f"  Could not find '{artist_name}' on Spotify. Skipping.")
                continue
            artist_obj = {"id": hits[0]["id"], "name": hits[0]["name"]}
            new_col = {
                "slug": new_slug,
                "name": artist_obj["name"].lower(),
                "collection_type": "artist",
                "target_playlist_id": None,
                "artists": [artist_obj],
                "rules": {
                    "include_groups": ["album", "single"],
                    "include_appears_on": True,
                    "skip_appears_on_compilations": True,
                    "dedupe_strategy": "first_appearance",
                    "order_mode": "chronological",
                    "use_ai_variant_filter": True,
                    "ai_instructions": cm.DEFAULT_AI_INSTRUCTIONS,
                },
                "ignored_track_ids": [],
                "ignored_tracks": [],
                "ignored_album_ids": [],
                "pinned_track_ids": [],
                "track_ids": [],
                "tracks": [],
                "last_synced": None,
            }
            cm.save_collection(new_col)
            print(f"  Created collection '{new_slug}' for {artist_obj['name']} ({artist_obj['id']}).")

        if new_slug not in source_slugs:
            source_slugs.append(new_slug)
            added_slugs.append(new_slug)

    if added_slugs:
        config["source_collections"] = source_slugs
        filepath = save_mix(config)
        print(f"\nLinked {len(added_slugs)} collection(s) to mix '{config['name']}': {', '.join(added_slugs)}")
        print("Sync any newly created collections so their tracks populate this mix.")
        if git_prompt_fn:
            git_prompt_fn(filepath, f"Add suggested collections to mix '{config['name']}'")
        return True
    return False


def create_mix_interactive(
    sp,
    replace_playlist_tracks_fn,
    add_playlist_items_fn,
    git_prompt_fn=None,
    dry_run=False,
):
    """Interactive wizard to create a new mix combining saved collections."""
    saved_cols = cm.list_collections()
    if not saved_cols:
        print("No saved collections found in collections/. Create at least one collection first.")
        return None

    print("\n" + "=" * 50)
    print("              CREATE NEW MIX")
    print("=" * 50)

    print("\nAvailable Collections:")
    for idx, col in enumerate(saved_cols, 1):
        ctype = col.get("collection_type", "artist")
        tcount = len(col.get("track_ids", []))
        print(f"  [{idx}] {col['slug']} [{ctype}] ({tcount} tracks)")

    raw_picks = input("\nSelect collections to combine (comma-separated numbers, e.g. 1,5): ").strip()
    source_slugs = []
    for part in raw_picks.split(","):
        part = part.strip()
        if part.isdigit():
            i = int(part) - 1
            if 0 <= i < len(saved_cols):
                cslug = saved_cols[i]["slug"]
                if cslug not in source_slugs:
                    source_slugs.append(cslug)

    if not source_slugs:
        print("Error: Select at least one collection.")
        return None

    suggested_name = default_mix_name(source_slugs)
    name = input(f"\nEnter mix playlist name [{suggested_name}]: ").strip() or suggested_name
    slug = cm.slugify_name(name)

    print("\nSelect track ordering mode:")
    print("  [1] Interleaved (alternates tracks across collections) [default]")
    print("  [2] Chronological (all tracks sorted by release date)")
    print("  [3] Grouped (keeps collections in selected order)")
    mode_choice = input("Select an option (1-3) [1]: ").strip() or "1"
    order_mode = {"1": "interleaved", "2": "chronological", "3": "grouped"}.get(mode_choice, "interleaved")

    config = {
        "slug": slug,
        "name": name.lower(),
        "target_playlist_id": None,
        "source_collections": source_slugs,
        "order_mode": order_mode,
        "ignored_track_ids": [],
        "ignored_tracks": [],
        "track_ids": [],
        "tracks": [],
        "last_synced": None,
    }
    save_mix(config)

    suggest_choice = input("\nSuggest similar artists to add to this mix via agy? (y/n) [n]: ").strip().lower()
    if suggest_choice == "y":
        discover_similar_artists_interactive(
            sp,
            config,
            replace_playlist_tracks_fn=replace_playlist_tracks_fn,
            add_playlist_items_fn=add_playlist_items_fn,
            git_prompt_fn=git_prompt_fn,
            dry_run=dry_run,
        )

    run_now = input("\nSync and preview this mix now? (y/n) [y]: ").strip().lower()
    if run_now != "n":
        sync_mix(
            sp,
            config,
            replace_playlist_tracks_fn=replace_playlist_tracks_fn,
            add_playlist_items_fn=add_playlist_items_fn,
            git_prompt_fn=git_prompt_fn,
            dry_run=dry_run,
        )
    return config
