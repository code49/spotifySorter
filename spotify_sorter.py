import os
import sys
import json
import argparse
import subprocess
import re
from datetime import datetime
from dotenv import load_dotenv
import spotipy
from spotipy.oauth2 import SpotifyOAuth, SpotifyOauthError
import collections_manager
import mixes_manager

# Load environment variables from .env file
load_dotenv()

def check_env_vars():
    """Checks if all required environment variables are set."""
    required_vars = ["SPOTIPY_CLIENT_ID", "SPOTIPY_CLIENT_SECRET", "SPOTIPY_REDIRECT_URI"]
    missing = [var for var in required_vars if not os.getenv(var)]
    if missing:
        print("Error: Missing environment variables in .env file.")
        print("Please copy .env.template to .env and fill in the following values:")
        for var in missing:
            print(f"  - {var}")
        print("\nYou can get these credentials by creating an app on the Spotify Developer Dashboard:")
        print("https://developer.spotify.com/dashboard")
        sys.exit(1)

def get_spotify_client():
    """Authenticates with Spotify and returns a Spotify client instance."""
    check_env_vars()
    
    # Scopes needed for reading and writing playlists
    scopes = [
        "playlist-read-private",
        "playlist-read-collaborative",
        "playlist-modify-public",
        "playlist-modify-private"
    ]
    
    # SpotifyOAuth handles retrieving token, caching, and refreshing automatically
    auth_manager = SpotifyOAuth(
        client_id=os.getenv("SPOTIPY_CLIENT_ID"),
        client_secret=os.getenv("SPOTIPY_CLIENT_SECRET"),
        redirect_uri=os.getenv("SPOTIPY_REDIRECT_URI"),
        scope=" ".join(scopes),
        open_browser=True
    )

    # Validate cached token upfront; if revoked/expired, clear .cache and re-authenticate cleanly
    try:
        cached = auth_manager.cache_handler.get_cached_token()
        if cached:
            auth_manager.validate_token(cached)
    except SpotifyOauthError as e:
        cache_path = getattr(auth_manager.cache_handler, "cache_path", ".cache")
        print(f"\nCached Spotify token is invalid ({e}). Removing '{cache_path}' to re-authenticate...")
        if cache_path and os.path.exists(cache_path):
            os.remove(cache_path)
        auth_manager.get_access_token(as_dict=False)
    
    # Disable automatic long 429 sleeps (Spotify can return 24-hour Retry-After headers)
    return spotipy.Spotify(auth_manager=auth_manager, retries=0, status_retries=0)

def get_playlist_tracks(sp, playlist_id):
    """Fetches all tracks from a playlist, handling API pagination."""
    tracks_info = []
    
    # We query the newer 'playlists/{playlist_id}/items' endpoint directly
    # to avoid 403 errors with older versions of spotipy (like the one in NixOS)
    # which still target the deprecated '/tracks' endpoint.
    # Note: The modern endpoint nests the track details under the 'item' key rather than 'track'.
    results = sp._get(
        f"playlists/{playlist_id}/items",
        fields="items(item(id,name,artists(id,name),album(id,name,release_date),duration_ms,popularity,uri,is_local)),next",
        additional_types="track",
        limit=100
    )
    
    while results:
        for item in results.get('items', []):
            track = item.get('item')
            if not track:
                continue
            
            # Skip local tracks since they might not have IDs/URIs for Spotify API actions
            if track.get('is_local'):
                continue
                
            artists = [artist['name'] for artist in track.get('artists', [])]
            
            tracks_info.append({
                'id': track.get('id'),
                'name': track.get('name'),
                'artists': artists,
                'album': track.get('album', {}).get('name'),
                'release_date': track.get('album', {}).get('release_date'),
                'duration_ms': track.get('duration_ms'),
                'popularity': track.get('popularity'),
                'uri': track.get('uri')
            })
            
        # Get next page if it exists
        if results.get('next'):
            results = sp.next(results)
        else:
            results = None
            
    return tracks_info

def extract_playlist_id(playlist_input):
    """Extracts playlist ID from a URL, URI, or uses the string as-is."""
    if "spotify.com/playlist/" in playlist_input:
        # Split by slash and strip query parameters
        parts = playlist_input.split("playlist/")
        if len(parts) > 1:
            return parts[1].split("?")[0]
    elif playlist_input.startswith("spotify:playlist:"):
        return playlist_input.split("spotify:playlist:")[1]
    
    return playlist_input.strip()

def extract_json_content(text):
    """Extracts raw JSON content from a text string that might contain markdown blocks or surrounding text."""
    if not text:
        return None
    text = text.strip()
    
    # Strip markdown block wrappers if present (e.g. ```json ... ``` or ``` ...)
    if text.startswith("```"):
        first_newline = text.find("\n")
        if first_newline != -1:
            text = text[first_newline:].strip()
        if text.endswith("```"):
            text = text[:-3].strip()
            
    # Find the outermost braces to clean up any extra text
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace != -1:
        text = text[first_brace:last_brace+1]
        
    return text

STATES_DIR = "states"

def update_description_timestamp(description):
    """Strips any existing ' (Last sorted: ...)' tag and appends a new one with the current timestamp."""
    if not description:
        description = "[ai sorted]"
    clean_desc = re.sub(r"\s*\(Last sorted: \d{4}-\d{2}-\d{2} \d{2}:\d{2}\)", "", description.strip(), flags=re.IGNORECASE)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    return f"{clean_desc} (Last sorted: {now_str})".lower()

def add_playlist_items(sp, playlist_id, uris, position=None):
    """Adds tracks to a playlist using the modern '/items' endpoint to avoid 403 errors."""
    plid = sp._get_id("playlist", playlist_id)
    payload = {"uris": uris}
    if position is not None:
        payload["position"] = position
    return sp._post(f"playlists/{plid}/items", payload=payload)

def remove_playlist_items(sp, playlist_id, uris, snapshot_id=None):
    """Removes tracks from a playlist using the modern '/items' endpoint to avoid 403 errors."""
    plid = sp._get_id("playlist", playlist_id)
    payload = {"items": [{"uri": uri} for uri in uris]}
    if snapshot_id:
        payload["snapshot_id"] = snapshot_id
    return sp._delete(f"playlists/{plid}/items", payload=payload)

def replace_playlist_tracks(sp, playlist_id, track_ids):
    """Replaces all tracks in a Spotify playlist using the modern '/items' endpoint."""
    plid = sp._get_id("playlist", playlist_id)
    uris = [f"spotify:track:{tid}" for tid in track_ids]
    
    # Replace first chunk of 100 (or clear if empty)
    first_chunk = uris[:100]
    payload = {"uris": first_chunk}
    sp._put(f"playlists/{plid}/items", payload=payload)
    
    # Add remaining tracks in chunks of 100
    for i in range(100, len(uris), 100):
        chunk = uris[i:i+100]
        add_playlist_items(sp, plid, chunk)

def load_sorting_state(input_playlist_id):
    """Loads the sorted state for the given playlist ID if it exists."""
    if not input_playlist_id:
        return None
    filename = os.path.join(STATES_DIR, f"sorting_state_{input_playlist_id}.json")
    if os.path.exists(filename):
        try:
            with open(filename, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: Failed to load sorting state file: {e}")
    return None

def save_sorting_state(input_playlist_id, input_playlist_name, created_playlists):
    """Saves the sorted state for the given playlist ID."""
    if not input_playlist_id:
        return
    
    # Ensure states directory exists
    os.makedirs(STATES_DIR, exist_ok=True)
    
    filename = os.path.join(STATES_DIR, f"sorting_state_{input_playlist_id}.json")
    state = {
        "input_playlist_id": input_playlist_id,
        "input_playlist_name": input_playlist_name,
        "created_playlists": created_playlists
    }
    try:
        with open(filename, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
        print(f"Saved sorting state to: {filename}")
    except Exception as e:
        print(f"Failed to save sorting state: {e}")

def prompt_git_commit_and_push_path(filename, commit_message):
    """Asks the user if they want to commit a tracked JSON file and push it to GitHub."""
    if not filename or not os.path.exists(filename):
        return

    # Check if git is available and if we are inside a git repository
    try:
        subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return

    try:
        # Check if the specific file has changes (modified or untracked)
        result = subprocess.run(
            ["git", "status", "--porcelain", filename],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True
        )
        if not result.stdout.strip():
            return
    except subprocess.CalledProcessError:
        return

    # If we reach here, there are changes to the file.
    print(f"\nDetected changes to state file: {filename}")
    confirm = input("Would you like to commit the state and push it to GitHub? (y/n): ").strip().lower()
    if confirm == 'y':
        try:
            # 1. Stage the file
            print(f"Staging {filename}...")
            subprocess.run(["git", "add", filename], check=True)
            
            # 2. Commit the file
            print(f"Committing changes: \"{commit_message}\"...")
            subprocess.run(["git", "commit", "-m", commit_message], check=True)
            
            # 3. Push to upstream branch
            branch_result = subprocess.run(
                ["git", "branch", "--show-current"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True
            )
            current_branch = branch_result.stdout.strip()
            remote_branch = current_branch if current_branch else "master"
            
            print(f"Pushing to GitHub (origin {remote_branch})...")
            subprocess.run(["git", "push", "origin", remote_branch], check=True)
            print("Successfully committed and pushed state to GitHub!")
        except subprocess.CalledProcessError as e:
            print(f"\nGit operation failed: {e}")
            print("Please resolve manually or verify your SSH/HTTPS authentication credentials.")

def prompt_git_commit_and_push(playlist_id, playlist_name):
    """Asks the user if they want to commit the state file and push it to GitHub."""
    if not playlist_id:
        return
    filename = os.path.join(STATES_DIR, f"sorting_state_{playlist_id}.json")
    prompt_git_commit_and_push_path(filename, f"Update sorting state for playlist '{playlist_name}'")

def query_ai_for_sorting(tracks, query_instruction=None, existing_playlists=None):
    """Invokes the Antigravity CLI to categorize tracks based on user query instructions."""
    # Construct a compact track list for the prompt to conserve context space
    tracks_str = ""
    for i, t in enumerate(tracks):
        artists = ", ".join(t['artists'])
        tracks_str += f"{i}. {t['name']} - {artists} (ID: {t['id']})\n"
        
    if existing_playlists:
        existing_categories_str = "\n".join([
            f"- {pl['name']}: {pl['description']}" for pl in existing_playlists
        ])
        prompt = (
            f"You are helping to sort new songs into an existing set of playlist categories.\n\n"
            f"Existing Playlist Categories:\n{existing_categories_str}\n\n"
            f"Instructions:\n"
            f"1. Group the new tracks listed below into these existing categories where they fit best.\n"
            f"2. If a track absolutely does not fit any of the existing categories, you may propose a new category. The name of any new category must be strictly 1 or 2 words, in all lowercase with a dash (e.g. 'ambient-chill', 'hard-rock'). The description of any new category must start with '[ai sorted]'.\n"
            f"3. Do NOT include any emojis in the playlist names."
        )
    else:
        prompt = (
            f"Analyze the following Spotify tracks and group them into logical, cohesive playlist categories based on their genre, vibe, mood, or style.\n\n"
            f"Strict Constraints on Playlist Format:\n"
            f"1. Playlist 'name' must be very short—strictly 1 or 2 words, in all lowercase with a dash between words (e.g. 'chill-pop', 'classic-rock', 'acoustic'). Do NOT include any emojis.\n"
            f"2. Use the 'description' field to hold a longer descriptive title/theme (e.g. 'Mellow Synth-Pop and 80s Dance Pop') followed by details explaining the mood/style. Start the description with the tag '[ai sorted]'."
        )
        
    if query_instruction:
        prompt += f"\n\nAdditional user sorting instructions: {query_instruction}"
    
    prompt += (
        f"\n\nYour response must be a valid JSON object matching this structure (do not include markdown backticks like ```json, do not write explanations, return ONLY the raw JSON):\n"
        f"{{\n"
        f"  \"playlists\": [\n"
        f"    {{\n"
        f"      \"name\": \"chill-pop\",\n"
        f"      \"description\": \"[ai sorted] Mellow Synth-Pop and 80s Dance Pop. Cozy, late-night listening vibe.\",\n"
        f"      \"track_ids\": [\"track_id_1\", \"track_id_2\"]\n"
        f"    }}\n"
        f"  ]\n"
        f"}}\n\n"
        f"Note: Ensure the 'track_ids' array contains the actual track IDs (e.g. from the list below, NOT the index numbers like 0, 1, 2).\n\n"
        f"Tracks to sort:\n{tracks_str}"
    )
    
    print("\nQuerying Antigravity CLI (agy) for sorting recommendations. Please wait...")
    try:
        result = subprocess.run(
            ["agy", "-p", prompt],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True
        )
        return result.stdout.strip()
    except subprocess.CalledProcessError as e:
        print(f"\nError running agy CLI: {e.stderr}")
        return None
    except FileNotFoundError:
        print("\nError: 'agy' CLI command not found in your PATH.")
        print("Please make sure the Antigravity CLI is installed and available.")
        return None

def parse_proposed_playlists(raw_ai_output, tracks):
    """Parses the JSON AI output and resolves track ID/index mappings back to original tracks."""
    raw_json = extract_json_content(raw_ai_output)
    if not raw_json:
        print("Error: Could not find JSON block in AI response.")
        return None
        
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as e:
        print(f"Error: Failed to parse response as JSON: {e}")
        print(f"Cleaned output was:\n{raw_json}")
        return None
        
    playlists = data.get("playlists", [])
    if not playlists:
        print("Error: No playlists found in AI response.")
        return None
        
    # Build maps for robust resolution of tracks
    id_map = {t['id']: t for t in tracks if t.get('id')}
    index_map = {str(i): t for i, t in enumerate(tracks)}
    
    proposed_playlists = []
    for pl in playlists:
        name = pl.get("name")
        if name:
            # Enforce lowercase and dash separation
            name = name.strip().lower().replace(" ", "-")
            
        description = pl.get("description", "")
        track_ids = pl.get("track_ids", [])
        
        # Ensure description starts with '[ai sorted]' and is completely lowercase
        desc_stripped = description.strip().lower()
        if desc_stripped and not desc_stripped.startswith("[ai sorted]"):
            description = f"[ai sorted] {desc_stripped}"
        elif not desc_stripped:
            description = "[ai sorted]"
        else:
            description = desc_stripped
            
        pl_tracks = []
        for tid in track_ids:
            tid_str = str(tid).strip()
            # 1. Resolve by direct ID
            if tid_str in id_map:
                pl_tracks.append(id_map[tid_str])
            # 2. Resolve by index reference
            elif tid_str in index_map:
                pl_tracks.append(index_map[tid_str])
            # 3. Resolve by partial matching (in case AI trimmed it)
            else:
                found = False
                for track_id, track_obj in id_map.items():
                    if tid_str in track_id or track_id in tid_str:
                        pl_tracks.append(track_obj)
                        found = True
                        break
                if not found:
                    print(f"Warning: Could not find track corresponding to ID reference '{tid}'")
                    
        if pl_tracks:
            proposed_playlists.append({
                "name": name,
                "description": description,
                "tracks": pl_tracks
            })
            
    return proposed_playlists

def display_proposed_playlists(proposed_playlists):
    """Displays the grouped playlists and their tracks to the user."""
    print("\n" + "="*50)
    print("           PROPOSED SUBSET PLAYLISTS")
    print("="*50)
    for idx, pl in enumerate(proposed_playlists, 1):
        print(f"\n{idx}. 🎵 {pl['name']}")
        if pl['description']:
            print(f"   Description: {pl['description']}")
        print(f"   Tracks ({len(pl['tracks'])}):")
        for track in pl['tracks'][:5]:
            artists = ", ".join(track['artists'])
            print(f"     - {track['name']} - {artists}")
        if len(pl['tracks']) > 5:
            print(f"     - ... and {len(pl['tracks']) - 5} more")
    print("="*50)

def create_spotify_playlists(sp, proposed_playlists):
    """Creates the proposed playlists on Spotify, populates them, and returns state metadata."""
    try:
        user_id = sp.current_user()['id']
    except Exception as e:
        print(f"Failed to get current user details: {e}")
        return []
        
    created_playlists_state = []
    print(f"\nCreating playlists on Spotify account: {user_id}")
    for pl in proposed_playlists:
        name = pl['name']
        description = update_description_timestamp(pl['description'])
        tracks = pl['tracks']
        
        print(f"\nCreating playlist '{name}' ({len(tracks)} tracks)...")
        try:
            # We call the modern 'me/playlists' endpoint directly
            # to avoid 403 errors with older versions of spotipy (like the one in NixOS)
            # which still target the deprecated 'users/{user_id}/playlists' endpoint.
            playlist_data = {
                "name": name,
                "public": False,
                "collaborative": False,
                "description": description
            }
            new_pl = sp._post("me/playlists", payload=playlist_data)
            
            # Batch tracks in chunks of 100 for API safety
            track_uris = [t['uri'] for t in tracks if t.get('uri')]
            for i in range(0, len(track_uris), 100):
                chunk = track_uris[i:i+100]
                add_playlist_items(sp, new_pl['id'], chunk)
                
            print(f"Successfully created: {new_pl['external_urls']['spotify']}")
            
            created_playlists_state.append({
                "name": name,
                "id": new_pl['id'],
                "description": description,
                "track_ids": [t['id'] for t in tracks if t.get('id')]
            })
        except Exception as e:
            print(f"Failed to create playlist '{name}': {e}")
            
    return created_playlists_state

def delete_created_playlists(sp, created_playlists):
    """Deletes/unfollows existing sub-playlists on Spotify."""
    if not created_playlists:
        return
    print(f"\nDeleting {len(created_playlists)} existing sub-playlist(s) from Spotify...")
    for pl in created_playlists:
        pl_id = pl.get("id")
        pl_name = pl.get("name", "unknown")
        if not pl_id:
            continue
        try:
            print(f"  - Deleting/unfollowing '{pl_name}' ({pl_id})...")
            sp._delete(f"playlists/{pl_id}/followers")
            print(f"    Successfully deleted '{pl_name}'.")
        except Exception as e:
            print(f"    Warning: Could not delete playlist '{pl_name}' ({pl_id}): {e}")
    print("Deletion of existing sub-playlists complete.\n")

def perform_complete_resort(sp, playlist_id, playlist_name, tracks, args_query=None):
    """Executes a complete re-sort of a playlist safely:
    1. Runs AI sorting on all tracks without existing category constraints.
    2. Displays proposed playlists for review.
    3. Upon confirmation, creates new sub-playlists on Spotify first.
    4. Deletes old sub-playlists only after new playlists succeed.
    5. Saves updated state and offers git commit/push.
    """
    state = load_sorting_state(playlist_id)
    existing_sub_pls = state.get("created_playlists", []) if state else []
    if existing_sub_pls:
        print(f"\nFound {len(existing_sub_pls)} existing sub-playlist(s) for '{playlist_name}' in state.")
        print("Existing sub-playlists will remain intact until new playlists are confirmed and created.")

    # Prompt for query instruction if not provided or set to 'force'
    query_instruction = args_query
    if query_instruction is None or query_instruction == "force":
        query_instruction = input(
            "Enter sorting instructions (e.g. 'by decade', 'energetic/chill', or press Enter to let AI decide): "
        ).strip()
        if not query_instruction:
            query_instruction = None

    raw_ai_output = query_ai_for_sorting(tracks, query_instruction, existing_playlists=None)
    if not raw_ai_output:
        print("Sorting failed: Could not get a response from Antigravity CLI. Existing playlists were not modified.")
        return False

    proposed_playlists = parse_proposed_playlists(raw_ai_output, tracks)
    if not proposed_playlists:
        print("Sorting failed: Could not parse playlists from AI response. Existing playlists were not modified.")
        return False

    display_proposed_playlists(proposed_playlists)

    if existing_sub_pls:
        prompt_msg = f"\nCreate these new playlists and delete the {len(existing_sub_pls)} existing sub-playlist(s) on Spotify? (y/n): "
    else:
        prompt_msg = "\nDo you want to create these new playlists on your Spotify account? (y/n): "

    confirm = input(prompt_msg).strip().lower()
    if confirm == 'y':
        created_playlists = create_spotify_playlists(sp, proposed_playlists)
        if created_playlists:
            if existing_sub_pls:
                delete_created_playlists(sp, existing_sub_pls)
            save_sorting_state(playlist_id, playlist_name, created_playlists)
            print("\nComplete re-sort completed successfully!")
            prompt_git_commit_and_push(playlist_id, playlist_name)
            return True
        else:
            print("Failed to create new playlists on Spotify. Existing playlists and state were not modified.")
            return False
    else:
        print("\nComplete re-sort cancelled. Existing playlists and state were not modified.")
        return False

def list_previously_sorted_playlists():
    """Reads all sorting state files and returns a list of dictionaries with info."""
    if not os.path.exists(STATES_DIR):
        return []
    playlists = []
    for filename in os.listdir(STATES_DIR):
        if filename.startswith("sorting_state_") and filename.endswith(".json"):
            filepath = os.path.join(STATES_DIR, filename)
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    state = json.load(f)
                    playlists.append({
                        "id": state.get("input_playlist_id"),
                        "name": state.get("input_playlist_name", "Unknown Name"),
                        "sub_playlists_count": len(state.get("created_playlists", []))
                    })
            except Exception:
                pass
    playlists.sort(key=lambda x: x["name"].lower())
    return playlists

def get_cached_playlist_info(output_file):
    """Loads metadata about the cached playlist if it exists."""
    if os.path.exists(output_file):
        try:
            with open(output_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {
                    "playlist_name": data.get("playlist_name", "Cached Playlist"),
                    "playlist_id": data.get("playlist_id"),
                    "tracks_count": len(data.get("tracks", []))
                }
        except Exception:
            pass
    return None

def run_collections_menu(sp, dry_run=False):
    """Interactive menu for creating and syncing artist/sub-artist collections."""
    saved = collections_manager.list_collections()

    print("\n" + "=" * 50)
    print("             COLLECTIONS MENU")
    print("=" * 50)

    options = []
    for col in saved:
        col_type = col.get("collection_type", "artist")
        track_count = len(col.get("track_ids", []))
        if col_type == "media":
            source_summary = f"{len(col.get('albums', []))} album(s)"
        else:
            source_summary = f"{len(col.get('artists', []))} artist(s)"
        options.append({
            "type": "sync",
            "config": col,
            "display": f"Manage [{col_type}]: '{col['name']}' ({source_summary}, {track_count} tracks)",
        })

    options.append({
        "type": "create",
        "display": "Create a new collection (artist discography or media soundtrack)",
    })
    options.append({
        "type": "exit",
        "display": "Exit",
    })

    for idx, opt in enumerate(options, 1):
        print(f"  [{idx}] {opt['display']}")
    print("=" * 50)

    choice = input(f"\nSelect an option (1-{len(options)}): ").strip()
    if not choice.isdigit():
        print("Invalid input. Exiting.")
        return

    choice_idx = int(choice) - 1
    if choice_idx < 0 or choice_idx >= len(options):
        print("Invalid option. Exiting.")
        return

    selected = options[choice_idx]
    if selected["type"] == "sync":
        col_cfg = selected["config"]
        print(f"\nSelected Collection: '{col_cfg['name']}' ({col_cfg['slug']})")
        print("Select action:")
        print("  [1] Sync collection (scan discography & update Spotify)")
        print("  [2] Manage manual excludes (exclude tracks / restore ignored tracks)")
        print("  [3] Cancel")
        act = input("Select an option (1-3): ").strip()
        if act == "1":
            collections_manager.sync_collection(
                sp,
                col_cfg,
                replace_playlist_tracks_fn=replace_playlist_tracks,
                add_playlist_items_fn=add_playlist_items,
                git_prompt_fn=prompt_git_commit_and_push_path,
                dry_run=dry_run,
            )
        elif act == "2":
            collections_manager.manage_collection_excludes(
                sp,
                col_cfg,
                remove_playlist_items_fn=remove_playlist_items,
                get_playlist_tracks_fn=get_playlist_tracks,
                git_prompt_fn=prompt_git_commit_and_push_path,
            )
        else:
            print("Cancelled.")
    elif selected["type"] == "create":
        collections_manager.create_collection_interactive(
            sp,
            replace_playlist_tracks_fn=replace_playlist_tracks,
            add_playlist_items_fn=add_playlist_items,
            git_prompt_fn=prompt_git_commit_and_push_path,
            dry_run=dry_run,
        )
    else:
        print("Exiting.")


def run_mixes_menu(sp, dry_run=False):
    """Interactive menu for creating, syncing, and expanding mixes."""
    saved = mixes_manager.list_mixes()

    print("\n" + "=" * 50)
    print("               MIXES MENU")
    print("=" * 50)

    options = []
    for mix in saved:
        src_count = len(mix.get("source_collections", []))
        inline_count = len(mix.get("inline_artists", []))
        track_count = len(mix.get("track_ids", []))
        src_desc = f"{src_count} collection(s)"
        if inline_count:
            src_desc += f", {inline_count} inline artist(s)"
        options.append({
            "type": "manage",
            "config": mix,
            "display": f"Manage mix: '{mix['name']}' ({src_desc}, {track_count} tracks)",
        })

    options.append({
        "type": "create",
        "display": "Create a new mix (combine collections + optional similar artists)",
    })
    options.append({
        "type": "exit",
        "display": "Exit",
    })

    for idx, opt in enumerate(options, 1):
        print(f"  [{idx}] {opt['display']}")
    print("=" * 50)

    choice = input(f"\nSelect an option (1-{len(options)}): ").strip()
    if not choice.isdigit():
        print("Invalid input. Exiting.")
        return

    choice_idx = int(choice) - 1
    if choice_idx < 0 or choice_idx >= len(options):
        print("Invalid option. Exiting.")
        return

    selected = options[choice_idx]
    if selected["type"] == "manage":
        mix_cfg = selected["config"]
        print(f"\nSelected Mix: '{mix_cfg['name']}' ({mix_cfg['slug']})")
        print("Select action:")
        print("  [1] Sync mix (merge source collections & update Spotify)")
        print("  [2] Suggest similar artists via agy & link to mix")
        print("  [3] Cancel")
        act = input("Select an option (1-3): ").strip()
        if act == "1":
            mixes_manager.sync_mix(
                sp,
                mix_cfg,
                replace_playlist_tracks_fn=replace_playlist_tracks,
                add_playlist_items_fn=add_playlist_items,
                git_prompt_fn=prompt_git_commit_and_push_path,
                dry_run=dry_run,
            )
        elif act == "2":
            mixes_manager.discover_similar_artists_interactive(
                sp,
                mix_cfg,
                replace_playlist_tracks_fn=replace_playlist_tracks,
                add_playlist_items_fn=add_playlist_items,
                git_prompt_fn=prompt_git_commit_and_push_path,
                dry_run=dry_run,
            )
        else:
            print("Cancelled.")
    elif selected["type"] == "create":
        mixes_manager.create_mix_interactive(
            sp,
            replace_playlist_tracks_fn=replace_playlist_tracks,
            add_playlist_items_fn=add_playlist_items,
            git_prompt_fn=prompt_git_commit_and_push_path,
            dry_run=dry_run,
        )
    else:
        print("Exiting.")


def main():
    parser = argparse.ArgumentParser(description="Read, capture, and sort a Spotify playlist into subset playlists.")
    parser.add_argument(
        "playlist", 
        nargs="?", 
        help="The Spotify Playlist URL, URI, or ID (e.g. spotify:playlist:37i9dQZF1DXcBWIGmq5BmE)"
    )
    parser.add_argument(
        "--output", 
        default="playlist_tracks.json", 
        help="Output JSON file path (default: playlist_tracks.json)"
    )
    parser.add_argument(
        "--sort",
        action="store_true",
        help="Trigger the AI sorting process"
    )
    parser.add_argument(
        "--resort", "--re-sort",
        action="store_true",
        dest="resort",
        help="Completely re-sort a playlist: delete existing sub-playlists on Spotify, re-scan unsorted playlist, re-sort songs with AI, and create new playlists."
    )
    parser.add_argument(
        "--query",
        help="Provide specific instructions for AI sorting (e.g., 'group by decade', 'acoustic vs electronic'). Use 'force' to reset existing sort state."
    )
    parser.add_argument(
        "--collection",
        nargs="?",
        const="__menu__",
        help="Manage collections interactively, or pass a collection slug to sync directly."
    )
    parser.add_argument(
        "--collection-new",
        action="store_true",
        help="Create a new artist/sub-artist collection interactively."
    )
    parser.add_argument(
        "--collection-exclude",
        metavar="SLUG",
        help="Manually exclude tracks from a saved collection or restore ignored tracks."
    )
    parser.add_argument(
        "--mix",
        nargs="?",
        const="__menu__",
        help="Manage mixes interactively, or pass a mix slug to sync directly."
    )
    parser.add_argument(
        "--mix-new",
        action="store_true",
        help="Create a new mix combining saved collections."
    )
    parser.add_argument(
        "--mix-suggest",
        metavar="SLUG",
        help="Suggest stylistically similar artists for an existing mix via agy."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview collection or mix sync changes without modifying Spotify or local state."
    )
    args = parser.parse_args()

    # Handle direct mix CLI commands
    if args.mix_suggest:
        mix_cfg = mixes_manager.load_mix(args.mix_suggest)
        if not mix_cfg:
            print(f"Error: Mix '{args.mix_suggest}' not found in {mixes_manager.MIXES_DIR}/.")
            sys.exit(1)
        sp = get_spotify_client()
        mixes_manager.discover_similar_artists_interactive(
            sp,
            mix_cfg,
            replace_playlist_tracks_fn=replace_playlist_tracks,
            add_playlist_items_fn=add_playlist_items,
            git_prompt_fn=prompt_git_commit_and_push_path,
            dry_run=args.dry_run,
        )
        sys.exit(0)

    if args.mix_new:
        sp = get_spotify_client()
        mixes_manager.create_mix_interactive(
            sp,
            replace_playlist_tracks_fn=replace_playlist_tracks,
            add_playlist_items_fn=add_playlist_items,
            git_prompt_fn=prompt_git_commit_and_push_path,
            dry_run=args.dry_run,
        )
        sys.exit(0)

    if args.mix is not None:
        sp = get_spotify_client()
        if args.mix == "__menu__":
            run_mixes_menu(sp, dry_run=args.dry_run)
        else:
            mix_cfg = mixes_manager.load_mix(args.mix)
            if not mix_cfg:
                print(f"Error: Mix '{args.mix}' not found in {mixes_manager.MIXES_DIR}/.")
                sys.exit(1)
            mixes_manager.sync_mix(
                sp,
                mix_cfg,
                replace_playlist_tracks_fn=replace_playlist_tracks,
                add_playlist_items_fn=add_playlist_items,
                git_prompt_fn=prompt_git_commit_and_push_path,
                dry_run=args.dry_run,
            )
        sys.exit(0)

    # Handle direct collection CLI commands
    if args.collection_exclude:
        config = collections_manager.load_collection(args.collection_exclude)
        if not config:
            print(f"Error: Collection '{args.collection_exclude}' not found in {collections_manager.COLLECTIONS_DIR}/.")
            sys.exit(1)
        sp = get_spotify_client()
        collections_manager.manage_collection_excludes(
            sp,
            config,
            remove_playlist_items_fn=remove_playlist_items,
            get_playlist_tracks_fn=get_playlist_tracks,
            git_prompt_fn=prompt_git_commit_and_push_path,
        )
        sys.exit(0)
    if args.collection_new:
        sp = get_spotify_client()
        collections_manager.create_collection_interactive(
            sp,
            replace_playlist_tracks_fn=replace_playlist_tracks,
            add_playlist_items_fn=add_playlist_items,
            git_prompt_fn=prompt_git_commit_and_push_path,
            dry_run=args.dry_run,
        )
        sys.exit(0)

    if args.collection is not None:
        sp = get_spotify_client()
        if args.collection == "__menu__":
            run_collections_menu(sp, dry_run=args.dry_run)
        else:
            config = collections_manager.load_collection(args.collection)
            if not config:
                print(f"Error: Collection '{args.collection}' not found in {collections_manager.COLLECTIONS_DIR}/.")
                sys.exit(1)
            collections_manager.sync_collection(
                sp,
                config,
                replace_playlist_tracks_fn=replace_playlist_tracks,
                add_playlist_items_fn=add_playlist_items,
                git_prompt_fn=prompt_git_commit_and_push_path,
                dry_run=args.dry_run,
            )
        sys.exit(0)
    
    is_resort_requested = args.resort or (args.query == "force")
    tracks = []
    playlist_name = "Cached Playlist"
    playlist_id = None
    use_cache = False
    
    # Check if a playlist was provided via CLI
    if args.playlist:
        playlist_id = extract_playlist_id(args.playlist)
    else:
        # Show interactive menu
        previously_sorted = list_previously_sorted_playlists()
        cached_info = get_cached_playlist_info(args.output)
        
        print("\n" + "="*50)
        print("          SPOTIFY PLAYLIST SORTER MENU")
        print("="*50)
        
        options = []
        
        # 1. Previously sorted playlists
        if previously_sorted:
            print("\nPreviously Sorted Playlists:")
            for pl in previously_sorted:
                options.append({
                    "type": "sorted",
                    "id": pl["id"],
                    "name": pl["name"],
                    "display": f"Manage/re-sort: '{pl['name']}' ({pl['id']}) - {pl['sub_playlists_count']} sub-playlists"
                })
        
        # 2. Cached playlist option
        if cached_info and cached_info.get("playlist_id"):
            options.append({
                "type": "cache",
                "id": cached_info["playlist_id"],
                "name": cached_info["playlist_name"],
                "display": f"Load last fetched from local cache: '{cached_info['playlist_name']}' ({cached_info['tracks_count']} tracks)"
            })
            
        # 3. New playlist option
        options.append({
            "type": "new",
            "display": "Sort a new playlist (from URL, URI, or ID)"
        })

        # 4. Collections option
        saved_collections = collections_manager.list_collections()
        options.append({
            "type": "collections",
            "display": f"Manage collections (artist discographies & media soundtracks) - {len(saved_collections)} saved"
        })

        # 5. Mixes option
        saved_mixes = mixes_manager.list_mixes()
        options.append({
            "type": "mixes",
            "display": f"Manage mixes (combined collections + similar artists) - {len(saved_mixes)} saved"
        })
        
        # 6. Exit option
        options.append({
            "type": "exit",
            "display": "Exit"
        })
        
        # Display menu options
        for idx, opt in enumerate(options, 1):
            print(f"  [{idx}] {opt['display']}")
        print("="*50)
        
        try:
            choice = input(f"\nSelect an option (1-{len(options)}): ").strip()
            if not choice.isdigit():
                print("Invalid input. Exiting.")
                sys.exit(1)
            
            choice_idx = int(choice) - 1
            if choice_idx < 0 or choice_idx >= len(options):
                print("Invalid option. Exiting.")
                sys.exit(1)
                
            selected_opt = options[choice_idx]
            
            if selected_opt["type"] == "sorted":
                playlist_id = selected_opt["id"]
                playlist_name = selected_opt["name"]
                print(f"\nSelected Playlist: '{playlist_name}' ({playlist_id})")
                print("Select action:")
                print("  [1] Re-scan & incremental sync (sync additions/deletions)")
                print("  [2] Complete re-sort (delete existing sub-playlists, re-scan unsorted source, re-sort songs)")
                print("  [3] Cancel")
                action_choice = input("Select an option (1-3): ").strip()
                if action_choice == '2':
                    is_resort_requested = True
                    print(f"\nPreparing complete re-sort for playlist: '{playlist_name}'...")
                elif action_choice == '3':
                    print("Exiting.")
                    sys.exit(0)
                else:
                    print(f"\nRe-scanning playlist: '{playlist_name}'...")
            elif selected_opt["type"] == "cache":
                playlist_id = selected_opt["id"]
                playlist_name = selected_opt["name"]
                use_cache = True
                print(f"\nLoading '{playlist_name}' from cache...")
            elif selected_opt["type"] == "new":
                playlist_input = input("\nEnter Spotify Playlist URL, URI, or ID: ").strip()
                if not playlist_input:
                    print("Error: No playlist provided.")
                    sys.exit(1)
                playlist_id = extract_playlist_id(playlist_input)
            elif selected_opt["type"] == "collections":
                sp = get_spotify_client()
                run_collections_menu(sp, dry_run=args.dry_run)
                sys.exit(0)
            elif selected_opt["type"] == "mixes":
                sp = get_spotify_client()
                run_mixes_menu(sp, dry_run=args.dry_run)
                sys.exit(0)
            else:
                print("Exiting.")
                sys.exit(0)
        except (KeyboardInterrupt, SystemExit):
            print("\nExiting.")
            sys.exit(0)
            
    if is_resort_requested:
        use_cache = False

    if use_cache:
        try:
            with open(args.output, "r", encoding="utf-8") as f:
                cache_data = json.load(f)
                tracks = cache_data.get("tracks", [])
                playlist_name = cache_data.get("playlist_name", "Cached Playlist")
                playlist_id = cache_data.get("playlist_id")
            print(f"Loaded {len(tracks)} tracks from cache: '{playlist_name}' (ID: {playlist_id})")
        except Exception as e:
            print(f"Failed to read cache file: {e}")
            use_cache = False
            
    if not use_cache:
        # Prompt for playlist if not provided via command line/menu
        if not playlist_id:
            playlist_input = input("Enter Spotify Playlist URL, URI, or ID: ").strip()
            if not playlist_input:
                print("Error: No playlist provided.")
                sys.exit(1)
            playlist_id = extract_playlist_id(playlist_input)
        
        print("Authenticating with Spotify...")
        try:
            sp = get_spotify_client()
            user = sp.current_user()
            print(f"Authenticated as: {user['display_name']} ({user['id']})")
        except Exception as e:
            print(f"Authentication failed: {e}")
            sys.exit(1)
            
        print(f"Fetching playlist details for ID: {playlist_id}...")
        try:
            playlist = sp.playlist(playlist_id, fields="name,description,owner(display_name)")
            playlist_name = playlist['name']
            print(f"\nPlaylist Name: {playlist_name}")
            print(f"Description: {playlist['description'] or 'No description'}")
            print(f"Owner: {playlist['owner']['display_name']}")
        except Exception as e:
            print(f"Failed to fetch playlist metadata: {e}")
            sys.exit(1)
            
        print("Retrieving tracks...")
        try:
            tracks = get_playlist_tracks(sp, playlist_id)
            print(f"Successfully retrieved {len(tracks)} tracks.")
        except Exception as e:
            print(f"Failed to retrieve tracks: {e}")
            sys.exit(1)
            
        # Save tracks list to JSON cache
        try:
            output_data = {
                "playlist_name": playlist_name,
                "playlist_id": playlist_id,
                "owner": playlist["owner"]["display_name"],
                "total_tracks": len(tracks),
                "tracks": tracks
            }
            with open(args.output, "w", encoding="utf-8") as f:
                json.dump(output_data, f, indent=2, ensure_ascii=False)
            print(f"Saved track details to: {args.output}")
        except Exception as e:
            print(f"Failed to save output cache: {e}")

    # Check if a complete re-sort was requested directly or via menu
    if is_resort_requested:
        if 'sp' not in locals():
            sp = get_spotify_client()
        perform_complete_resort(sp, playlist_id, playlist_name, tracks, args.query)
        sys.exit(0)

    # Load existing sorting state
    state = load_sorting_state(playlist_id)
    force_resort = args.query == "force"
    
    if state and not force_resort:
        print(f"\nFound existing sorting state for this playlist ('{state['input_playlist_name']}')")
        
        # Check if target playlists on Spotify are in sync with state
        out_of_sync = False
        spotify_playlists_tracks = {}
        
        print("\nVerifying synchronization of target playlists on Spotify...")
        if 'sp' not in locals():
            sp = get_spotify_client()
            
        state_playlists = state.get("created_playlists", [])
        for spl in state_playlists:
            try:
                actual_tracks = get_playlist_tracks(sp, spl['id'])
                actual_ids = [t['id'] for t in actual_tracks if t.get('id')]
                spotify_playlists_tracks[spl['id']] = actual_ids
                
                state_ids = spl.get("track_ids", [])
                if set(actual_ids) != set(state_ids):
                    print(f"⚠️ Playlist '{spl['name']}' is out of sync with stored state.")
                    print(f"  - In State:   {len(state_ids)} tracks")
                    print(f"  - On Spotify: {len(actual_ids)} tracks")
                    out_of_sync = True
            except Exception as e:
                print(f"Warning: Could not verify sync state of playlist '{spl['name']}': {e}")
                
        if out_of_sync:
            print("\nSpotify playlists do not match your stored state.")
            print("Options:")
            print("  1. Revert Spotify playlists to match the stored state.")
            print("  2. Update the stored state to match the current Spotify playlists.")
            sync_choice = input("Select an option (1 or 2): ").strip()
            
            if sync_choice == '1':
                print("\nReverting Spotify playlists to match stored state...")
                for spl in state_playlists:
                    actual_ids = spotify_playlists_tracks.get(spl['id'], [])
                    state_ids = spl.get("track_ids", [])
                    if set(actual_ids) != set(state_ids):
                        print(f"  Updating '{spl['name']}' tracks on Spotify...")
                        replace_playlist_tracks(sp, spl['id'], state_ids)
                        new_desc = update_description_timestamp(spl.get('description', ''))
                        try:
                            sp.playlist_change_details(spl['id'], description=new_desc)
                            spl['description'] = new_desc
                        except Exception as e:
                            print(f"Failed to update description for '{spl['name']}': {e}")
                save_sorting_state(playlist_id, playlist_name, state_playlists)
                print("Reversion complete. Spotify playlists match stored state.")
            elif sync_choice == '2':
                print("\nUpdating stored state to match current Spotify playlists...")
                for spl in state_playlists:
                    actual_ids = spotify_playlists_tracks.get(spl['id'], [])
                    spl['track_ids'] = actual_ids
                    new_desc = update_description_timestamp(spl.get('description', ''))
                    try:
                        sp.playlist_change_details(spl['id'], description=new_desc)
                        spl['description'] = new_desc
                    except Exception as e:
                        print(f"Failed to update description for '{spl['name']}': {e}")
                save_sorting_state(playlist_id, playlist_name, state_playlists)
                print("State updated successfully.")
            else:
                print("Invalid choice. Exiting.")
                sys.exit(1)
                
        # Build set of IDs in current playlist vs state
        current_ids = {t['id'] for t in tracks if t.get('id')}
        state_playlists = state.get("created_playlists", [])
        
        state_ids = set()
        for spl in state_playlists:
            state_ids.update(spl.get("track_ids", []))
            
        new_track_objs = [t for t in tracks if t.get('id') and t['id'] not in state_ids]
        removed_ids = state_ids - current_ids
        
        print("\nStatus vs Sorted State:")
        print(f"  - Total tracks currently in playlist: {len(tracks)}")
        print(f"  - Tracks already sorted in state:    {len(state_ids)}")
        print(f"  - New tracks to sort:                {len(new_track_objs)}")
        print(f"  - Removed tracks to clean up:        {len(removed_ids)}")
        
        if not new_track_objs and not removed_ids:
            print("\nAll tracks are up to date and correctly sorted.")
            choice = input("Would you like to force a complete re-sort? (y/n): ").strip().lower()
            if choice == 'y':
                if 'sp' not in locals():
                    sp = get_spotify_client()
                perform_complete_resort(sp, playlist_id, playlist_name, tracks, args.query)
                sys.exit(0)
            else:
                prompt_git_commit_and_push(playlist_id, playlist_name)
                print("Exiting.")
                sys.exit(0)
                
        if state:
            # 1. Handle removed tracks
            if removed_ids:
                print(f"\nDetected {len(removed_ids)} tracks removed from the input playlist.")
                confirm_remove = input("Would you like to remove these tracks from the sorted playlists on Spotify? (y/n): ").strip().lower()
                if confirm_remove == 'y':
                    if 'sp' not in locals():
                        print("Authenticating with Spotify for removal permissions...")
                        sp = get_spotify_client()
                    
                    for spl in state_playlists:
                        pl_removed_ids = [tid for tid in spl.get("track_ids", []) if tid in removed_ids]
                        if pl_removed_ids:
                            print(f"Removing {len(pl_removed_ids)} tracks from '{spl['name']}'...")
                            try:
                                uris_to_remove = [f"spotify:track:{tid}" for tid in pl_removed_ids]
                                for i in range(0, len(uris_to_remove), 100):
                                    chunk = uris_to_remove[i:i+100]
                                    remove_playlist_items(sp, spl['id'], chunk)
                                spl['track_ids'] = [tid for tid in spl['track_ids'] if tid not in pl_removed_ids]
                                
                                # Update timestamp description since items changed
                                new_desc = update_description_timestamp(spl.get('description', ''))
                                sp.playlist_change_details(spl['id'], description=new_desc)
                                spl['description'] = new_desc
                            except Exception as e:
                                print(f"Failed to remove tracks from '{spl['name']}': {e}")
                                
                    save_sorting_state(playlist_id, playlist_name, state_playlists)
                    
            # 2. Handle new tracks
            if new_track_objs:
                print(f"\nFound {len(new_track_objs)} new tracks to sort:")
                for i, t in enumerate(new_track_objs[:10], 1):
                    artists_str = ", ".join(t['artists'])
                    print(f"  {i}. {t['name']} - {artists_str}")
                if len(new_track_objs) > 10:
                    print(f"  ... and {len(new_track_objs) - 10} more.")
                    
                choice = input("\nWould you like to sort these new tracks now? (y/n): ").strip().lower()
                if choice == 'y':
                    query_instruction = args.query
                    if query_instruction is None:
                        query_instruction = input(
                            "Enter sorting instructions for new tracks (or press Enter to let AI decide): "
                        ).strip()
                        if not query_instruction:
                            query_instruction = None
                            
                    # Query agy with existing playlists passed as reference
                    raw_ai_output = query_ai_for_sorting(new_track_objs, query_instruction, state_playlists)
                    if not raw_ai_output:
                        print("Sorting failed.")
                        sys.exit(1)
                        
                    proposed_new = parse_proposed_playlists(raw_ai_output, new_track_objs)
                    if not proposed_new:
                        print("Sorting failed: Could not parse AI response.")
                        sys.exit(1)
                        
                    display_proposed_playlists(proposed_new)
                    
                    confirm = input("\nApply these changes to your Spotify playlists? (y/n): ").strip().lower()
                    if confirm == 'y':
                        if 'sp' not in locals():
                            print("Authenticating with Spotify for creation/addition permissions...")
                            sp = get_spotify_client()
                            
                        existing_name_to_pl = {spl['name']: spl for spl in state_playlists}
                        
                        for pl in proposed_new:
                            name = pl['name']
                            description = pl['description']
                            pl_tracks = pl['tracks']
                            track_ids = [t['id'] for t in pl_tracks if t.get('id')]
                            track_uris = [t['uri'] for t in pl_tracks if t.get('uri')]
                            
                            if name in existing_name_to_pl:
                                target_pl = existing_name_to_pl[name]
                                print(f"\nAdding {len(pl_tracks)} new tracks to existing playlist '{name}'...")
                                try:
                                    for i in range(0, len(track_uris), 100):
                                        chunk = track_uris[i:i+100]
                                        add_playlist_items(sp, target_pl['id'], chunk)
                                    target_pl['track_ids'].extend(track_ids)
                                    
                                    # Update description timestamp on Spotify and in state
                                    new_desc = update_description_timestamp(target_pl.get('description', ''))
                                    sp.playlist_change_details(target_pl['id'], description=new_desc)
                                    target_pl['description'] = new_desc
                                    
                                    print("Added successfully.")
                                except Exception as e:
                                    print(f"Failed to add tracks: {e}")
                            else:
                                print(f"\nCreating new playlist '{name}' ({len(pl_tracks)} tracks)...")
                                try:
                                    new_desc = update_description_timestamp(description)
                                    playlist_data = {
                                        "name": name,
                                        "public": False,
                                        "collaborative": False,
                                        "description": new_desc
                                    }
                                    new_pl = sp._post("me/playlists", payload=playlist_data)
                                    for i in range(0, len(track_uris), 100):
                                        chunk = track_uris[i:i+100]
                                        add_playlist_items(sp, new_pl['id'], chunk)
                                    print(f"Successfully created: {new_pl['external_urls']['spotify']}")
                                    
                                    state_playlists.append({
                                        "name": name,
                                        "id": new_pl['id'],
                                        "description": new_desc,
                                        "track_ids": track_ids
                                    })
                                except Exception as e:
                                    print(f"Failed to create playlist: {e}")
                                    
                        save_sorting_state(playlist_id, playlist_name, state_playlists)
                        print("\nIncremental sorting completed successfully!")
                    else:
                        print("\nCancelled.")
            else:
                print("\nNo new tracks to sort.")
            prompt_git_commit_and_push(playlist_id, playlist_name)
            sys.exit(0)
            
    # Determine if we should perform AI sorting (first time or force resort)
    should_sort = args.sort or (args.query is not None)
    if not should_sort:
        choice = input("\nWould you like to sort this playlist into subset playlists? (y/n): ").strip().lower()
        if choice == 'y':
            should_sort = True
            
    if should_sort:
        # Prompt for query instruction if not provided
        query_instruction = args.query
        if query_instruction is None or query_instruction == "force":
            query_instruction = input(
                "Enter sorting instructions (e.g. 'by decade', 'energetic/chill', or press Enter to let AI decide): "
            ).strip()
            if not query_instruction:
                query_instruction = None
                
        # Query the Antigravity CLI for grouping proposal
        raw_ai_output = query_ai_for_sorting(tracks, query_instruction)
        if not raw_ai_output:
            print("Sorting failed: Could not get a response from Antigravity.")
            sys.exit(1)
            
        # Parse output
        proposed_playlists = parse_proposed_playlists(raw_ai_output, tracks)
        if not proposed_playlists:
            print("Sorting failed: Could not parse playlists from AI response.")
            sys.exit(1)
            
        # Show results to the user
        display_proposed_playlists(proposed_playlists)
        
        # Confirm and create
        confirm = input("\nDo you want to create these playlists on your Spotify account? (y/n): ").strip().lower()
        if confirm == 'y':
            # Re-authenticate if we loaded from cache and don't have a spotipy client active yet
            if 'sp' not in locals():
                print("Authenticating with Spotify for creation permissions...")
                try:
                    sp = get_spotify_client()
                except Exception as e:
                    print(f"Authentication failed: {e}")
                    sys.exit(1)
            created_playlists = create_spotify_playlists(sp, proposed_playlists)
            if created_playlists:
                save_sorting_state(playlist_id, playlist_name, created_playlists)
            print("\nAll done!")
        else:
            print("\nPlaylist creation cancelled.")
        
        prompt_git_commit_and_push(playlist_id, playlist_name)

if __name__ == "__main__":
    main()
