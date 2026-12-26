import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from spotipy.exceptions import SpotifyException
import collections_manager as cm


def make_track(
    tid,
    name,
    release_date,
    artists=None,
    artist_ids=None,
    album_id="alb_1",
    album_name="Album",
    disc_number=1,
    track_number=1,
):
    return {
        "id": tid,
        "name": name,
        "artists": artists or ["LE SSERAFIM"],
        "artist_ids": artist_ids or ["art_lsf"],
        "uri": f"spotify:track:{tid}",
        "disc_number": disc_number,
        "track_number": track_number,
        "album_id": album_id,
        "album_name": album_name,
        "release_date": release_date,
    }


class TestCollectionHelpers(unittest.TestCase):
    def test_slugify_name(self):
        self.assertEqual(cm.slugify_name("LE SSERAFIM Complete!"), "le-sserafim-complete")
        self.assertEqual(cm.slugify_name("   "), "collection")

    def test_extract_artist_id(self):
        self.assertEqual(
            cm.extract_artist_id("https://open.spotify.com/artist/4SpbR6yFEvexJuaBpgAU5p?si=123"),
            "4SpbR6yFEvexJuaBpgAU5p",
        )
        self.assertEqual(
            cm.extract_artist_id("spotify:artist:13y7CgLHjMVRMDqxdx0Xdo"),
            "13y7CgLHjMVRMDqxdx0Xdo",
        )
        self.assertEqual(cm.extract_artist_id("  abc123  "), "abc123")

    def test_extract_album_id(self):
        self.assertEqual(
            cm.extract_album_id("https://open.spotify.com/album/3e7vtKJ3m1zVh38VGq2g3H?si=abc"),
            "3e7vtKJ3m1zVh38VGq2g3H",
        )
        self.assertEqual(
            cm.extract_album_id("spotify:album:3e7vtKJ3m1zVh38VGq2g3H"),
            "3e7vtKJ3m1zVh38VGq2g3H",
        )
        self.assertEqual(cm.extract_album_id("  alb123  "), "alb123")

    def test_parse_release_date_precisions(self):
        self.assertEqual(cm.parse_release_date("2024-02-19"), (2024, 2, 19))
        self.assertEqual(cm.parse_release_date("2024-02"), (2024, 2, 28))
        self.assertEqual(cm.parse_release_date("2024"), (2024, 12, 31))
        self.assertEqual(cm.parse_release_date(""), (9999, 12, 31))

    def test_extract_base_title_strips_variants(self):
        self.assertEqual(cm.extract_base_title("Smart"), ("smart", False))
        self.assertEqual(cm.extract_base_title("Smart (Sped Up ver.)"), ("smart", True))
        self.assertEqual(cm.extract_base_title("Smart (English ver.)"), ("smart", True))
        self.assertEqual(cm.extract_base_title("FEARLESS - Japanese ver."), ("fearless", True))
        self.assertEqual(cm.extract_base_title("FEARLESS (2023 Ver.)"), ("fearless", True))
        self.assertEqual(cm.extract_base_title("CRAZY (feat. PinkPantheress) [Remix]"), ("crazy", True))


class TestBaseTitleClustering(unittest.TestCase):
    def test_keeps_earliest_single_over_later_album_and_variants(self):
        tracks = [
            make_track("t_album", "FEARLESS", "2023-05-01", album_id="alb_unforgiven"),
            make_track("t_jp", "FEARLESS - Japanese ver.", "2023-01-25", album_id="alb_jp"),
            make_track("t_orig", "FEARLESS", "2022-05-02", album_id="alb_fearless", track_number=2),
            make_track("t_2023", "FEARLESS (2023 Ver.)", "2023-05-01", album_id="alb_unforgiven"),
            make_track("t_jp_orig", "Choices", "2023-01-25", album_id="alb_jp", track_number=3),
        ]

        selected, skipped = cm.cluster_and_dedupe_tracks(tracks)
        self.assertEqual([t["id"] for t in selected], ["t_orig", "t_jp_orig"])
        self.assertEqual(len(skipped), 3)

    def test_same_day_clean_title_beats_suffixed_variant(self):
        tracks = [
            make_track("t_inst", "Smart (Instrumental)", "2024-02-19", track_number=2),
            make_track("t_sped", "Smart (Sped Up ver.)", "2024-02-19", track_number=3),
            make_track("t_orig", "Smart", "2024-02-19", track_number=1),
        ]
        selected, skipped = cm.cluster_and_dedupe_tracks(tracks)
        self.assertEqual([t["id"] for t in selected], ["t_orig"])
        self.assertEqual(len(skipped), 2)

    def test_standalone_feature_track_is_preserved(self):
        tracks = [
            make_track("t_collab", "Perfect Night (feat. Friends)", "2023-10-27"),
        ]
        selected, skipped = cm.cluster_and_dedupe_tracks(tracks)
        self.assertEqual([t["id"] for t in selected], ["t_collab"])
        self.assertEqual(len(skipped), 0)

    def test_chronological_interleaving_across_sub_artists(self):
        tracks = [
            make_track("t_2024", "EASY", "2024-02-19", artists=["LE SSERAFIM"]),
            make_track("t_2022_solo", "Raise y_our glass", "2022-08-09", artists=["HUH YUNJIN"]),
            make_track("t_2022_main", "FEARLESS", "2022-05-02", artists=["LE SSERAFIM"]),
        ]
        selected, _ = cm.cluster_and_dedupe_tracks(tracks)
        self.assertEqual([t["id"] for t in selected], ["t_2022_main", "t_2022_solo", "t_2024"])

    def test_ignored_and_pinned_tracks(self):
        tracks = [
            make_track("t_1", "Song A", "2022-05-02"),
            make_track("t_1_remix", "Song A (Cool Remix)", "2022-06-01"),
            make_track("t_2", "Song B", "2022-07-01"),
        ]
        selected, skipped = cm.cluster_and_dedupe_tracks(
            tracks,
            pinned_track_ids=["t_1_remix"],
            ignored_track_ids=["t_2"],
        )
        self.assertEqual([t["id"] for t in selected], ["t_1", "t_1_remix"])
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["track"]["id"], "t_2")


class TestAIVariantFilter(unittest.TestCase):
    @patch("collections_manager.subprocess.run")
    def test_filters_excluded_ids_from_agy_json(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout=json.dumps({
                "keep_ids": ["t_orig"],
                "exclude": [{"id": "t_kr", "reason": "Korean re-recording of Japanese original"}],
            })
        )
        candidates = [
            make_track("t_orig", "Choices", "2023-01-25"),
            make_track("t_kr", "초이스", "2023-05-01"),
        ]
        kept, excluded = cm.query_ai_for_variant_filter(candidates)
        self.assertEqual([t["id"] for t in kept], ["t_orig"])
        self.assertEqual(len(excluded), 1)
        self.assertEqual(excluded[0]["track"]["id"], "t_kr")

    @patch("collections_manager.subprocess.run", side_effect=FileNotFoundError("agy not found"))
    def test_falls_back_safely_when_agy_unavailable(self, mock_run):
        candidates = [make_track("t_1", "Song A", "2023-01-01")]
        kept, excluded = cm.query_ai_for_variant_filter(candidates)
        self.assertEqual([t["id"] for t in kept], ["t_1"])
        self.assertEqual(excluded, [])

    @patch("collections_manager.subprocess.run")
    def test_suggest_associated_artists_parses_json(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout=json.dumps({"artists": ["HUH YUNJIN", "KIM CHAEWON"]})
        )
        names = cm.suggest_associated_artists("LE SSERAFIM")
        self.assertEqual(names, ["HUH YUNJIN", "KIM CHAEWON"])

    def test_fetch_artist_albums_uses_limit_10(self):
        sp = MagicMock()
        sp._get.return_value = {"items": [{"id": "alb_1", "name": "FEARLESS"}], "next": None}
        albs = cm.fetch_artist_albums(sp, "art_lsf", ["album", "single"])
        self.assertEqual(len(albs), 1)
        sp._get.assert_called_once_with(
            "artists/art_lsf/albums",
            include_groups="album,single",
            limit=10,
        )


class TestCollectionSyncAndPersistence(unittest.TestCase):
    def test_save_load_list_collections(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(cm, "COLLECTIONS_DIR", tmpdir):
                cfg = {
                    "slug": "le-sserafim",
                    "name": "le sserafim",
                    "target_playlist_id": None,
                    "artists": [{"id": "art_lsf", "name": "LE SSERAFIM"}],
                    "rules": {"order_mode": "chronological"},
                    "ignored_track_ids": [],
                    "track_ids": [],
                }
                cm.save_collection(cfg)
                loaded = cm.load_collection("le-sserafim")
                self.assertEqual(loaded["name"], "le sserafim")
                listed = cm.list_collections()
                self.assertEqual(len(listed), 1)

    @patch("collections_manager.fetch_collection_discography")
    def test_dry_run_does_not_touch_spotify(self, mock_fetch):
        mock_fetch.return_value = [make_track("t_1", "FEARLESS", "2022-05-02")]
        sp = MagicMock()
        replace_fn = MagicMock()
        add_fn = MagicMock()
        cfg = {
            "slug": "test-col",
            "name": "test col",
            "target_playlist_id": None,
            "artists": [{"id": "art_lsf", "name": "LE SSERAFIM"}],
            "rules": {"order_mode": "chronological", "use_ai_variant_filter": False},
            "ignored_track_ids": [],
            "track_ids": [],
        }

        ok = cm.sync_collection(sp, cfg, replace_fn, add_fn, dry_run=True)
        self.assertTrue(ok)
        sp._post.assert_not_called()
        replace_fn.assert_not_called()
        add_fn.assert_not_called()

    @patch("builtins.input", side_effect=["r", "2", "y"])
    @patch("collections_manager.fetch_collection_discography")
    def test_interactive_reject_and_create_playlist(self, mock_fetch, mock_input):
        mock_fetch.return_value = [
            make_track("t_1", "FEARLESS", "2022-05-02"),
            make_track("t_2", "Unwanted Skit", "2022-05-02", track_number=2),
        ]
        sp = MagicMock()
        sp._post.return_value = {
            "id": "new_pl_123",
            "external_urls": {"spotify": "https://open.spotify.com/playlist/new_pl_123"},
        }
        replace_fn = MagicMock()
        add_fn = MagicMock()
        git_fn = MagicMock()

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(cm, "COLLECTIONS_DIR", tmpdir):
                cfg = {
                    "slug": "test-col",
                    "name": "test col",
                    "target_playlist_id": None,
                    "artists": [{"id": "art_lsf", "name": "LE SSERAFIM"}],
                    "rules": {"order_mode": "chronological", "use_ai_variant_filter": False},
                    "ignored_track_ids": [],
                    "track_ids": [],
                }
                ok = cm.sync_collection(sp, cfg, replace_fn, add_fn, git_prompt_fn=git_fn)

                self.assertTrue(ok)
                self.assertEqual(cfg["target_playlist_id"], "new_pl_123")
                self.assertEqual(cfg["track_ids"], ["t_1"])
                self.assertEqual(len(cfg["tracks"]), 1)
                self.assertEqual(cfg["tracks"][0]["name"], "FEARLESS")
                self.assertEqual(cfg["ignored_track_ids"], ["t_2"])
                self.assertEqual(cfg["ignored_tracks"][0]["name"], "Unwanted Skit")
                add_fn.assert_called_once_with(sp, "new_pl_123", ["spotify:track:t_1"])
                git_fn.assert_called_once()

    @patch("builtins.input", side_effect=["1", "", "2", "y"])
    def test_manual_exclude_removes_from_spotify_and_persists(self, mock_input):
        sp = MagicMock()
        remove_fn = MagicMock()
        git_fn = MagicMock()
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(cm, "COLLECTIONS_DIR", tmpdir):
                cfg = {
                    "slug": "ls",
                    "name": "ls",
                    "target_playlist_id": "pl_ls",
                    "artists": [{"id": "art_lsf", "name": "LE SSERAFIM"}],
                    "track_ids": ["t_1", "t_2"],
                    "tracks": [
                        {"id": "t_1", "name": "FEARLESS", "artists": ["LE SSERAFIM"], "release_date": "2022-05-02", "album_name": "FEARLESS"},
                        {"id": "t_2", "name": "Intro Track", "artists": ["LE SSERAFIM"], "release_date": "2022-05-02", "album_name": "FEARLESS"},
                    ],
                    "ignored_track_ids": [],
                    "ignored_tracks": [],
                }
                ok = cm.manage_collection_excludes(sp, cfg, remove_fn, git_prompt_fn=git_fn)
                self.assertTrue(ok)
                remove_fn.assert_called_once_with(sp, "pl_ls", ["spotify:track:t_2"])
                self.assertEqual(cfg["track_ids"], ["t_1"])
                self.assertEqual([t["id"] for t in cfg["tracks"]], ["t_1"])
                self.assertEqual(cfg["ignored_track_ids"], ["t_2"])
                self.assertEqual(cfg["ignored_tracks"][0]["name"], "Intro Track")
                git_fn.assert_called_once()

    @patch("builtins.input", side_effect=["2", "1"])
    def test_manual_exclude_restore_ignored_track(self, mock_input):
        sp = MagicMock()
        remove_fn = MagicMock()
        git_fn = MagicMock()
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(cm, "COLLECTIONS_DIR", tmpdir):
                cfg = {
                    "slug": "ls",
                    "name": "ls",
                    "target_playlist_id": "pl_ls",
                    "artists": [{"id": "art_lsf", "name": "LE SSERAFIM"}],
                    "track_ids": ["t_1"],
                    "tracks": [{"id": "t_1", "name": "FEARLESS", "artists": ["LE SSERAFIM"], "release_date": "2022-05-02", "album_name": "FEARLESS"}],
                    "ignored_track_ids": ["t_2"],
                    "ignored_tracks": [{"id": "t_2", "name": "Intro Track", "artists": ["LE SSERAFIM"], "release_date": "2022-05-02", "album_name": "FEARLESS"}],
                }
                ok = cm.manage_collection_excludes(sp, cfg, remove_fn, git_prompt_fn=git_fn)
                self.assertTrue(ok)
                self.assertEqual(cfg["ignored_track_ids"], [])
                self.assertEqual(cfg["ignored_tracks"], [])
                git_fn.assert_called_once()


    @patch("collections_manager.subprocess.run")
    def test_suggest_media_soundtracks_parses_json(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout=json.dumps({"albums": ["Arcane League of Legends", "Arcane Season 2"]})
        )
        albums = cm.suggest_media_soundtracks("Arcane")
        self.assertEqual(albums, ["Arcane League of Legends", "Arcane Season 2"])

    @patch("collections_manager.fetch_album_tracks")
    def test_fetch_media_collection_tracks_keeps_all_artists(self, mock_fetch_tracks):
        mock_fetch_tracks.side_effect = [
            [
                make_track("t_s1_1", "Playground - from the series Arcane", "2021-11-20", artists=["Bea Miller"], artist_ids=["a1"]),
                make_track("t_s1_2", "Guns for Hire - from the series Arcane", "2021-11-20", artists=["Woodkid"], artist_ids=["a2"]),
            ],
            [
                make_track("t_s2_1", "Ma Meilleure Ennemie", "2024-11-23", artists=["Stromae", "Pomme"], artist_ids=["a3", "a4"]),
            ],
        ]
        albums = [
            {"id": "alb_s1", "name": "Arcane S1", "release_date": "2021-11-20", "album_type": "album"},
            {"id": "alb_s2", "name": "Arcane S2", "release_date": "2024-11-23", "album_type": "album"},
        ]
        tracks = cm.fetch_media_collection_tracks(MagicMock(), albums)
        self.assertEqual([t["id"] for t in tracks], ["t_s1_1", "t_s1_2", "t_s2_1"])

    @patch("builtins.input", return_value="y")
    @patch("collections_manager.fetch_media_collection_tracks")
    def test_sync_media_collection_creates_chronological_playlist(self, mock_fetch_media, mock_input):
        mock_fetch_media.return_value = [
            make_track("t_s1", "Playground - from the series Arcane", "2021-11-20", artists=["Bea Miller"]),
            make_track("t_s1_dup", "Playground", "2024-11-23", artists=["Bea Miller"]),
            make_track("t_s2", "Ma Meilleure Ennemie", "2024-11-23", artists=["Stromae", "Pomme"]),
        ]
        sp = MagicMock()
        sp._post.return_value = {
            "id": "pl_arcane",
            "external_urls": {"spotify": "https://open.spotify.com/playlist/pl_arcane"},
        }
        replace_fn = MagicMock()
        add_fn = MagicMock()
        git_fn = MagicMock()

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(cm, "COLLECTIONS_DIR", tmpdir):
                cfg = {
                    "slug": "arcane",
                    "name": "arcane",
                    "collection_type": "media",
                    "media_query": "Arcane",
                    "target_playlist_id": None,
                    "albums": [{"id": "alb_s1", "name": "Arcane S1", "release_date": "2021-11-20"}],
                    "rules": {"order_mode": "chronological", "use_ai_variant_filter": False},
                    "ignored_track_ids": [],
                    "ignored_tracks": [],
                    "track_ids": [],
                    "tracks": [],
                }
                ok = cm.sync_collection(sp, cfg, replace_fn, add_fn, git_prompt_fn=git_fn)
                self.assertTrue(ok)
                self.assertEqual(cfg["target_playlist_id"], "pl_arcane")
                # Playground from 2021 wins over 2024 duplicate
                self.assertEqual(cfg["track_ids"], ["t_s1", "t_s2"])
                self.assertIn("media soundtrack: arcane", sp._post.call_args.kwargs["payload"]["description"])
                add_fn.assert_called_once_with(sp, "pl_arcane", ["spotify:track:t_s1", "spotify:track:t_s2"])

    def test_fetch_album_tracks_uses_cache(self):
        sp = MagicMock()
        cached_tracks = [make_track("t_cached", "Cached Song", "2024-01-01")]
        cache = {"alb_1": cached_tracks}
        result = cm.fetch_album_tracks(sp, {"id": "alb_1", "name": "Album"}, album_cache=cache)
        self.assertEqual(result, cached_tracks)
        sp._get.assert_not_called()

    @patch("collections_manager.fetch_album_tracks")
    @patch("collections_manager.fetch_artist_albums")
    def test_discography_skips_appears_on_compilations(self, mock_albums, mock_tracks):
        mock_albums.return_value = [
            {"id": "alb_orig", "name": "FEARLESS", "album_type": "single", "album_group": "single", "release_date": "2022-05-02"},
            {"id": "alb_feat", "name": "MAX Album", "album_type": "album", "album_group": "appears_on", "release_date": "2024-02-09"},
            {"id": "alb_comp", "name": "K-Pop Hits 2024", "album_type": "compilation", "album_group": "appears_on", "release_date": "2024-12-01"},
        ]
        mock_tracks.side_effect = [
            [make_track("t_1", "FEARLESS", "2022-05-02", artist_ids=["art_lsf"])],
            [make_track("t_2", "STUPID IN LOVE", "2024-02-09", artist_ids=["art_lsf", "art_max"])],
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(cm, "ALBUM_CACHE_FILE", os.path.join(tmpdir, "album_cache.json")):
                tracks = cm.fetch_collection_discography(
                    MagicMock(),
                    [{"id": "art_lsf", "name": "LE SSERAFIM"}],
                    include_groups=["album", "single", "appears_on"],
                    skip_appears_on_compilations=True,
                )
        self.assertEqual([t["id"] for t in tracks], ["t_1", "t_2"])
        self.assertEqual(mock_tracks.call_count, 2)

    @patch("collections_manager.fetch_collection_discography")
    def test_sync_collection_handles_http_429_cleanly(self, mock_fetch):
        mock_fetch.side_effect = SpotifyException(
            429, -1, "rate limit", headers={"Retry-After": "3660"}
        )
        cfg = {
            "slug": "ls",
            "name": "ls",
            "collection_type": "artist",
            "artists": [{"id": "art_lsf", "name": "LE SSERAFIM"}],
            "rules": {"order_mode": "chronological"},
            "track_ids": [],
        }
        ok = cm.sync_collection(MagicMock(), cfg, MagicMock(), MagicMock())
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
