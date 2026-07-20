"""Marketing Radar — tests for /api/settings (Phase 5 bug-fix surface).

httpx isn't installed in the system Python, so this test exercises the
underlying helpers directly instead of using fastapi.testclient.TestClient.
The HTTP-layer behaviour (status codes, admin gating, masking in JSON) is
covered by a manual smoke test that hits the live uvicorn instance on :8800.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from app.main import (
    SETTINGS_KEY_ALLOWLIST,
    app,
    _atomic_write_settings,
    _read_settings_file,
)
from app.services.telegram_runtime import LIVE_PUSH_SETTINGS_KEY
from app.services.telegram_credentials import (
    SETTINGS_KEY,
    SETTINGS_PATH as _TG_SETTINGS_PATH,
    read_token,
)


class SettingsHelpersTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_settings = Path(self._tmp.name) / "data" / "settings.json"
        # _atomic_write_settings references the module-level alias
        # `_TG_SETTINGS_PATH` imported into app.main, so patch THAT name —
        # patching telegram_credentials.SETTINGS_PATH after import doesn't
        # rebind the alias.
        self._patch_main = patch("app.main._TG_SETTINGS_PATH", self.tmp_settings)
        self._patch_creds = patch(
            "app.services.telegram_credentials.SETTINGS_PATH", self.tmp_settings
        )
        self._patch_main.start()
        self._patch_creds.start()

    def tearDown(self):
        self._patch_main.stop()
        self._patch_creds.stop()
        self._tmp.cleanup()

    def test_read_missing_returns_empty(self):
        self.assertEqual(_read_settings_file(), {})

    def test_read_invalid_json_returns_empty(self):
        self.tmp_settings.parent.mkdir(parents=True, exist_ok=True)
        self.tmp_settings.write_text("{not valid json", encoding="utf-8")
        self.assertEqual(_read_settings_file(), {})

    def test_read_existing_dict(self):
        self.tmp_settings.parent.mkdir(parents=True, exist_ok=True)
        self.tmp_settings.write_text(
            json.dumps({"telegram_radar_bot_token": "1234567890:abc"}),
            encoding="utf-8",
        )
        out = _read_settings_file()
        self.assertEqual(out.get("telegram_radar_bot_token"), "1234567890:abc")

    def test_atomic_write_creates_dir_and_file(self):
        self.assertFalse(self.tmp_settings.exists())
        _atomic_write_settings({SETTINGS_KEY: "9999999999:written"})
        self.assertTrue(self.tmp_settings.exists())
        data = json.loads(self.tmp_settings.read_text(encoding="utf-8"))
        self.assertEqual(data.get(SETTINGS_KEY), "9999999999:written")

    def test_atomic_write_preserves_existing(self):
        self.tmp_settings.parent.mkdir(parents=True, exist_ok=True)
        self.tmp_settings.write_text(
            json.dumps({SETTINGS_KEY: "1111111111:original", "extra": "keep"}),
            encoding="utf-8",
        )
        _atomic_write_settings({SETTINGS_KEY: "2222222222:replaced"})
        data = json.loads(self.tmp_settings.read_text(encoding="utf-8"))
        self.assertEqual(data.get(SETTINGS_KEY), "2222222222:replaced")
        self.assertNotIn("extra", data)

    def test_credentials_layer_picks_up_written_value(self):
        _atomic_write_settings({SETTINGS_KEY: "5555555555:via_atomic_write"})
        self.assertEqual(read_token(), "5555555555:via_atomic_write")

    def test_credentials_layer_returns_none_when_empty(self):
        _atomic_write_settings({})
        self.assertIsNone(read_token())


class SettingsAllowlistTests(unittest.TestCase):
    def test_contains_radar_token_and_live_switch(self):
        self.assertIn(SETTINGS_KEY, SETTINGS_KEY_ALLOWLIST)
        self.assertIn(LIVE_PUSH_SETTINGS_KEY, SETTINGS_KEY_ALLOWLIST)

    def test_does_not_contain_ouroboros_telegram_bridge_keys(self):
        forbidden_substrings = ("telegram_bridge", "telegram-bridge")
        for key in SETTINGS_KEY_ALLOWLIST.keys():
            for forbidden in forbidden_substrings:
                self.assertNotIn(
                    forbidden, key.lower(),
                    f"key {key!r} looks like an Ouroboros telegram-bridge key",
                )

    def test_descriptions_are_nonempty_strings(self):
        for k, desc in SETTINGS_KEY_ALLOWLIST.items():
            self.assertIsInstance(desc, str)
            self.assertGreater(len(desc), 10)


class SettingsRouteRegistrationTests(unittest.TestCase):
    def _find_route(self, path: str, method: str):
        for route in app.routes:
            if getattr(route, "path", None) != path:
                continue
            methods = getattr(route, "methods", None) or set()
            if method.upper() in methods:
                return route
        return None

    def test_api_settings_get_registered(self):
        self.assertIsNotNone(self._find_route("/api/settings", "GET"))

    def test_api_settings_post_registered(self):
        self.assertIsNotNone(self._find_route("/api/settings", "POST"))

    def test_settings_page_registered(self):
        self.assertIsNotNone(self._find_route("/settings", "GET"))

    def test_no_duplicate_routes(self):
        seen: dict = {}
        for route in app.routes:
            path = getattr(route, "path", None)
            for method in (getattr(route, "methods", None) or set()):
                if method in {"HEAD", "OPTIONS"}:
                    continue
                key = (method, path)
                self.assertNotIn(key, seen, f"Duplicate route: {key}")
                seen[key] = getattr(route, "name", "")


if __name__ == "__main__":
    unittest.main()
