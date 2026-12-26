import json
import os
import re
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import spotify_sorter as ss


class TestHelperFunctions(unittest.TestCase):
    def test_extract_playlist_id_url_with_query(self):
        url = "https://open.spotify.com/playlist/3UMQkzcqrNWPntYPFhuMFb?si=abc123"
        self.assertEqual(ss.extract_playlist_id(url), "3UMQkzcqrNWPntYPFhuMFb")

    def test_extract_playlist_id_uri(self):
        uri = "spotify:playlist:37i9dQZF1DXcBWIGmq5BmE"
        self.assertEqual(ss.extract_playlist_id(uri), "37i9dQZF1DXcBWIGmq5BmE")

    def test_extract_playlist_id_raw(self):
        self.assertEqual(ss.extract_playlist_id("  abc123  "), "abc123")

    def test_extract_json_content_fenced(self):
        raw = '```json\n{"playlists": []}\n```'
        self.assertEqual(ss.extract_json_content(raw), '{"playlists": []}')

    def test_extract_json_content_with_surrounding_text(self):
        raw = 'Here is the result:\n{"playlists": [{"name": "pop"}]}\nDone.'
        self.assertEqual(ss.extract_json_content(raw), '{"playlists": [{"name": "pop"}]}')

    def test_extract_json_content_empty(self):
        self.assertIsNone(ss.extract_json_content(""))
        self.assertIsNone(ss.extract_json_content(None))

    def test_update_description_timestamp_adds_and_lowercases(self):
        result = ss.update_description_timestamp("[AI Sorted] Chill Vibes")
        self.assertTrue(result.startswith("[ai sorted] chill vibes (last sorted: "))
        self.assertRegex(result, r"\(last sorted: \d{4}-\d{2}-\d{2} \d{2}:\d{2}\)$")

    def test_update_description_timestamp_replaces_existing(self):
        desc = "[ai sorted] chill vibes (Last sorted: 2025-01-01 00:00)"
        result = ss.update_description_timestamp(desc)
        self.assertEqual(len(re.findall(r"last sorted:", result)), 1)
        self.assertNotIn("2025-01-01 00:00", result)

    def test_update_description_timestamp_empty_default(self):
        result = ss.update_description_timestamp("")
        self.assertTrue(result.startswith("[ai sorted] (last sorted: "))


class TestParseProposedPlaylists(unittest.TestCase):
    def setUp(self):
        self.tracks = [
            {"id": "track_aaa_111", "name": "Song A", "artists": ["Artist A"], "uri": "spotify:track:track_aaa_111"},
            {"id": "track_bbb_222", "name": "Song B", "artists": ["Artist B"], "uri": "spotify:track:track_bbb_222"},
            {"id": "track_ccc_333", "name": "Song C", "artists": ["Artist C"], "uri": "spotify:track:track_ccc_333"},
        ]

    def test_resolves_direct_index_and_partial_ids(self):
        raw_output = json.dumps({
            "playlists": [
                {
                    "name": "Chill Pop",
                    "description": "Mellow tunes",
                    "track_ids": ["track_aaa_111", "1", "ccc_333"],
                }
            ]
        })
        parsed = ss.parse_proposed_playlists(raw_output, self.tracks)
        self.assertEqual(len(parsed), 1)
        pl = parsed[0]
        self.assertEqual(pl["name"], "chill-pop")
        self.assertEqual(pl["description"], "[ai sorted] mellow tunes")
        self.assertEqual([t["id"] for t in pl["tracks"]], ["track_aaa_111", "track_bbb_222", "track_ccc_333"])

    def test_invalid_json_returns_none(self):
        self.assertIsNone(ss.parse_proposed_playlists("not json at all", self.tracks))


class TestStatePersistence(unittest.TestCase):
    def test_save_load_and_list_states(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(ss, "STATES_DIR", tmpdir):
                created = [{"name": "chill-pop", "id": "pl_1", "description": "[ai sorted]", "track_ids": ["t1"]}]
                ss.save_sorting_state("src_123", "My Playlist", created)

                loaded = ss.load_sorting_state("src_123")
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded["input_playlist_id"], "src_123")
                self.assertEqual(loaded["input_playlist_name"], "My Playlist")
                self.assertEqual(len(loaded["created_playlists"]), 1)

                listed = ss.list_previously_sorted_playlists()
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0]["id"], "src_123")
                self.assertEqual(listed[0]["sub_playlists_count"], 1)


class TestCompleteResortSafety(unittest.TestCase):
    def setUp(self):
        self.sp = MagicMock()
        self.tracks = [
            {"id": "t1", "name": "Song 1", "artists": ["A1"], "uri": "spotify:track:t1"},
        ]
        self.existing_state = {
            "input_playlist_id": "src_1",
            "input_playlist_name": "unsorted",
            "created_playlists": [
                {"name": "old-pop", "id": "old_pl_1", "description": "[ai sorted]", "track_ids": ["t1"]},
            ],
        }
        self.ai_json = json.dumps({
            "playlists": [
                {"name": "new-pop", "description": "[ai sorted] fresh pop", "track_ids": ["t1"]}
            ]
        })

    @patch.object(ss, "prompt_git_commit_and_push")
    @patch.object(ss, "save_sorting_state")
    @patch.object(ss, "delete_created_playlists")
    @patch.object(ss, "create_spotify_playlists")
    @patch.object(ss, "query_ai_for_sorting", return_value=None)
    @patch.object(ss, "load_sorting_state")
    def test_ai_failure_does_not_delete_existing_playlists(
        self, mock_load, mock_ai, mock_create, mock_delete, mock_save, mock_git
    ):
        mock_load.return_value = self.existing_state
        result = ss.perform_complete_resort(self.sp, "src_1", "unsorted", self.tracks, args_query="by vibe")

        self.assertFalse(result)
        mock_delete.assert_not_called()
        mock_create.assert_not_called()
        mock_save.assert_not_called()
        mock_git.assert_not_called()

    @patch("builtins.input", return_value="n")
    @patch.object(ss, "prompt_git_commit_and_push")
    @patch.object(ss, "save_sorting_state")
    @patch.object(ss, "delete_created_playlists")
    @patch.object(ss, "create_spotify_playlists")
    @patch.object(ss, "query_ai_for_sorting")
    @patch.object(ss, "load_sorting_state")
    def test_user_cancel_does_not_delete_existing_playlists(
        self, mock_load, mock_ai, mock_create, mock_delete, mock_save, mock_git, mock_input
    ):
        mock_load.return_value = self.existing_state
        mock_ai.return_value = self.ai_json
        result = ss.perform_complete_resort(self.sp, "src_1", "unsorted", self.tracks, args_query="by vibe")

        self.assertFalse(result)
        mock_delete.assert_not_called()
        mock_create.assert_not_called()
        mock_save.assert_not_called()
        mock_git.assert_not_called()

    @patch("builtins.input", return_value="y")
    @patch.object(ss, "prompt_git_commit_and_push")
    @patch.object(ss, "save_sorting_state")
    @patch.object(ss, "delete_created_playlists")
    @patch.object(ss, "create_spotify_playlists", return_value=[])
    @patch.object(ss, "query_ai_for_sorting")
    @patch.object(ss, "load_sorting_state")
    def test_creation_failure_does_not_delete_existing_playlists(
        self, mock_load, mock_ai, mock_create, mock_delete, mock_save, mock_git, mock_input
    ):
        mock_load.return_value = self.existing_state
        mock_ai.return_value = self.ai_json
        result = ss.perform_complete_resort(self.sp, "src_1", "unsorted", self.tracks, args_query="by vibe")

        self.assertFalse(result)
        mock_create.assert_called_once()
        mock_delete.assert_not_called()
        mock_save.assert_not_called()
        mock_git.assert_not_called()

    @patch("builtins.input", return_value="y")
    @patch.object(ss, "prompt_git_commit_and_push")
    @patch.object(ss, "save_sorting_state")
    @patch.object(ss, "query_ai_for_sorting")
    @patch.object(ss, "load_sorting_state")
    def test_creates_new_before_deleting_old(self, mock_load, mock_ai, mock_save, mock_git, mock_input):
        mock_load.return_value = self.existing_state
        mock_ai.return_value = self.ai_json
        call_order = []

        def fake_create(sp, proposed):
            call_order.append("create")
            return [{"name": "new-pop", "id": "new_pl_1", "description": "[ai sorted] fresh pop", "track_ids": ["t1"]}]

        def fake_delete(sp, old_pls):
            call_order.append("delete")

        with patch.object(ss, "create_spotify_playlists", side_effect=fake_create), \
             patch.object(ss, "delete_created_playlists", side_effect=fake_delete):
            result = ss.perform_complete_resort(self.sp, "src_1", "unsorted", self.tracks, args_query="by vibe")

        self.assertTrue(result)
        self.assertEqual(call_order, ["create", "delete"])
        mock_save.assert_called_once()
        mock_git.assert_called_once_with("src_1", "unsorted")

    def test_delete_created_playlists_calls_followers_endpoint(self):
        sp = MagicMock()
        playlists = [
            {"id": "pl_1", "name": "pop"},
            {"id": "pl_2", "name": "rock"},
        ]
        ss.delete_created_playlists(sp, playlists)
        self.assertEqual(sp._delete.call_count, 2)
        sp._delete.assert_any_call("playlists/pl_1/followers")
        sp._delete.assert_any_call("playlists/pl_2/followers")


if __name__ == "__main__":
    unittest.main()
