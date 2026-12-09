"""路由组/散节点 Provider 语义测试：顺序、重试、降级、预算、空响应。"""

import asyncio
import types
import unittest
from copy import deepcopy

import main as router_module
import router_pool


def node(slot: int) -> dict:
    return {
        "id": f"api_upstream_{slot}",
        "name": f"alias-{slot}",
        "api_type": "chat",
        "base_url": f"https://example.invalid/v{slot}",
        "api_key_ref": f"config://upstream_{slot}.api_key",
        "model": f"model-{slot}",
        "capabilities": ["text", "tool_use"],
        "enabled": True,
        "legacy_slot": slot,
        "extra_body": {},
        "enable_thinking": False,
    }


def policy(**overrides) -> dict:
    base = {
        "per_try_timeout_seconds": 1,
        "total_budget_seconds": 100,
        "retry_count_per_node": 1,
        "retry_interval_seconds": 0,
        "max_nodes": 3,
        "max_attempts": 6,
        "retry_on": list(router_pool.ALL_ERROR_TOKENS),
        "degrade_on": list(router_pool.ALL_ERROR_TOKENS),
        "max_input_chars": 262144,
        "max_output_tokens": 2048,
        "empty_response_degrade": False,
    }
    base.update(overrides)
    return base


def make_model(members, *, group_type="standard", group_policy=None, schedule=None):
    return {
        "schema_version": 2,
        "migration_version": 1,
        "default_group_id": "group_1",
        "nodes": [node(slot) for slot in range(1, 6)],
        "groups": [
            {
                "id": "group_1",
                "number": 1,
                "name": "默认路由",
                "type": group_type,
                "default": True,
                "members": members,
                "policy": {} if group_type == "time_slot" else (group_policy or policy()),
                "schedule": schedule or [],
                "created_at": "",
                "updated_at": "",
            }
        ],
        "created_at": "",
        "updated_at": "",
    }


def group_members(*slots, enabled=True):
    return [
        {"api_id": f"api_upstream_{slot}", "order": (index + 1) * 10, "enabled": enabled}
        for index, slot in enumerate(slots)
    ]


def blank_response():
    return types.SimpleNamespace(
        role="assistant",
        completion_text="",
        tools_call_name=None,
        result_chain=None,
    )


class GroupProviderTests(unittest.IsolatedAsyncioTestCase):
    def build_provider(self, model, *, hard_cap=False):
        config = {
            "id": "multi_api_router:group_1",
            "router_mode": "group",
            "group_id": "group_1",
            "router_model": model,
            "fallback_to_main_model": False,
            "skip_unhealthy_upstreams": False,
            "max_concurrency": 4,
            "max_image_bytes": 8 * 1024 * 1024,
            "max_total_image_bytes": 32 * 1024 * 1024,
            "max_image_count": 32,
        }
        for slot in range(1, 6):
            config[f"upstream_{slot}"] = {"api_key": f"sk-test-fixture-{slot}"}
        provider = router_module.MultiApiRouterProvider(config)
        self.addAsyncCleanup(provider._close_pool_clients)
        return provider

    async def test_group_uses_order_retries_same_node_then_degrades(self):
        model = make_model(group_members(1, 2, 3))
        provider = self.build_provider(model)
        calls = []

        async def fake_call(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            if upstream.api_id == "api_upstream_1":
                raise TimeoutError("fixture timeout")
            return "ok"

        provider._call_once = types.MethodType(fake_call, provider)
        result = await provider.text_chat(prompt="hello")
        self.assertEqual(result, "ok")
        self.assertEqual(
            calls,
            ["api_upstream_1", "api_upstream_1", "api_upstream_2"],
        )
        self.assertEqual(provider.per_try_timeout_seconds, 1)
        self.assertEqual(provider.total_budget_seconds, 100)
        self.assertEqual(provider.group_max_nodes, 3)
        self.assertEqual(provider.group_max_attempts, 6)

    async def test_budget_exhausted_stops_instead_of_third_call(self):
        model = make_model(
            group_members(1, 2),
            group_policy=policy(
                per_try_timeout_seconds=1,
                total_budget_seconds=2,
                retry_count_per_node=1,
                retry_interval_seconds=0.2,
                max_nodes=2,
                max_attempts=4,
            ),
        )
        provider = self.build_provider(model)
        calls = []

        async def fake_call(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            await asyncio.sleep(1.05)
            raise TimeoutError("fixture timeout")

        provider._call_once = types.MethodType(fake_call, provider)
        with self.assertRaises(router_module.GroupBudgetExhausted):
            await provider.text_chat(prompt="hello")
        self.assertEqual(calls, ["api_upstream_1"])

    async def test_empty_response_degrades_only_when_switch_enabled(self):
        model = make_model(group_members(1, 2))
        provider = self.build_provider(model)
        calls = []

        async def fake_blank(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            if upstream.api_id == "api_upstream_1":
                return blank_response()
            return types.SimpleNamespace(
                role="assistant",
                completion_text="ok",
                tools_call_name=None,
                result_chain=None,
            )

        provider._call_once = types.MethodType(fake_blank, provider)
        result = await provider.text_chat(prompt="hello")
        self.assertEqual(calls, ["api_upstream_1"])
        self.assertEqual(result.completion_text, "")

        calls.clear()
        enabled_model = make_model(
            group_members(1, 2),
            group_policy=policy(empty_response_degrade=True),
        )
        enabled = self.build_provider(enabled_model)
        enabled._call_once = types.MethodType(fake_blank, enabled)
        result = await enabled.text_chat(prompt="hello")
        self.assertEqual(result.completion_text, "ok")
        self.assertEqual(calls, ["api_upstream_1", "api_upstream_2"])

    async def test_group_does_not_fallback_host(self):
        model = make_model(group_members(1))
        provider = self.build_provider(model)
        self.assertIsNone(provider.fallback_resolver)
        self.assertFalse(provider.fallback_to_main)

        async def fake_call(_self, upstream, **kwargs):
            raise RuntimeError("fixture failure")

        provider._call_once = types.MethodType(fake_call, provider)
        with self.assertRaises(RuntimeError):
            await provider.text_chat(prompt="hello")

    async def test_degrade_on_excludes_error_stops_without_next_node(self):
        model = make_model(
            group_members(1, 2),
            group_policy=policy(
                retry_count_per_node=0,
                degrade_on=["timeout"],
            ),
        )
        provider = self.build_provider(model)
        calls = []

        class AuthError(Exception):
            status_code = 401

        async def fake_call(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            raise AuthError("fixture auth")

        provider._call_once = types.MethodType(fake_call, provider)
        with self.assertRaises(RuntimeError) as ctx:
            await provider.text_chat(prompt="hello")
        self.assertIn("不在 degrade_on 内", str(ctx.exception))
        self.assertEqual(calls, ["api_upstream_1"])

    async def test_time_slot_group_entry_reports_pending_without_routing(self):
        model = make_model(
            [],
            group_type="time_slot",
            schedule=[{
                "id": "slot_1",
                "api_id": "api_upstream_1",
                "start": "08:00",
                "end": "20:00",
                "days": [1, 2, 3, 4, 5],
                "enabled": True,
            }],
        )
        provider = self.build_provider(model)
        with self.assertRaises(router_module.TimeSlotGroupPending) as ctx:
            await provider.text_chat(prompt="hello")
        self.assertIn("执行规则尚未确认", str(ctx.exception))


class PoolRegistrationTests(unittest.IsolatedAsyncioTestCase):
    def build_plugin(self, model):
        manager = types.SimpleNamespace(
            inst_map={},
            provider_insts=[],
            providers_config=[],
            provider_sources_config=[],
        )
        plugin = object.__new__(router_module.MultiApiRouterPlugin)
        plugin.config = {
            "enabled": True,
            "provider_id": router_module.PROVIDER_TYPE,
            "request_timeout_seconds": 45,
            "route_timeout_seconds": 100,
            "max_attempts": 4,
            "upstream_retry_count": 1,
            "retry_interval_seconds": 1.0,
            "max_input_chars": 962144,
            "max_output_tokens": 2048,
            "fallback_to_main_model": False,
            "skip_unhealthy_upstreams": False,
            "upstream_1": {
                "enabled": True, "api_type": "chat", "name": "alias-1",
                "api_base": "https://example.invalid/v1",
                "api_key": "sk-test-fixture-1", "model": "model-1",
                "priority": 10, "supports_tools": True,
            },
            "upstream_2": {
                "enabled": True, "api_type": "chat", "name": "alias-2",
                "api_base": "https://example.invalid/v2",
                "api_key": "sk-test-fixture-2", "model": "model-2",
                "priority": 20, "supports_tools": True,
            },
        }
        plugin.router_model = model
        plugin._migration_report = {}
        plugin._model_persist_enabled = False
        plugin.router = None
        plugin._router_instances = []
        plugin._public_provider_configs = []
        plugin._health_results = {}
        plugin.context = types.SimpleNamespace(
            provider_manager=manager,
            register_provider=lambda inst: manager.provider_insts.append(inst),
        )
        self.addAsyncCleanup(self.close_plugin, plugin)
        return plugin, manager

    async def close_plugin(self, plugin):
        for inst in list(plugin._router_instances):
            await plugin._close_router_instance(inst)

    async def test_group_node_and_legacy_provider_modes_and_names(self):
        model = make_model(group_members(1, 2))
        model["groups"].append({
            "id": "group_2",
            "number": 2,
            "name": "夜间时段",
            "type": "time_slot",
            "default": False,
            "members": [],
            "policy": {},
            "schedule": [{
                "id": "slot_1", "api_id": "api_upstream_1",
                "start": "20:00", "end": "22:00", "days": [], "enabled": True,
            }],
            "created_at": "", "updated_at": "",
        })
        plugin, manager = self.build_plugin(model)
        model["groups"][0]["policy"] = router_pool.default_group_policy(plugin.config)
        provider_id = await plugin._install_router_providers()
        self.assertEqual(provider_id, router_module.PROVIDER_TYPE)
        expected = {
            router_module.PROVIDER_TYPE,
            "multi_api_router:group_1",
            "multi_api_router:group_2",
            "multi_api_router:api_upstream_1",
            "multi_api_router:api_upstream_2",
            "multi_api_router:upstream_1",
            "multi_api_router:upstream_2",
        }
        self.assertEqual(set(manager.inst_map), expected)
        self.assertEqual(plugin.router.router_mode, "group")
        self.assertEqual(plugin.router.group_id, "group_1")
        self.assertEqual(
            plugin.router.provider_config["display_name"], "默认路由（旧入口）"
        )
        self.assertEqual(
            manager.inst_map["multi_api_router:group_1"].provider_config["display_name"],
            "默认路由",
        )
        self.assertEqual(
            manager.inst_map["multi_api_router:group_2"].provider_config["display_name"],
            "夜间时段",
        )
        self.assertEqual(
            manager.inst_map["multi_api_router:api_upstream_1"].provider_config["display_name"],
            "alias-1",
        )
        self.assertEqual(
            manager.inst_map["multi_api_router:upstream_1"].router_mode, "legacy"
        )
        time_slot = manager.inst_map["multi_api_router:group_2"]
        with self.assertRaises(router_module.TimeSlotGroupPending):
            await time_slot.text_chat(prompt="hello")
        # 默认组策略复制旧全局值。
        self.assertEqual(plugin.router.per_try_timeout_seconds, 45)
        self.assertEqual(plugin.router.total_budget_seconds, 100)
        self.assertEqual(plugin.router.group_max_attempts, 8)


class StandaloneProviderTests(unittest.IsolatedAsyncioTestCase):
    def build_provider(self, *, enabled=False, seconds=600):
        model = make_model([])
        config = {
            "id": "multi_api_router:api_upstream_1",
            "router_mode": "standalone",
            "node_id": "api_upstream_1",
            "router_model": model,
            "standalone_hard_timeout_enabled": enabled,
            "standalone_hard_timeout_seconds": seconds,
            "fallback_to_main_model": True,
            "upstream_1": {"api_key": "sk-test-fixture-1"},
        }
        provider = router_module.MultiApiRouterProvider(config)
        self.addAsyncCleanup(provider._close_pool_clients)
        return provider

    async def test_hard_cap_off_sets_no_sdk_timeout(self):
        provider = self.build_provider(enabled=False)
        self.assertFalse(provider.standalone_hard_cap_enabled)
        self.assertIsNone(provider.upstreams[0].client.timeout)

    async def test_hard_cap_on_sets_600_seconds(self):
        provider = self.build_provider(enabled=True)
        self.assertTrue(provider.standalone_hard_cap_enabled)
        self.assertEqual(provider.upstreams[0].client.timeout, 600)
        self.assertEqual(provider.standalone_hard_cap_seconds, 600)

    async def test_standalone_does_not_retry_or_degrade(self):
        provider = self.build_provider(enabled=False)
        self.assertIsNone(provider.fallback_resolver)
        self.assertFalse(provider.fallback_to_main)
        calls = []

        async def fake_call(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            raise TimeoutError("fixture timeout")

        provider._call_once = types.MethodType(fake_call, provider)
        with self.assertRaises(TimeoutError):
            await provider.text_chat(prompt="hello")
        self.assertEqual(calls, ["api_upstream_1"])


if __name__ == "__main__":
    unittest.main()
