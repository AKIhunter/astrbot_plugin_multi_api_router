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
        plugin._health_results = {}
        plugin._model_persist_enabled = True
        plugin._router_data_dir = self.root
        plugin.router = types.SimpleNamespace(
            _bounded_int=router_module.MultiApiRouterProvider._bounded_int
        )
        plugin._install_router_providers = AsyncMock()
        plugin._collect_slot_references = AsyncMock(return_value={})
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

    async def test_pool_delete_commits_slot_removal_and_updates_groups(self):
        class Config(dict):
            def save_config(self):
                pass

        plugin = self.plugin
        plugin.config = Config(plugin.config)
        plugin._binding_checkpoint = lambda: None
        plugin._reload_router = AsyncMock(side_effect=plugin._refresh_router_model)
        plugin._health_results[1] = {"ok": True}
        removed = await self.call(plugin.api_pool_node_delete, {"id": "api_upstream_1"})
        self.assertEqual(removed["ok"]["nodes"], [])
        self.assertEqual(removed["ok"]["groups"][0]["members"], [])
        self.assertNotIn("upstream_1", plugin.config)
        self.assertEqual((await plugin.api_pool_health())["ok"], {"health": {}})
        self.assertEqual(router_pool.load_model(self.root)["nodes"], [])

    async def test_pool_delete_blocks_external_users_and_time_slot_defaults(self):
        plugin = self.plugin
        plugin._commit_upstream_config = commit = AsyncMock()
        payload = {"id": "api_upstream_1"}
        for references in ({1: ["consumer.json$.id"]}, None):
            plugin._collect_slot_references.return_value = references
            self.assertEqual((await self.call(plugin.api_pool_node_delete, payload))["status"], 409)
        plugin._collect_slot_references.return_value = {}
        group = router_pool.create_group(plugin.router_model, "时段组", "time_slot")
        router_pool.update_group(plugin.router_model, group["id"], {"default_api_id": "api_upstream_1"})
        response = await self.call(plugin.api_pool_node_delete, payload)
        self.assertEqual(response["status"], 400)
        self.assertIn("时段组", response["error"])
        commit.assert_not_awaited()

    async def test_pool_reveal_by_id_uses_existing_audit_path(self):
        plugin = self.plugin
        plugin._state_path = self.root / "auto_bindings.json"
        request = types.SimpleNamespace(
            username="fixture-admin", json=AsyncMock(return_value={"id": "api_upstream_1"}),
        )
        with patch.object(router_module, "request", request):
            response = await plugin.api_reveal_upstream_key()
        self.assertEqual(response["ok"]["api_key"], "sk-test-fixture-1")
        audit = plugin._reveal_audit_path().read_text()
        self.assertEqual(json.loads(audit)["slot"], 1)
        self.assertNotIn("sk-test-fixture-1", audit)

    async def test_migration_backup_failure_keeps_config_read_only(self):
        self.plugin._commit_upstream_config = commit = AsyncMock()
        with patch.object(router_pool, "backup_legacy_config", side_effect=PermissionError):
            self.plugin._prepare_router_model()
        self.assertTrue((await self.plugin.api_pool())["ok"]["migration"]["error"])
        self.assertFalse((self.root / "router_model.json").exists())
        for action in (
            self.plugin.api_pool_node_save, self.plugin.api_pool_group_save,
            self.plugin.api_pool_group_delete, self.plugin.api_pool_global_save,
            self.plugin.api_save_upstreams,
        ):
            self.assertEqual((await self.call(action, {}))["status"], 503)
        commit.assert_not_awaited()
        self.plugin._install_router_providers.assert_not_awaited()

    async def test_new_api_is_public_only_by_default(self):
        commit = AsyncMock()
        self.plugin._commit_upstream_config = commit
        for slot in range(2, 51):
            self.plugin.config[f"upstream_{slot}"] = {
                "name": "Schema placeholder", "api_base": "https://example.invalid",
                "api_key": "", "model": "",
            }
        self.plugin.config["upstream_2"]["model"] = "未完成的旧配置"
        self.plugin._collect_slot_references.return_value = {3: ["宿主偏好:umo"]}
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
        self.assertFalse(candidate["upstream_4"]["enabled"])
        self.assertEqual(candidate["upstream_2"]["model"], "未完成的旧配置")
        self.assertEqual(candidate["upstream_3"]["model"], "")

    async def test_public_pool_allocates_slot_50_and_reports_when_full(self):
        for slot in range(1, 50):
            self.plugin.config[f"upstream_{slot}"] = {"model": f"model-{slot}"}
        self.assertEqual(await self.plugin._first_free_slot(), 50)
        self.plugin.config["upstream_50"] = {"model": "model-50"}
        with self.assertRaisesRegex(ValueError, "最多 50"):
            await self.plugin._first_free_slot()

    async def test_pool_add_rejects_unknown_references_but_allows_existing_edit(self):
        self.plugin.config["upstream_1"].update(
            enabled=False, route_enabled=True, priority=77,
        )
        self.plugin._collect_slot_references.return_value = None
        self.plugin._commit_upstream_config = commit = AsyncMock()
        payload = {
            "name": "新名称", "api_type": "chat",
            "api_base": "https://example.invalid/new",
            "model": "model-new",
        }
        added = await self.call(self.plugin.api_pool_node_save, {
            **payload, "api_key": "sk-test-fixture-new",
        })
        self.assertEqual(added["status"], 400)
        commit.assert_not_awaited()
        edited = await self.call(self.plugin.api_pool_node_save, {
            **payload, "id": "api_upstream_1",
        })
        self.assertIn("ok", edited)
        updated = commit.await_args.args[0]["upstream_1"]
        self.assertTrue(updated["enabled"])
        self.assertEqual(updated["priority"], 77)
        self.assertEqual(updated["api_key"], "sk-test-fixture-1")

    async def test_pool_capabilities_survive_config_reload_for_non_multimodal_api(self):
        class Config(dict):
            def save_config(self):
                pass

        self.plugin.config = Config(self.plugin.config)
        self.plugin._health_results = {}
        self.plugin._reload_router = AsyncMock(side_effect=self.plugin._refresh_router_model)
        original = self.plugin.config["upstream_1"]
        response = await self.call(self.plugin.api_pool_node_save, {
            "id": "api_upstream_1",
            "api_type": "image_generation",
            "name": original["name"],
            "api_base": original["api_base"],
            "model": original["model"],
            "supports_text": True,
            "supports_image": True,
            "supports_audio": False,
            "supports_tools": False,
        })
        self.assertEqual(response["ok"]["nodes"][0]["capabilities"], ["text", "image"])
        self.assertEqual(self.plugin.config["upstream_1"]["api_key"], original["api_key"])
        self.plugin._prepare_router_model()
        self.assertEqual(self.plugin._pool_view()["nodes"][0]["capabilities"], ["text", "image"])

    async def test_pool_node_save_validates_persists_and_echoes_reasoning_effort(self):
        class Config(dict):
            def save_config(self):
                pass

        plugin = self.plugin
        plugin.config = Config(plugin.config)
        plugin._health_results = {}
        plugin._health_inflight = set()
        plugin._reload_router = AsyncMock(side_effect=plugin._refresh_router_model)
        original = plugin.config["upstream_1"]
        base = {
            "id": "api_upstream_1",
            "api_type": "chat",
            "name": original["name"],
            "api_base": original["api_base"],
            "model": original["model"],
        }
        invalid = await self.call(
            plugin.api_pool_node_save, {**base, "reasoning_effort": "max"}
        )
        self.assertEqual(invalid["status"], 400)
        self.assertNotIn("reasoning_effort", plugin.config["upstream_1"])

        saved = await self.call(
            plugin.api_pool_node_save, {**base, "reasoning_effort": "medium"}
        )
        self.assertIn("ok", saved)
        self.assertEqual(plugin.config["upstream_1"]["reasoning_effort"], "medium")
        self.assertEqual(saved["ok"]["nodes"][0]["reasoning_effort"], "medium")
        saved_model = json.loads(
            (self.root / "router_model.json").read_text(encoding="utf-8")
        )
        self.assertEqual(saved_model["nodes"][0]["reasoning_effort"], "medium")
        self.assertEqual(
            plugin._upstream_public_data(1)["reasoning_effort"], "medium"
        )
        self.assertEqual(
            plugin._upstream_full_data(1)["reasoning_effort"], "medium"
        )

        preserved = await self.call(plugin.api_pool_node_save, base)
        self.assertEqual(preserved["ok"]["nodes"][0]["reasoning_effort"], "medium")
        cleared = await self.call(
            plugin.api_pool_node_save, {**base, "reasoning_effort": ""}
        )
        self.assertEqual(cleared["ok"]["nodes"][0]["reasoning_effort"], "")
        self.assertEqual(plugin.config["upstream_1"]["reasoning_effort"], "")
        self.assertEqual(plugin._upstream_public_data(1)["reasoning_effort"], "")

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
        self.assertEqual(created["active_weekdays"], list(range(7)))
        self.assertNotIn("days", created["schedule"][0])
        self.assertEqual(created["policy"]["max_input_tokens"], 300_000)
        self.assertEqual(created["policy"]["max_output_tokens"], 100_000)
        self.assertEqual(created["policy"]["per_try_timeout_seconds"], 30)
        edited = await self.call(self.plugin.api_pool_group_save, {
            "group_id": created["id"],
            "active_weekdays": [5, 1, 5],
            "policy": {"max_input_tokens": 123000, "max_output_tokens": 46000},
        })
        updated = next(group for group in edited["ok"]["groups"] if group["id"] == created["id"])
        self.assertEqual(updated["active_weekdays"], [1, 5])
        self.assertEqual(updated["policy"]["max_input_tokens"], 123000)
        self.assertEqual(updated["policy"]["max_output_tokens"], 46000)
        invalid = await self.call(self.plugin.api_pool_group_save, {
            "group_id": created["id"], "active_weekdays": [7],
        })
        self.assertEqual(invalid["status"], 400)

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
