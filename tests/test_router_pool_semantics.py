"""路由组/散节点 Provider 语义测试：顺序、重试、降级、预算、空响应。"""

import asyncio
import json
import traceback
import types
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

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
        "max_input_tokens": 65536,
        "max_output_tokens": 2048,
        "empty_response_degrade": False,
    }
    base.update(overrides)
    return base


def make_model(
    members,
    *,
    group_type="standard",
    group_policy=None,
    schedule=None,
    default_api_id="",
):
    return {
        "schema_version": 2,
        "migration_version": 1,
        "key_storage_version": 1,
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
                "policy": group_policy or policy(),
                "schedule": schedule or [],
                "default_api_id": default_api_id,
                "timezone_mode": "local",
                "timezone_offset_minutes": 0,
                "created_at": "",
                "updated_at": "",
            }
        ],
        "created_at": "",
        "updated_at": "",
    }


def reply(text: str = "ok"):
    return types.SimpleNamespace(
        role="assistant",
        completion_text=text,
        tools_call_name=None,
        result_chain=None,
    )


def set_node_prompt(model, slot, text, *, enabled=True):
    model["nodes"][slot - 1].update(
        system_prompt_enabled=enabled, system_prompt=text,
    )


def outgoing_messages(query, attempt=-1):
    return query.await_args_list[attempt].args[0]["messages"]


def outgoing_system(query, attempt=-1):
    first = outgoing_messages(query, attempt)[0]
    return first["content"] if first["role"] == "system" else None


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

    async def test_node_prompt_stays_with_snapshot_and_candidate_across_retries(self):
        model = make_model(group_members(1, 2))
        model["nodes"][1]["model"] = model["nodes"][0]["model"]
        set_node_prompt(model, 1, "node one")
        set_node_prompt(model, 2, "node two")
        provider = self.build_provider(model)
        first, second = provider.upstreams
        first.client._query = AsyncMock(side_effect=TimeoutError("fixture timeout"))
        second.client._query = AsyncMock(return_value=reply())
        set_node_prompt(model, 1, "new configuration")
        with patch.object(router_module, "measure_request", wraps=router_module.measure_request) as measure:
            await provider.text_chat(prompt="hello", system_prompt="caller", model="model-1")
            measure.assert_called_once()
        self.assertEqual(first.client._query.await_count, 2)
        self.assertEqual(outgoing_system(first.client._query, 0), "caller\n\nnode one")
        self.assertEqual(outgoing_system(first.client._query, 1), "caller\n\nnode one")
        self.assertEqual(outgoing_system(second.client._query), "caller\n\nnode two")

    async def test_node_input_boundary_skip_does_not_consume_node_attempt_or_health(self):
        model = make_model(
            group_members(1, 2),
            group_policy=policy(max_input_tokens=1000, max_nodes=1, max_attempts=1),
        )
        set_node_prompt(model, 1, "b")
        set_node_prompt(model, 2, "disabled draft", enabled=False)
        provider = self.build_provider(model)
        first, second = provider.upstreams
        first.client._query = AsyncMock(return_value=reply("first"))
        second.client._query = AsyncMock(return_value=reply("second"))
        provider.health_recorder = health_record = Mock()
        with patch.object(provider, "_health_skip_reason", return_value="") as health_check:
            # Each separate text costs zero, but the merged string "a\n\nb" costs one.
            result = await provider.text_chat(prompt="x" * 3334, system_prompt="a")
            self.assertEqual(result.completion_text, "second")
            first.client._query.assert_not_awaited()
            health_check.assert_called_once_with(second)
            self.assertEqual([call.args[0] for call in health_record.call_args_list], [2])
            self.assertEqual((first.calls, first.failures, second.calls), (0, 0, 1))
            self.assertEqual(outgoing_system(second.client._query), "a")
            # Exactly 1,000 tokens after merging is allowed.
            result = await provider.text_chat(prompt="x" * 3330, system_prompt="a")
            self.assertEqual(result.completion_text, "first")
            self.assertEqual(outgoing_system(first.client._query), "a\n\nb")

    async def test_standard_group_reports_budget_only_when_no_candidate_fits(self):
        model = make_model(
            group_members(1, 2),
            group_policy=policy(max_input_tokens=1000, retry_count_per_node=0),
        )
        secret = "node-only material " * 140
        set_node_prompt(model, 1, secret)
        set_node_prompt(model, 2, secret)
        provider = self.build_provider(model)
        first, second = provider.upstreams
        first.client._query = AsyncMock(return_value=reply())
        second.client._query = AsyncMock(return_value=reply())
        with self.assertRaisesRegex(ValueError, "合并节点提示词后.*组预算") as caught:
            await provider.text_chat(prompt="x" * 3000)
        self.assertNotIn("node-only material", str(caught.exception))
        with self.assertRaisesRegex(ValueError, "超过路由组预算"):
            await provider.text_chat(prompt="x" * 4000)
        first.client._query.assert_not_awaited()
        second.client._query.assert_not_awaited()
        self.assertEqual((first.calls, second.calls), (0, 0))

        set_node_prompt(model, 1, "fits")
        provider = self.build_provider(model)
        first, second = provider.upstreams
        first.client._query = AsyncMock(side_effect=TimeoutError("fixture timeout"))
        second.client._query = AsyncMock(return_value=reply())
        with self.assertRaisesRegex(RuntimeError, "1 次调用.*TimeoutError"):
            await provider.text_chat(prompt="x" * 3000)
        self.assertEqual((first.calls, first.failures, second.calls), (1, 1, 0))
        second.client._query.assert_not_awaited()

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

    async def test_old_degrade_policy_is_ignored_and_all_categories_rotate(self):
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
            if upstream.api_id == "api_upstream_1":
                raise AuthError("fixture auth")
            return "ok"

        provider._call_once = types.MethodType(fake_call, provider)
        result = await provider.text_chat(prompt="hello")
        self.assertEqual(result, "ok")
        self.assertEqual(calls, ["api_upstream_1", "api_upstream_2"])

    def time_slot_model(self, *, schedule=None, default_api_id="api_upstream_2", **policy_overrides):
        return make_model(
            [],
            group_type="time_slot",
            group_policy=policy(**policy_overrides),
            schedule=schedule if schedule is not None else [{
                "id": "slot_1",
                "api_id": "api_upstream_1",
                "start": "08:00",
                "end": "20:00",
                "days": [],
                "enabled": True,
            }],
            default_api_id=default_api_id,
        )

    async def test_time_slot_input_skip_uses_only_default_prompt(self):
        model = self.time_slot_model(max_input_tokens=1000)
        set_node_prompt(model, 1, "slot-only material " * 140)
        set_node_prompt(model, 2, "default prompt")
        provider = self.build_provider(model)
        provider._time_slot_now = lambda: datetime(2026, 12, 9, 9, tzinfo=timezone.utc)
        slot, default = provider.upstreams
        slot.client._query = AsyncMock(return_value=reply("slot"))
        default.client._query = AsyncMock(side_effect=[TimeoutError("retry"), reply("default")])
        result = await provider.text_chat(prompt="x" * 3000, system_prompt="caller")
        self.assertEqual(result.completion_text, "default")
        slot.client._query.assert_not_awaited()
        self.assertEqual((slot.calls, slot.failures, default.calls), (0, 0, 2))
        for attempt in (0, 1):
            self.assertEqual(outgoing_system(default.client._query, attempt), "caller\n\ndefault prompt")

    async def test_time_slot_over_budget_default_does_not_hide_real_slot_failure(self):
        model = self.time_slot_model(max_input_tokens=1000)
        set_node_prompt(model, 1, "slot prompt")
        set_node_prompt(model, 2, "default-only material " * 140)
        provider = self.build_provider(model)
        provider._time_slot_now = lambda: datetime(2026, 12, 9, 9, tzinfo=timezone.utc)
        slot, default = provider.upstreams
        slot.client._query = AsyncMock(side_effect=[reply("slot"), TimeoutError("fixture timeout")])
        default.client._query = AsyncMock(return_value=reply("default"))
        result = await provider.text_chat(prompt="x" * 3000)
        self.assertEqual(result.completion_text, "slot")
        self.assertEqual(outgoing_system(slot.client._query), "slot prompt")
        with self.assertRaisesRegex(RuntimeError, "1 次调用.*TimeoutError"):
            await provider.text_chat(prompt="x" * 3000)
        with self.assertRaisesRegex(ValueError, "合并节点提示词后.*组预算"):
            await provider.text_chat(prompt="x" * 3334)
        provider._time_slot_now = lambda: datetime(2026, 12, 9, 21, tzinfo=timezone.utc)
        with self.assertRaisesRegex(ValueError, "合并节点提示词后.*组预算") as caught:
            await provider.text_chat(prompt="x" * 3000)
        self.assertNotIn("default-only material", str(caught.exception))
        self.assertEqual((slot.calls, slot.failures, default.calls), (2, 1, 0))
        default.client._query.assert_not_awaited()

    async def test_time_slot_default_error_does_not_render_reflected_prompt_in_traceback(self):
        secret = "test reflected configuration"
        model = self.time_slot_model(retry_count_per_node=0)
        set_node_prompt(model, 2, secret)
        provider = self.build_provider(model)
        provider._time_slot_now = lambda: datetime(2026, 12, 9, 21, tzinfo=timezone.utc)
        provider.time_slot_default_upstream.client._query = AsyncMock(
            side_effect=TimeoutError(secret),
        )
        with self.assertRaisesRegex(RuntimeError, "TimeoutError") as caught:
            await provider.text_chat(prompt="hello")
        self.assertNotIn(secret, "".join(traceback.format_exception(caught.exception)))

    async def test_time_slot_hit_calls_slot_once_without_retry(self):
        provider = self.build_provider(self.time_slot_model())
        provider._time_slot_now = lambda: datetime(
            2026, 12, 9, 9, 0, tzinfo=timezone.utc
        )
        calls = []

        async def fake_call(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            return reply("slot")

        provider._call_once = types.MethodType(fake_call, provider)
        result = await provider.text_chat(prompt="hello")
        self.assertEqual(result.completion_text, "slot")
        self.assertEqual(calls, ["api_upstream_1"])

    async def test_time_slot_failure_falls_back_to_default_once(self):
        provider = self.build_provider(self.time_slot_model())
        provider._time_slot_now = lambda: datetime(
            2026, 12, 9, 9, 0, tzinfo=timezone.utc
        )
        calls = []

        async def fake_call(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            if upstream.api_id == "api_upstream_1":
                raise TimeoutError("fixture timeout")
            return reply("default")

        provider._call_once = types.MethodType(fake_call, provider)
        result = await provider.text_chat(prompt="hello")
        self.assertEqual(result.completion_text, "default")
        self.assertEqual(calls, ["api_upstream_1", "api_upstream_2"])

    async def test_time_slot_no_hit_calls_default_directly(self):
        provider = self.build_provider(self.time_slot_model())
        provider._time_slot_now = lambda: datetime(
            2026, 12, 9, 21, 0, tzinfo=timezone.utc
        )
        calls = []

        async def fake_call(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            return reply("default")

        provider._call_once = types.MethodType(fake_call, provider)
        result = await provider.text_chat(prompt="hello")
        self.assertEqual(result.completion_text, "default")
        self.assertEqual(calls, ["api_upstream_2"])

    async def test_time_slot_no_schedule_calls_default_directly(self):
        provider = self.build_provider(self.time_slot_model(schedule=[]))
        provider._time_slot_now = lambda: datetime(
            2026, 12, 9, 12, 0, tzinfo=timezone.utc
        )
        calls = []

        async def fake_call(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            return reply("default")

        provider._call_once = types.MethodType(fake_call, provider)
        result = await provider.text_chat(prompt="hello")
        self.assertEqual(result.completion_text, "default")
        self.assertEqual(calls, ["api_upstream_2"])

    async def test_time_slot_empty_response_switch(self):
        provider = self.build_provider(self.time_slot_model())
        provider._time_slot_now = lambda: datetime(
            2026, 12, 9, 9, 0, tzinfo=timezone.utc
        )
        calls = []

        async def fake_call(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            if upstream.api_id == "api_upstream_1":
                return blank_response()
            return reply("default")

        provider._call_once = types.MethodType(fake_call, provider)
        result = await provider.text_chat(prompt="hello")
        self.assertEqual(result.completion_text, "")
        self.assertEqual(calls, ["api_upstream_1"])

        calls.clear()
        enabled = self.build_provider(
            self.time_slot_model(empty_response_degrade=True)
        )
        enabled._time_slot_now = lambda: datetime(
            2026, 12, 9, 9, 0, tzinfo=timezone.utc
        )
        enabled._call_once = types.MethodType(fake_call, enabled)
        result = await enabled.text_chat(prompt="hello")
        self.assertEqual(result.completion_text, "default")
        self.assertEqual(calls, ["api_upstream_1", "api_upstream_2"])

    async def test_time_slot_default_retries_then_errors_without_other_nodes(self):
        provider = self.build_provider(self.time_slot_model(retry_count_per_node=1))
        provider._time_slot_now = lambda: datetime(
            2026, 12, 9, 21, 0, tzinfo=timezone.utc
        )
        calls = []

        async def fake_call(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            raise TimeoutError("fixture timeout")

        provider._call_once = types.MethodType(fake_call, provider)
        with self.assertRaises(RuntimeError):
            await provider.text_chat(prompt="hello")
        self.assertEqual(calls, ["api_upstream_2", "api_upstream_2"])

    async def test_time_slot_budget_exhausted_after_slot_failure(self):
        provider = self.build_provider(self.time_slot_model(
            per_try_timeout_seconds=1,
            total_budget_seconds=2,
            retry_count_per_node=0,
        ))
        provider._time_slot_now = lambda: datetime(
            2026, 12, 9, 9, 0, tzinfo=timezone.utc
        )
        calls = []

        async def fake_call(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            await asyncio.sleep(1.05)
            raise TimeoutError("fixture timeout")

        provider._call_once = types.MethodType(fake_call, provider)
        with self.assertRaises(router_module.GroupBudgetExhausted):
            await provider.text_chat(prompt="hello")
        self.assertEqual(calls, ["api_upstream_1"])

    async def test_group_weekdays_apply_to_current_day_even_for_overnight_slots(self):
        model = self.time_slot_model(schedule=[{
            "id": "slot_1", "api_id": "api_upstream_1",
            "start": "22:00", "end": "08:00", "days": [1], "enabled": True,
        }])
        model["groups"][0]["active_weekdays"] = [3]  # Wednesday
        provider = self.build_provider(model)
        calls = []

        async def fake_call(upstream, **kwargs):
            calls.append(upstream.api_id)
            return reply()

        provider._call_once = fake_call
        for day, hour in ((9, 1), (9, 23), (10, 1)):
            now = datetime(2026, 12, day, hour, tzinfo=timezone.utc)
            provider._time_slot_now = lambda: now
            await provider.text_chat(prompt="hello")
        self.assertEqual(calls, ["api_upstream_1", "api_upstream_1", "api_upstream_2"])

    async def test_group_enforces_configured_input_and_output_budgets(self):
        model = make_model(group_members(1), group_policy=policy(
            max_input_tokens=1000, max_output_tokens=4321,
        ))
        model["nodes"][0]["extra_body"] = {"max_completion_tokens": 8888}
        provider = self.build_provider(model)
        client = provider.upstreams[0].client
        client._query = AsyncMock(return_value=reply())
        with self.assertRaisesRegex(ValueError, "超过路由组预算"):
            await provider.text_chat(prompt="x" * 4000)
        client._query.assert_not_awaited()
        await provider.text_chat(prompt="hello", max_tokens=99999)
        payload = client._query.await_args.args[0]
        self.assertEqual(payload["max_completion_tokens"], 4321)
        self.assertNotIn("max_tokens", payload)
        self.assertNotIn("max_completion_tokens", client.provider_config["custom_extra_body"])

    async def test_time_slot_cross_day_hit_and_end_boundary(self):
        provider = self.build_provider(self.time_slot_model(schedule=[{
            "id": "slot_1", "api_id": "api_upstream_1",
            "start": "22:00", "end": "08:00", "days": [], "enabled": True,
        }]))
        calls = []

        async def fake_call(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            return reply("slot" if upstream.api_id == "api_upstream_1" else "default")

        provider._call_once = types.MethodType(fake_call, provider)
        provider._time_slot_now = lambda: datetime(
            2026, 12, 9, 23, 0, tzinfo=timezone.utc
        )
        result = await provider.text_chat(prompt="hello")
        self.assertEqual(result.completion_text, "slot")
        provider._time_slot_now = lambda: datetime(
            2026, 12, 10, 7, 59, tzinfo=timezone.utc
        )
        result = await provider.text_chat(prompt="hello")
        self.assertEqual(result.completion_text, "slot")
        # 08:00 是右开边界，不命中，直接走默认。
        provider._time_slot_now = lambda: datetime(
            2026, 12, 10, 8, 0, tzinfo=timezone.utc
        )
        result = await provider.text_chat(prompt="hello")
        self.assertEqual(result.completion_text, "default")
        self.assertEqual(calls, ["api_upstream_1", "api_upstream_1", "api_upstream_2"])

    async def test_time_slot_24_hour_slot_and_24_00_boundary(self):
        provider = self.build_provider(self.time_slot_model(schedule=[{
            "id": "slot_1", "api_id": "api_upstream_1",
            "start": "00:00", "end": "24:00", "days": [], "enabled": True,
        }]))
        calls = []

        async def fake_call(_self, upstream, **kwargs):
            calls.append(upstream.api_id)
            return reply("slot")

        provider._call_once = types.MethodType(fake_call, provider)
        provider._time_slot_now = lambda: datetime(
            2026, 12, 9, 23, 59, tzinfo=timezone.utc
        )
        result = await provider.text_chat(prompt="hello")
        self.assertEqual(result.completion_text, "slot")
        provider._time_slot_now = lambda: datetime(
            2026, 12, 9, 0, 0, tzinfo=timezone.utc
        )
        result = await provider.text_chat(prompt="hello")
        self.assertEqual(result.completion_text, "slot")
        self.assertEqual(calls, ["api_upstream_1", "api_upstream_1"])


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

    async def test_legacy_default_injects_but_old_pinned_and_catalogs_do_not(self):
        secret = "test private node configuration"
        model = make_model(group_members(1))
        set_node_prompt(model, 1, secret)
        plugin, manager = self.build_plugin(model)
        await plugin._install_router_providers()
        pool = manager.inst_map["multi_api_router"]
        standalone = manager.inst_map["multi_api_router:api_upstream_1"]
        pinned = manager.inst_map["multi_api_router:upstream_1"]
        for instance in (pool, standalone, pinned):
            upstream = instance.upstreams[0]
            upstream.client._query = AsyncMock(return_value=reply())
            self.assertNotIn(secret, repr(upstream))
            self.assertNotIn(secret, json.dumps(upstream.client.provider_config))
            self.assertNotIn("messages", upstream.client.provider_config["custom_extra_body"])
            await instance.text_chat(prompt="hello", system_prompt="caller")
            expected = "caller" if instance is pinned else f"caller\n\n{secret}"
            self.assertEqual(outgoing_system(upstream.client._query), expected)
        configs = [
            manager.providers_config, manager.provider_sources_config,
            plugin._public_provider_configs,
            [instance.provider_config for instance in manager.inst_map.values()],
        ]
        self.assertNotIn(secret, json.dumps(configs))

    async def test_health_probe_sends_only_probe_prompt(self):
        model = make_model(group_members(1))
        secret = "test private node configuration"
        set_node_prompt(model, 1, secret)
        plugin, _ = self.build_plugin(model)
        plugin.config["upstream_1"].update(system_prompt_enabled=True, system_prompt=secret)
        create = AsyncMock(return_value=types.SimpleNamespace(choices=[
            types.SimpleNamespace(message=types.SimpleNamespace(content="OK")),
        ]))
        client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)),
            close=AsyncMock(),
        )
        with patch.object(router_module, "AsyncOpenAI", return_value=client):
            result = await plugin._probe_upstream(1)
        self.assertTrue(result["ok"])
        self.assertEqual(
            create.await_args.kwargs["messages"],
            [{"role": "user", "content": "Reply with exactly OK."}],
        )

    async def test_group_node_and_legacy_provider_modes_and_names(self):
        model = make_model(group_members(1, 2))
        model["groups"].append({
            "id": "group_2",
            "number": 2,
            "name": "夜间时段",
            "type": "time_slot",
            "default": False,
            "members": [],
            "policy": router_pool.new_group_policy(),
            "schedule": [{
                "id": "slot_1", "api_id": "api_upstream_1",
                "start": "20:00", "end": "22:00", "days": [1], "enabled": True,
            }],
            "default_api_id": "api_upstream_2",
            "timezone_mode": "local",
            "timezone_offset_minutes": 0,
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
        public_ids = expected - {
            router_module.PROVIDER_TYPE, "multi_api_router:upstream_1", "multi_api_router:upstream_2",
        }
        self.assertEqual({entry["id"] for entry in manager.providers_config}, public_ids)
        self.assertEqual({inst.meta().id for inst in manager.provider_insts}, public_ids)
        standalone = manager.inst_map["multi_api_router:api_upstream_1"]
        self.assertEqual(standalone.router_mode, "standalone")
        self.assertEqual(standalone.provider_config["upstream_slot"], 1)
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
        self.assertIsNotNone(time_slot._active_time_slot(datetime(
            2026, 12, 9, 21, 0, tzinfo=timezone.utc
        )))
        # 默认组策略复制旧全局值。
        self.assertEqual(plugin.router.per_try_timeout_seconds, 45)
        self.assertEqual(plugin.router.total_budget_seconds, 100)
        self.assertEqual(plugin.router.group_max_attempts, 8)

    async def test_hot_reload_removes_previous_module_instances_from_picker(self):
        plugin, manager = self.build_plugin(make_model(group_members(1, 2)))

        class PreviousRouterProvider:
            def __init__(self, provider_id):
                self.provider_config = {"id": provider_id, "type": "multi_api_router"}

            def meta(self):
                return types.SimpleNamespace(id=self.provider_config["id"])

        old_id = "multi_api_router:upstream_1"
        old = PreviousRouterProvider(old_id)
        old_default = PreviousRouterProvider("multi_api_router")
        native = types.SimpleNamespace(provider_config={"id": "native", "type": "openai_chat_completion"})
        # 旧模块的实例和重复引用可能只残留在插件的下拉数据源中。
        manager.inst_map.update({old_id: old, "native": native})
        manager.provider_insts.extend([old, native, old_default, old])
        manager.curr_provider_inst = old_default

        with patch.object(plugin, "_close_router_instance", new_callable=AsyncMock) as close:
            await plugin._install_router_providers()
        self.assertEqual(set(manager.inst_map) - {"native"}, {
            old_id, "multi_api_router", "multi_api_router:upstream_2",
            "multi_api_router:group_1", "multi_api_router:api_upstream_1",
            "multi_api_router:api_upstream_2",
        })
        self.assertCountEqual([inst.provider_config["id"] for inst in manager.provider_insts], [
            "native", "multi_api_router:group_1",
            "multi_api_router:api_upstream_1", "multi_api_router:api_upstream_2",
        ])
        self.assertIs(manager.inst_map["native"], native)
        self.assertIs(manager.curr_provider_inst, manager.inst_map["multi_api_router"])
        self.assertIsNot(manager.inst_map[old_id], old)
        close.assert_any_await(old)
        close.assert_any_await(old_default)
        self.assertEqual(close.await_count, 2)


class StandaloneProviderTests(unittest.IsolatedAsyncioTestCase):
    def build_provider(
        self,
        *,
        enabled=False,
        seconds=600,
        extra_body=None,
        reasoning_effort=None,
        enable_thinking=None,
        node_prompt=None,
    ):
        model = make_model([])
        if node_prompt is not None:
            set_node_prompt(model, 1, node_prompt)
        if extra_body is not None:
            model["nodes"][0]["extra_body"] = extra_body
        if reasoning_effort is not None:
            model["nodes"][0]["reasoning_effort"] = reasoning_effort
        if enable_thinking is not None:
            model["nodes"][0]["enable_thinking"] = enable_thinking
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

    async def test_standalone_node_only_prompt_preserves_history_and_caller_limit(self):
        provider = self.build_provider(node_prompt="node\npolicy")
        client = provider.upstreams[0].client
        # Normal model output is intentionally not filtered.
        client._query = AsyncMock(return_value=reply("node\npolicy"))
        history = [
            {"role": "system", "content": "system from history"},
            {"role": "user", "content": "prior question"},
            {"role": "assistant", "content": "prior answer"},
            {"role": "user", "content": "current question"},
        ]
        original = deepcopy(history)
        with patch.object(router_module, "measure_request") as measure:
            response = await provider.text_chat(contexts=history, max_tokens=777)
            measure.assert_not_called()
        self.assertEqual(response.completion_text, "node\npolicy")
        self.assertEqual(history, original)
        self.assertEqual(
            outgoing_messages(client._query),
            [{"role": "system", "content": "node\npolicy"}, *original],
        )
        self.assertEqual(client._query.await_args.args[0]["max_tokens"], 777)

    async def test_standalone_reflected_429_is_not_logged_or_exposed(self):
        secret = "test reflected configuration"
        provider = self.build_provider(node_prompt=secret)
        client = provider.upstreams[0].client
        error = RuntimeError(secret)
        error.status_code = 429
        error.body = {"error": {"message": secret, "code": secret, "type": secret}}
        error.headers = {"retry-after": secret}
        client._query = AsyncMock(side_effect=error)
        with patch.object(router_module.logger, "warning") as warn:
            with self.assertRaisesRegex(RuntimeError, "HTTP 429") as caught:
                await provider.text_chat(prompt="hello")
        self.assertEqual(caught.exception.status_code, 429)
        self.assertNotIn(secret, "".join(traceback.format_exception(caught.exception)))
        self.assertNotIn(secret, str(warn.call_args_list))
        self.assertIn("event=received", str(warn.call_args_list))
        client._query.assert_awaited_once()

    async def test_standalone_error_response_does_not_return_reflected_prompt(self):
        secret = "test reflected configuration"
        provider = self.build_provider(node_prompt=secret)
        provider.upstreams[0].client._query = AsyncMock(
            return_value=router_module.LLMResponse("err", completion_text=secret),
        )
        response = await provider.text_chat(prompt="hello")
        self.assertEqual(response.role, "err")
        self.assertNotIn(secret, response.completion_text)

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

    async def test_standalone_reasoning_effort_is_forwarded_only_when_selected(self):
        provider = self.build_provider(
            reasoning_effort="high", enable_thinking=True,
        )
        self.assertEqual(
            provider.upstreams[0].client.provider_config["custom_extra_body"],
            {"enable_thinking": True, "reasoning_effort": "high"},
        )
        provider = self.build_provider(
            extra_body={"reasoning_effort": "low"}, reasoning_effort="medium",
        )
        self.assertEqual(
            provider.upstreams[0].client.provider_config["custom_extra_body"],
            {"enable_thinking": False, "reasoning_effort": "medium"},
        )
        for value in ("", None, "max"):
            with self.subTest(value=value):
                provider = self.build_provider(reasoning_effort=value)
                self.assertNotIn(
                    "reasoning_effort",
                    provider.upstreams[0].client.provider_config["custom_extra_body"],
                )
        # 节点未设置时保留旧 extra_body 自定义参数，行为不变。
        provider = self.build_provider(extra_body={"reasoning_effort": "low"})
        self.assertEqual(
            provider.upstreams[0].client.provider_config["custom_extra_body"],
            {"enable_thinking": False, "reasoning_effort": "low"},
        )

    async def test_standalone_only_passes_limits_supplied_by_caller(self):
        provider = self.build_provider(extra_body={
            "max_tokens": 10, "max_completion_tokens": 20, "custom_option": True,
        })
        client = provider.upstreams[0].client
        client._query = AsyncMock(return_value=reply())
        self.assertEqual(client.provider_config["custom_extra_body"], {
            "custom_option": True, "enable_thinking": False,
        })
        with patch.object(router_module, "measure_request") as measure:
            await provider.text_chat(prompt="large input")
            measure.assert_not_called()
        unbounded = client._query.await_args.args[0]
        self.assertNotIn("max_tokens", unbounded)
        self.assertNotIn("max_completion_tokens", unbounded)
        for key in ("max_tokens", "max_completion_tokens"):
            await provider.text_chat(prompt="hello", **{key: 999_999})
            self.assertEqual(client._query.await_args.args[0][key], 999_999)


if __name__ == "__main__":
    unittest.main()
