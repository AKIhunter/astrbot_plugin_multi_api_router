import json
import unittest
from pathlib import Path
from unittest import mock

import main as router

ROOT = Path(router.__file__).parent


class UpstreamLimitTests(unittest.TestCase):
    def test_backend_schema_and_page_agree_on_50(self):
        self.assertEqual(router.MAX_UPSTREAMS, 50)
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8-sig"))
        for slot in range(1, 51):
            self.assertIn(f"upstream_{slot}", schema)
        self.assertNotIn("upstream_51", schema)
        self.assertEqual(
            schema["upstream_50"]["items"]["name"]["default"],
            "Backup API 49",
        )
        self.assertEqual(
            schema["upstream_50"]["items"]["priority"]["default"],
            500,
        )
        app_js = (ROOT / "views" / "upstreams" / "app.js").read_text(encoding="utf-8")
        self.assertIn("const MAX_UPSTREAMS = 50;", app_js)

    def test_render_slots_and_pinned_slot_accept_50(self):
        plugin = object.__new__(router.MultiApiRouterPlugin)
        plugin.config = {"upstream_1": {}, "upstream_50": {}}
        self.assertEqual(plugin._render_slots(), list(range(1, 51)))
        self.assertEqual(
            router.MultiApiRouterProvider._detect_pinned_slot({"upstream_slot": 50}),
            50,
        )
        self.assertEqual(
            router.MultiApiRouterProvider._detect_pinned_slot({"upstream_slot": 51}),
            0,
        )
        self.assertEqual(
            router.MultiApiRouterProvider._detect_pinned_slot(
                {"id": "multi_api_router:upstream_50"}
            ),
            50,
        )


class UpstreamLimitAutoCheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_check_includes_slot_50(self):
        plugin = object.__new__(router.MultiApiRouterPlugin)
        plugin.config = {
            "upstream_50": {
                "enabled": True,
                "api_type": "chat",
                "name": "api-50",
                "api_base": "https://example.invalid/v1",
                "api_key": "test-key",
                "model": "model-50",
            }
        }
        plugin._health_inflight = set()
        plugin._check_upstream_slot = mock.AsyncMock(return_value={"ok": True})
        with mock.patch.object(router, "logger", mock.Mock()):
            await router.MultiApiRouterPlugin._run_auto_check_once(plugin)
        plugin._check_upstream_slot.assert_awaited_once_with(50, liveness=True)


if __name__ == "__main__":
    unittest.main()
