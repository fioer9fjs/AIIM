"""
Integration Tests for Supabase Synchronization (scripts/migrate_json_to_supabase.py)
Following the strict Arrange - Act - Assert (AAA) pattern with mocked HTTP calls.
100% self-contained: 0 external network requests, 0 API tokens required.
"""

import unittest
from unittest.mock import patch, MagicMock
import os
import json
import io

from scripts.migrate_json_to_supabase import (
    sync_supabase_records,
    post_to_supabase_table,
    get_supabase_credentials,
)


class TestSupabaseRecordSync(unittest.TestCase):
    """
    Integration Tests for Supabase sync operations using the AAA pattern.
    """

    @patch("scripts.migrate_json_to_supabase.post_to_supabase_table")
    @patch("urllib.request.urlopen")
    def test_sync_skips_cleanly_on_empty_records(self, mock_urlopen, mock_post):
        """
        Ensures sync_supabase_records returns False and avoids HTTP endpoints
        when provided with an empty record list.
        """
        # --- ARRANGE ---
        url = "https://mock-supabase.co"
        secret_key = "sb_secret_mock_test_key"
        table_name = "edges"
        empty_records = []
        primary_key = "edge_id"

        # --- ACT ---
        result = sync_supabase_records(url, secret_key, table_name, empty_records, primary_key)

        # --- ASSERT ---
        self.assertFalse(result, "Sync must return False for empty record payloads.")
        mock_post.assert_not_called()
        mock_urlopen.assert_not_called()

    @patch("scripts.migrate_json_to_supabase.post_to_supabase_table")
    def test_sync_aborts_without_valid_credentials(self, mock_post):
        """
        Ensures missing credentials halt the sync process immediately.
        """
        # --- ARRANGE ---
        empty_url = ""
        empty_key = ""
        records = [{"incident_id": "INC-20260913-001"}]

        # --- ACT ---
        result = sync_supabase_records(empty_url, empty_key, "incidents", records, "incident_id")

        # --- ASSERT ---
        self.assertFalse(result, "Sync must halt immediately when credentials are empty.")
        mock_post.assert_not_called()

    @patch("urllib.request.urlopen")
    def test_post_to_supabase_table_success(self, mock_urlopen):
        """
        Tests successful POST payload submission to Supabase REST API endpoint.
        """
        # --- ARRANGE ---
        url = "https://mock-supabase.co"
        key = "sb_secret_valid_key_123"
        records = [{"edge_id": "EDGE-001", "source_id": "INC-1", "target_id": "INC-2"}]

        mock_resp = MagicMock()
        mock_resp.status = 201
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        # --- ACT ---
        success = post_to_supabase_table(url, key, "edges", records, "edge_id")

        # --- ASSERT ---
        self.assertTrue(success)
        mock_urlopen.assert_called_once()
        called_req = mock_urlopen.call_args[0][0]
        self.assertEqual(called_req.get_full_url(), "https://mock-supabase.co/rest/v1/edges")
        self.assertEqual(called_req.get_header("Apikey"), key)
        self.assertEqual(called_req.get_header("Authorization"), f"Bearer {key}")

    @patch("scripts.migrate_json_to_supabase.load_env_file")
    def test_get_supabase_credentials_rejects_legacy_jwt_anon_key(self, _):
        """
        ARCHITECTURAL INVARIANT 2 & RULE 3:
        Rejects legacy JWT format keys (e.g., 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...')
        and mandates modern 'sb_secret_' tokens.
        """
        # --- ARRANGE ---
        env_dict = {
            "SUPABASE_URL": "https://xyz.supabase.co",
            "SUPABASE_SECRET_KEY": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.legacy_token_sample"
        }

        with patch.dict(os.environ, env_dict, clear=True):
            # --- ACT ---
            url, key = get_supabase_credentials()

            # --- ASSERT ---
            self.assertEqual(url, "https://xyz.supabase.co")
            self.assertEqual(key, "", "Legacy JWT keys must be rejected and return an empty key.")

    @patch("scripts.migrate_json_to_supabase.load_env_file")
    def test_get_supabase_credentials_accepts_valid_modern_key(self, _):
        """
        Accepts modern sb_secret_ service credentials.
        """
        # --- ARRANGE ---
        env_dict = {
            "SUPABASE_URL": "https://xyz.supabase.co",
            "SUPABASE_SECRET_KEY": "sb_secret_prod_valid_token_789"
        }

        with patch.dict(os.environ, env_dict, clear=True):
            # --- ACT ---
            url, key = get_supabase_credentials()

            # --- ASSERT ---
            self.assertEqual(url, "https://xyz.supabase.co")
            self.assertEqual(key, "sb_secret_prod_valid_token_789")

    @patch("scripts.migrate_json_to_supabase.urllib.request.urlopen")
    def test_post_to_supabase_table_chunks_250_records_with_timeout(self, mock_urlopen):
        records = [{"incident_id": f"INC-20261001-{i:03d}"} for i in range(250)]
        mock_resp = MagicMock()
        mock_resp.status = 201
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        ok = post_to_supabase_table(
            "https://xyz.supabase.co",
            "sb_secret_test",
            "incidents",
            records,
            "incident_id",
        )

        self.assertTrue(ok)
        self.assertEqual(mock_urlopen.call_count, 3)
        chunk_sizes = []
        for call in mock_urlopen.call_args_list:
            req_obj = call.args[0]
            self.assertEqual(call.kwargs.get("timeout"), 30)
            chunk_sizes.append(len(json.loads(req_obj.data.decode("utf-8"))))
        self.assertEqual(chunk_sizes, [100, 100, 50])

    @patch("scripts.migrate_json_to_supabase.urllib.request.urlopen")
    def test_post_to_supabase_table_aborts_when_second_chunk_fails(self, mock_urlopen):
        import urllib.error

        records = [{"incident_id": f"INC-20261001-{i:03d}"} for i in range(250)]
        ok_resp = MagicMock()
        ok_resp.status = 201
        ok_cm = MagicMock()
        ok_cm.__enter__.return_value = ok_resp

        http_500 = urllib.error.HTTPError(
            "https://xyz.supabase.co/rest/v1/incidents",
            500,
            "Internal Server Error",
            hdrs=None,
            fp=io.BytesIO(b"server overloaded"),
        )
        mock_urlopen.side_effect = [ok_cm, http_500]

        ok = post_to_supabase_table(
            "https://xyz.supabase.co",
            "sb_secret_test",
            "incidents",
            records,
            "incident_id",
        )

        self.assertFalse(ok)
        # Chunk 3 must not be sent after chunk 2 failed.
        self.assertEqual(mock_urlopen.call_count, 2)

    @patch("scripts.migrate_json_to_supabase.urllib.request.urlopen")
    @patch("scripts.migrate_json_to_supabase.post_to_supabase_table", return_value=True)
    def test_sync_supabase_records_paginates_remote_ids_and_batch_deletes_obsolete(
        self, _mock_post, mock_urlopen
    ):
        local_records = [{"incident_id": f"INC-20261001-{i:04d}"} for i in range(1190)]
        remote_page_1 = [{"incident_id": f"INC-20261001-{i:04d}"} for i in range(1000)]
        # Includes 60 obsolete IDs (1190..1249) beyond local_records (0..1189).
        remote_page_2 = [{"incident_id": f"INC-20261001-{i:04d}"} for i in range(1000, 1250)]

        requests_seen = []

        def fake_urlopen(req, timeout=None):
            requests_seen.append((req.get_method(), req.full_url, dict(req.header_items()), timeout))
            cm = MagicMock()
            resp = MagicMock()
            if req.get_method() == "GET":
                range_hdr = req.headers.get("Range")
                resp.status = 206 if range_hdr == "0-999" else 200
                payload = remote_page_1 if range_hdr == "0-999" else remote_page_2
                resp.read.return_value = json.dumps(payload).encode("utf-8")
            else:
                resp.status = 204
                resp.read.return_value = b""
            cm.__enter__.return_value = resp
            return cm

        mock_urlopen.side_effect = fake_urlopen

        ok = sync_supabase_records(
            "https://xyz.supabase.co",
            "sb_secret_test",
            "incidents",
            local_records,
            "incident_id",
        )

        self.assertTrue(ok)
        get_calls = [r for r in requests_seen if r[0] == "GET"]
        del_calls = [r for r in requests_seen if r[0] == "DELETE"]
        self.assertEqual(len(get_calls), 2)
        self.assertEqual(get_calls[0][2].get("Range"), "0-999")
        self.assertEqual(get_calls[1][2].get("Range"), "1000-1999")
        self.assertTrue(all(r[3] == 30 for r in requests_seen))

        # 60 obsolete IDs deleted in 2 chunks of 50 and 10 via in.(...)
        self.assertEqual(len(del_calls), 2)
        self.assertIn("incident_id=in.(", del_calls[0][1])
        self.assertIn("incident_id=in.(", del_calls[1][1])

    @patch("scripts.migrate_json_to_supabase.urllib.request.urlopen")
    @patch("scripts.migrate_json_to_supabase.post_to_supabase_table", return_value=True)
    def test_sync_supabase_records_aborts_mass_delete_without_override(
        self, _mock_post, mock_urlopen
    ):
        # 1 local record vs 200 remote records -> 199 obsolete (> max(50, 25% of 200 = 50))
        local_records = [{"incident_id": "INC-20261001-0000"}]
        remote_rows = [{"incident_id": f"INC-20261001-{i:04d}"} for i in range(200)]

        methods_called = []

        def fake_urlopen(req, timeout=None):
            methods_called.append(req.get_method())
            cm = MagicMock()
            resp = MagicMock()
            resp.status = 200
            resp.read.return_value = json.dumps(remote_rows).encode("utf-8")
            cm.__enter__.return_value = resp
            return cm

        mock_urlopen.side_effect = fake_urlopen

        ok = sync_supabase_records(
            "https://xyz.supabase.co",
            "sb_secret_test",
            "incidents",
            local_records,
            "incident_id",
        )
        self.assertFalse(ok)
        self.assertEqual(methods_called, ["GET"])

        # With explicit allow_bulk_delete=True, DELETE proceeds
        methods_called.clear()
        ok_override = sync_supabase_records(
            "https://xyz.supabase.co",
            "sb_secret_test",
            "incidents",
            local_records,
            "incident_id",
            allow_bulk_delete=True,
        )
        self.assertTrue(ok_override)
        self.assertIn("DELETE", methods_called)

    def test_quote_postgrest_in_value_escapes_special_delimiters(self):
        from scripts.migrate_json_to_supabase import _quote_postgrest_in_value

        self.assertEqual(_quote_postgrest_in_value("INC-20261001-001"), "INC-20261001-001")
        quoted = _quote_postgrest_in_value('INC,bad)id"1')
        self.assertTrue(quoted.startswith("%22") and quoted.endswith("%22"))
        self.assertNotIn(",", quoted)
        self.assertNotIn(")", quoted)


if __name__ == "__main__":
    unittest.main()
