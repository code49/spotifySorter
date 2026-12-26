import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from spotipy.exceptions import SpotifyException
import collections_manager as cm
import mixes_manager as mm


class TestMixPersistenceAndMerging(unittest.TestCase):
    def setUp(self):
        self.tmpdir_obj = tempfile.TemporaryDirectory()
        self.tmpdir = self.tmpdir_obj.name
        self.cols_dir = os.path.join(self.tmpdir, "collections")
        self.mixes_dir = os.path.join(self.tmpdir, "mixes")
        os.makedirs(self.cols_dir, exist_ok=True)
        os.makedirs(self.mixes_dir, exist_ok=True)

        self.col_jn = {
            "slug": "jn",
            "name": "jn",
            "collection_type": "artist",
            "artists": [{"id": "a_jn", "name": "Jeena"}],
            "track_ids": ["t_jn_1", "t_jn_2", "t_shared"],
            "tracks": [
                {"id": "t_jn_1", "name": "Ocean", "artists": ["Jeena"], "release_date": "2023-11-09", "album_name": "Ocean"},
                {"id": "t_jn_2", "name": "Flourish", "artists": ["Jeena"], "release_date": "2025-06-06", "album_name": "Flourish"},
                {"id": "t_shared", "name": "Collab Song", "artists": ["Jeena", "Sung Holly"], "release_date": "2025-07-01", "album_name": "Collab"},
            ],
        }
        self.col_sh = {
            "slug": "sh",
            "name": "sh",
            "collection_type": "artist",
            "artists": [{"id": "a_sh", "name": "Sung Holly"}],
            "track_ids": ["t_sh_1", "t_shared", "t_sh_2"],
            "tracks": [
                {"id": "t_sh_1", "name": "SIMPLE", "artists": ["Sung Holly"], "release_date": "2024-03-01", "album_name": "SIMPLE"},
                {"id": "t_shared", "name": "Collab Song", "artists": ["Jeena", "Sung Holly"], "release_date": "2025-07-01", "album_name": "Collab"},
                {"id": "t_sh_2", "name": "LIGHTNING", "artists": ["Sung Holly"], "release_date": "2026-01-10", "album_name": "LIGHTNING"},
            ],
        }
        with open(os.path.join(self.cols_dir, "jn.json"), "w", encoding="utf-8") as f:
            json.dump(self.col_jn, f)
        with open(os.path.join(self.cols_dir, "sh.json"), "w", encoding="utf-8") as f:
            json.dump(self.col_sh, f)

    def tearDown(self):
        self.tmpdir_obj.cleanup()

    def test_default_mix_name_strips_whitespace_and_joins_with_dashes(self):
        self.assertEqual(mm.default_mix_name(["jn", "sh", "mz"]), "jn-sh-mz")
        self.assertEqual(mm.default_mix_name([" blah ", " bleh", "  "]), "blah-bleh")
        self.assertEqual(
            mm.default_mix_name(["jn", "sh"], inline_artists=[{"name": "MIZUKI", "short_name": "mz"}]),
            "jn-sh-mz",
        )
        self.assertEqual(mm.default_mix_name([]), "mix")

    def test_save_load_list_mixes(self):
        with patch.object(mm, "MIXES_DIR", self.mixes_dir):
            cfg = {"slug": "indie-dream", "name": "indie dream", "source_collections": ["jn", "sh"]}
            mm.save_mix(cfg)
            loaded = mm.load_mix("indie-dream")
            self.assertEqual(loaded["name"], "indie dream")
            listed = mm.list_mixes()
            self.assertEqual(len(listed), 1)

    def test_merge_interleaved_deduplicates_and_alternates(self):
        with patch.object(cm, "COLLECTIONS_DIR", self.cols_dir):
            merged, counts, missing = mm.merge_collection_tracks(["jn", "sh", "nonexistent"], order_mode="interleaved")
        self.assertEqual(missing, ["nonexistent"])
        self.assertEqual(counts, {"jn": 3, "sh": 2})
        self.assertEqual([t["id"] for t in merged], ["t_jn_1", "t_sh_1", "t_jn_2", "t_sh_2", "t_shared"])

    def test_merge_chronological_and_ignored(self):
        with patch.object(cm, "COLLECTIONS_DIR", self.cols_dir):
            merged, _, _ = mm.merge_collection_tracks(
                ["jn", "sh"],
                order_mode="chronological",
                ignored_track_ids=["t_shared"],
            )
        self.assertEqual([t["id"] for t in merged], ["t_jn_1", "t_sh_1", "t_jn_2", "t_sh_2"])

    def test_merge_grouped(self):
        with patch.object(cm, "COLLECTIONS_DIR", self.cols_dir):
            merged, _, _ = mm.merge_collection_tracks(["jn", "sh"], order_mode="grouped")
        self.assertEqual([t["id"] for t in merged], ["t_jn_1", "t_jn_2", "t_shared", "t_sh_1", "t_sh_2"])

    @patch("mixes_manager.subprocess.run")
    def test_suggest_similar_artists_parses_json(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout=json.dumps({
                "suggestions": [
                    {"name": "beabadoobee", "reason": "dreamy bedroom indie pop"},
                    {"name": "keshi", "reason": "melancholic lo-fi vocals"},
                ]
            })
        )
        with patch.object(cm, "COLLECTIONS_DIR", self.cols_dir):
            suggestions = mm.suggest_similar_artists_for_mix(["jn", "sh"])
        self.assertEqual(len(suggestions), 2)
        self.assertEqual(suggestions[0]["name"], "beabadoobee")

    def test_sync_mix_dry_run_does_not_touch_spotify(self):
        sp = MagicMock()
        cfg = {"slug": "indie", "name": "indie", "source_collections": ["jn", "sh"], "order_mode": "interleaved"}
        with patch.object(cm, "COLLECTIONS_DIR", self.cols_dir):
            ok = mm.sync_mix(sp, cfg, MagicMock(), MagicMock(), dry_run=True)
        self.assertTrue(ok)
        sp._post.assert_not_called()

    @patch("builtins.input", return_value="y")
    def test_sync_mix_creates_playlist_and_saves_state(self, mock_input):
        sp = MagicMock()
        sp._post.return_value = {
            "id": "pl_mix_1",
            "external_urls": {"spotify": "https://open.spotify.com/playlist/pl_mix_1"},
        }
        add_fn = MagicMock()
        git_fn = MagicMock()
        cfg = {"slug": "indie", "name": "indie", "target_playlist_id": None, "source_collections": ["jn", "sh"], "order_mode": "interleaved"}
        with patch.object(cm, "COLLECTIONS_DIR", self.cols_dir), patch.object(mm, "MIXES_DIR", self.mixes_dir):
            ok = mm.sync_mix(sp, cfg, MagicMock(), add_fn, git_prompt_fn=git_fn)
        self.assertTrue(ok)
        self.assertEqual(cfg["target_playlist_id"], "pl_mix_1")
        self.assertEqual(len(cfg["track_ids"]), 5)
        add_fn.assert_called_once()
        git_fn.assert_called_once()

    @patch("builtins.input", return_value="y")
    def test_sync_mix_handles_http_429_cleanly(self, mock_input):
        sp = MagicMock()
        sp._post.side_effect = SpotifyException(429, -1, "rate limit", headers={"Retry-After": "120"})
        cfg = {"slug": "indie", "name": "indie", "target_playlist_id": None, "source_collections": ["jn", "sh"], "order_mode": "interleaved"}
        with patch.object(cm, "COLLECTIONS_DIR", self.cols_dir):
            ok = mm.sync_mix(sp, cfg, MagicMock(), MagicMock())
        self.assertFalse(ok)

    @patch("builtins.input", return_value="y")
    @patch("mixes_manager.fetch_inline_artist_tracks")
    def test_sync_mix_combines_collections_and_inline_artists(self, mock_inline, mock_input):
        mock_inline.return_value = [
            {"id": "t_mz_1", "name": "Stay The Night", "artists": ["MIZUKI"], "release_date": "2024-05-01", "album_name": "Stay The Night"},
        ]
        sp = MagicMock()
        sp._post.return_value = {
            "id": "pl_jn_sh_mz",
            "external_urls": {"spotify": "https://open.spotify.com/playlist/pl_jn_sh_mz"},
        }
        add_fn = MagicMock()
        cfg = {
            "slug": "jn-sh-mz",
            "name": "jn-sh-mz",
            "target_playlist_id": None,
            "source_collections": ["jn", "sh"],
            "inline_artists": [{"id": "a_mz", "name": "MIZUKI", "short_name": "mz"}],
            "order_mode": "interleaved",
            "rules": {"include_appears_on": True, "use_ai_variant_filter": False},
        }
        with patch.object(cm, "COLLECTIONS_DIR", self.cols_dir), patch.object(mm, "MIXES_DIR", self.mixes_dir):
            ok = mm.sync_mix(sp, cfg, MagicMock(), add_fn)
        self.assertTrue(ok)
        self.assertEqual(cfg["target_playlist_id"], "pl_jn_sh_mz")
        self.assertIn("t_mz_1", cfg["track_ids"])
        # Interleaved: jn_1, sh_1, mz_1, jn_2, sh_2, shared
        self.assertEqual(cfg["track_ids"][:3], ["t_jn_1", "t_sh_1", "t_mz_1"])
        self.assertIn("combines: jn, sh, mz", sp._post.call_args.kwargs["payload"]["description"])


if __name__ == "__main__":
    unittest.main()
