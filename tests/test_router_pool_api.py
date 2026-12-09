"""公共池 Web API 的离线测试：不改真实配置、不访问网络。"""

import asyncio
import json
import tempfile
import types
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock, patch

import main as router_module
import router_pool


def legacy_config():
    return {
        "enabled": True,
        "provider_id": "multi_api_router",
        "request_timeout_seconds": 45,
        "route_timeout_seconds": 100,
        "max_attempts": 4,
        "upstream_retry_count": 1,
        "retry_interval_seconds": 1.0,
        "max_input_chars": 962144,
        "max_output_tokens": 2048,
        "upstream_1": {
            "enabled": True, "api_type": "chat", "name": "alias-1",
            "api_base": "https://example.invalid/v1",
            "api_key": "sk-test-fixture-1", "model": "model-1",
            "priority": 10, "supports_tools": True,
        },
    }


class PoolApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp)
        self.config = legacy_config()
        self.model, _ = router_pool.migrate_legacy_config(self.config)
        plugin = object.__new__(router_module.MultiApiRouterPlugin)
        plugin.config = deepcopy(self.config)
        plugin.router_model = self.model
        plugin._migration_report = {}
        plugin._model_persist_enabled = True
        plugin._router_data_dir = self.root
        plugin.router = types.SimpleNamespace(
            _bounded_int=router_module.MultiApiRouterProvider._bounded_int
        )
        plugin._install_router_providers = AsyncMock()
        self.plugin = plugin
        self.enterContext(patch.object(
            router_module, "json_response", side_effect=lambda data: {"ok": data}
        ))
        self.enterContext(patch.object(
            router_module, "error_response",
            side_effect=lambda message, status_code=400: {
                "error": message, "status": status_code,
            },
        ))

    async def call(self, method, payload):
        with patch.object(
            router_module.request, "json", new=AsyncMock(return_value=payload)
        ):
            return await method()

    async def test_prepare_router_model_writes_backup_and_model(self):
        plugin = object.__new__(router_module.MultiApiRouterPlugin)
        plugin.config = deepcopy(self.config)
        plugin._router_data_dir = self.root
        plugin._model_persist_enabled = True
        plugin.router_model = router_pool.empty_model()
        plugin._migration_report = {}
        plugin._prepare_router_model()
        self.assertTrue((self.root / "router_model.json").exists())
        backups = list((self.root / "backups").glob("legacy_config_backup_*.json"))
        self.assertEqual(len(backups), 1)
        model = router_pool.load_model(self.root)
        self.assertEqual(model["default_group_id"], "group_1")
        self.assertEqual(
            [member["api_id"] for member in router_pool.default_group(model)["members"]],
            ["api_upstream_1"],
        )

    async def test_pool_view_does_not_expose_key_values(self):
        response = await self.plugin.api_pool()
        data = response["ok"]
        self.assertEqual(data["stats"]["node_count"], 1)
        self.assertEqual(data["groups"][0]["id"], "group_1")
        node = data["nodes"][0]
        self.assertTrue(node["api_key_present"])
        self.assertNotIn("sk-test-fixture-1", json.dumps(data, ensure_ascii=False))
        self.assertNotIn("api_key", node)

    async def test_new_api_is_public_only_by_default(self):
        commit = AsyncMock()
        self.plugin._commit_upstream_config = commit
        response = await self.call(self.plugin.api_pool_node_save, {
            "name": "新 API",
            "api_type": "chat",
            "api_base": "https://example.invalid/new",
            "api_key": "sk-test-fixture-new",
            "model": "model-new",
            "supports_tools": True,
        })
        self.assertIn("ok", response)
        candidate, delete_slots = commit.await_args.args
        self.assertEqual(delete_slots, set())
        self.assertFalse(candidate["upstream_2"]["enabled"])

    async def test_group_save_creates_number_and_members(self):
        response = await self.call(self.plugin.api_pool_group_save, {
            "name": "群聊主链",
            "type": "standard",
            "members": [{"api_id": "api_upstream_1", "order": 10, "enabled": True}],
            "policy": router_pool.new_group_policy(),
        })
        data = response["ok"]
        created = next(group for group in data["groups"] if group["name"] == "群聊主链")
        self.assertEqual(created["number"], 2)
        self.assertEqual(created["members"][0]["api_id"], "api_upstream_1")
        saved = json.loads((self.root / "router_model.json").read_text(encoding="utf-8"))
        self.assertEqual(len(saved["groups"]), 2)

    async def test_time_slot_group_saves_default_schedule_and_timezone(self):
        response = await self.call(self.plugin.api_pool_group_save, {
            "name": "白天夜间",
            "type": "time_slot",
            "default_api_id": "api_upstream_1",
            "timezone_mode": "offset",
            "timezone_offset_minutes": 480,
            "schedule": [{
                "api_id": "api_upstream_1",
                "start": "08:00",
                "end": "20:00",
                "days": [],
                "enabled": True,
            }],
            "policy": {"per_try_timeout_seconds": 30, "total_budget_seconds": 90},
        })
        data = response["ok"]
        created = next(group for group in data["groups"] if group["name"] == "白天夜间")
        self.assertEqual(created["type"], "time_slot")
        self.assertEqual(created["default_api_id"], "api_upstream_1")
        self.assertEqual(created["timezone_mode"], "offset")
        self.assertEqual(created["timezone_offset_minutes"], 480)
        self.assertIn("UTC+08:00", created["timezone_label"])
        self.assertEqual(created["schedule"][0]["start"], "08:00")
        self.assertFalse(created["schedule_pending"])
        self.assertEqual(created["policy"]["per_try_timeout_seconds"], 30)

    async def test_time_slot_group_without_default_is_rejected(self):
        response = await self.call(self.plugin.api_pool_group_save, {
            "name": "没有默认",
            "type": "time_slot",
            "schedule": [{
                "api_id": "api_upstream_1",
                "start": "08:00",
                "end": "20:00",
                "days": [],
                "enabled": True,
            }],
        })
        self.assertEqual(response["status"], 400)
        self.assertIn("默认 API", response["error"])

    async def test_default_group_delete_is_rejected(self):
        response = await self.call(
            self.plugin.api_pool_group_delete, {"group_id": "group_1"}
        )
        self.assertEqual(response["status"], 400)
        self.assertIn("禁止删除", response["error"])

    async def test_node_test_uses_legacy_slot(self):
        checked = AsyncMock(return_value={"ok": True, "latency_ms": 12})
        self.plugin._check_upstream_slot = checked
        response = await self.call(
            self.plugin.api_pool_node_test, {"id": "api_upstream_1"}
        )
        self.assertEqual(response["ok"]["node_id"], "api_upstream_1")
        self.assertTrue(response["ok"]["result"]["ok"])
        checked.assert_awaited_once_with(1)

    async def test_node_test_rejects_unknown_node(self):
        response = await self.call(
            self.plugin.api_pool_node_test, {"id": "api_missing"}
        )
        self.assertEqual(response["status"], 404)

    async def test_list_models_uses_saved_key_from_node(self):
        self.plugin._model_list_semaphore = asyncio.Semaphore(1)
        fetch = AsyncMock(return_value=(["model-a"], False))
        self.plugin._fetch_visible_models = fetch
        response = await self.call(self.plugin.api_list_models, {
            "api_base": "https://example.invalid/v1",
            "api_key": "",
            "node_id": "api_upstream_1",
        })
        self.assertEqual(response["ok"]["models"], ["model-a"])
        self.assertEqual(fetch.await_args.args[1], "sk-test-fixture-1")

    async def test_list_models_rejects_unknown_node(self):
        response = await self.call(self.plugin.api_list_models, {
            "api_base": "https://example.invalid/v1",
            "node_id": "api_missing",
        })
        self.assertEqual(response["status"], 400)
        self.assertIn("不存在", response["error"])

    async def test_public_view_preference_roundtrip(self):
        response = await self.call(
            self.plugin.api_pool_preference, {"public_view": "list"}
        )
        self.assertEqual(response["ok"]["preferences"]["public_view"], "list")
        self.assertTrue((self.root / "ui_preferences.json").exists())
        view = await self.plugin.api_pool()
        self.assertEqual(view["ok"]["preferences"]["public_view"], "list")
        bad = await self.call(
            self.plugin.api_pool_preference, {"public_view": "grid"}
        )
        self.assertEqual(bad["status"], 400)

    async def test_global_hard_cap_save(self):
        commit = AsyncMock()
        self.plugin._commit_upstream_config = commit
        response = await self.call(self.plugin.api_pool_global_save, {
            "standalone_hard_timeout_enabled": True,
            "standalone_hard_timeout_seconds": 900,
        })
        self.assertIn("ok", response)
        candidate, _ = commit.await_args.args
        self.assertTrue(candidate["standalone_hard_timeout_enabled"])
        self.assertEqual(candidate["standalone_hard_timeout_seconds"], 900)


if __name__ == "__main__":
    unittest.main()
