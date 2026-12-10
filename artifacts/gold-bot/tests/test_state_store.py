import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src import state_store


class StateStoreTests(unittest.TestCase):
    def setUp(self):
        state_store.clear_cache_for_tests()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data_dir = Path(self.directory.name)

    def tearDown(self):
        state_store.clear_cache_for_tests()

    def test_file_backend_round_trips_json_atomically(self):
        path = self.data_dir / "trades.json"
        payload = {"trades": [{"id": "trade-1", "status": "open"}]}
        with patch.dict(os.environ, {"GOLD_BOT_STATE_BACKEND": "files"}):
            state_store.save_json(path, payload)
            self.assertEqual(state_store.load_json(path, {}), payload)
        self.assertFalse(path.with_name("trades.json.tmp").exists())

    def test_postgres_backend_bootstraps_legacy_file_then_uses_database(self):
        path = self.data_dir / "mode.json"
        legacy_payload = {"mode": "scalp", "timeframe": "M15"}
        path.write_text(json.dumps(legacy_payload), encoding="utf-8")
        rows = {}

        def read_row(key):
            return rows.get(key, state_store._MISSING)

        def insert_if_missing(key, payload):
            if key in rows:
                return False
            rows[key] = payload
            return True

        with (
            patch.object(state_store, "_DATA_DIR", self.data_dir),
            patch.object(state_store, "_read_database", side_effect=read_row),
            patch.object(
                state_store, "_insert_database_if_missing", side_effect=insert_if_missing
            ),
            patch.dict(
                os.environ,
                {
                    "GOLD_BOT_STATE_BACKEND": "postgres",
                    "DATABASE_URL": "postgresql://test.invalid/test",
                },
            ),
        ):
            self.assertEqual(state_store.load_json(path, {}), legacy_payload)
            key = "mode.json"
            self.assertEqual(rows[key], legacy_payload)
            rows[key] = {"mode": "intraday", "timeframe": "H1"}
            state_store.clear_cache_for_tests()
            self.assertEqual(state_store.load_json(path, {}), rows[key])

    def test_postgres_backend_updates_database_before_local_mirror(self):
        path = self.data_dir / "users.json"
        rows = {}

        def write_row(key, payload):
            rows[key] = payload

        with (
            patch.object(state_store, "_DATA_DIR", self.data_dir),
            patch.object(state_store, "_write_database", side_effect=write_row),
            patch.dict(
                os.environ,
                {
                    "GOLD_BOT_STATE_BACKEND": "postgres",
                    "DATABASE_URL": "postgresql://test.invalid/test",
                },
            ),
        ):
            payload = {"subscribers": [12345], "disabled": []}
            state_store.save_json(path, payload)
            self.assertEqual(rows["users.json"], payload)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), payload)

    def test_postgres_write_failure_does_not_claim_success_or_replace_local_state(self):
        path = self.data_dir / "trades.json"
        original = {"trades": [{"id": "existing", "status": "open"}]}
        path.write_text(json.dumps(original), encoding="utf-8")
        with (
            patch.object(
                state_store,
                "_write_database",
                side_effect=state_store.StateStoreError("database unavailable"),
            ),
            patch.dict(
                os.environ,
                {
                    "GOLD_BOT_STATE_BACKEND": "postgres",
                    "DATABASE_URL": "postgresql://test.invalid/test",
                },
            ),
        ):
            with self.assertRaises(state_store.StateStoreError):
                state_store.save_json(path, {"trades": []})
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), original)

    def test_postgres_backend_refuses_paths_outside_data_directory(self):
        path = self.data_dir / "outside.json"
        with (
            patch.object(state_store, "_DATA_DIR", self.data_dir / "bot-data"),
            patch.dict(
                os.environ,
                {
                    "GOLD_BOT_STATE_BACKEND": "postgres",
                    "DATABASE_URL": "postgresql://test.invalid/test",
                },
            ),
        ):
            with self.assertRaises(state_store.StateStoreError):
                state_store.load_json(path, {})


if __name__ == "__main__":
    unittest.main()
