"""公共池/路由组迁移、组号、多对多成员与默认组保护的离线测试。"""

import json
import os
import stat
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

import router_pool


def legacy_upstream(slot, *, enabled=False, api_type="chat", priority=None, name=None):
    return {
        "enabled": enabled,
        "api_type": api_type,
        "name": name or f"alias-{slot}",
        "api_base": f"https://example.invalid/v{slot}",
        "api_key": f"sk-test-fixture-{slot}",
        "model": f"model-{slot}",
        "priority": priority if priority is not None else slot * 10,
        "supports_tools": True,
    }


def legacy_config_50():
    config = {
        "enabled": True,
        "request_timeout_seconds": 45,
        "route_timeout_seconds": 100,
        "max_attempts": 4,
        "upstream_retry_count": 1,
        "retry_interval_seconds": 1.0,
        "max_input_chars": 962144,
        "max_output_tokens": 2048,
    }
    for slot in range(1, 51):
        # 有 12 个已配置槽位，其中 4 个勾选路由；其余为未勾选/空槽。
        if slot <= 12:
            config[f"upstream_{slot}"] = legacy_upstream(
                slot,
                enabled=slot in {1, 2, 3, 12},
                priority={1: 20, 2: 10, 3: 30, 12: 100}.get(slot, slot * 10),
            )
    config["upstream_13"] = legacy_upstream(13, enabled=True, api_type="embedding")
    return config


class MigrationTests(unittest.TestCase):
    def test_50_slots_checked_unchecked_and_priority_order(self):
        model, report = router_pool.migrate_legacy_config(legacy_config_50())
        self.assertEqual(model["schema_version"], 2)
        self.assertEqual(model["migration_version"], 1)
        self.assertEqual(model["key_storage_version"], 1)
        self.assertEqual(len(model["nodes"]), 13)
        self.assertEqual(report["created_default_group"], True)
        default = router_pool.default_group(model)
        self.assertEqual(default["id"], "group_1")
        self.assertEqual(default["name"], "默认路由")
        self.assertEqual(default["number"], 1)
        self.assertEqual(
            [member["api_id"] for member in default["members"]],
            [
                "api_upstream_2",
                "api_upstream_1",
                "api_upstream_3",
                "api_upstream_12",
            ],
        )
        self.assertEqual(
            [member["order"] for member in default["members"]],
            [10, 20, 30, 40],
        )
        # 未勾选路由的节点只进公共池；非聊天类型即使勾选也不进默认组。
        member_ids = {member["api_id"] for member in default["members"]}
        self.assertNotIn("api_upstream_4", member_ids)
        self.assertNotIn("api_upstream_13", member_ids)
        self.assertIn(
            "api_upstream_13",
            {node["id"] for node in model["nodes"]},
        )
        # 连接信息与组策略严格分开：节点不带超时/重试/顺序，组不带 Key/地址。
        for node in model["nodes"]:
            self.assertNotIn("timeout", node)
            self.assertNotIn("retry", node)
            self.assertNotIn("order", node)
        for group in model["groups"]:
            self.assertNotIn("api_key", group)
            self.assertNotIn("base_url", group)

    def test_placeholder_default_slots_do_not_create_nodes(self):
        config = {
            f"upstream_{slot}": {
                "enabled": False,
                "api_type": "chat",
                "name": "SiliconFlow",
                "api_base": "https://api.siliconflow.cn/v1",
                "api_key": "",
                "model": "",
                "priority": slot * 10,
            }
            for slot in range(1, 51)
        }
        model, report = router_pool.migrate_legacy_config(config)
        self.assertEqual(model["nodes"], [])
        self.assertEqual(report["created_nodes"], [])
        self.assertIsNotNone(router_pool.default_group(model))

    def test_clean_install_default_group_uses_new_token_defaults(self):
        model, _ = router_pool.migrate_legacy_config({
            "max_input_chars": 262144, "max_output_tokens": 2048,
        })
        policy = router_pool.default_group(model)["policy"]
        self.assertEqual(policy["max_input_tokens"], 300_000)
        self.assertEqual(policy["max_output_tokens"], 100_000)

    def test_empty_route_still_creates_empty_default_group(self):
        config = {"upstream_1": legacy_upstream(1, enabled=False)}
        model, report = router_pool.migrate_legacy_config(config)
        default = router_pool.default_group(model)
        self.assertIsNotNone(default)
        self.assertEqual(default["id"], "group_1")
        self.assertEqual(default["members"], [])
        self.assertTrue(report["created_default_group"])
        self.assertTrue(report["warnings"])

    def test_incomplete_enabled_slot_stays_in_pool_but_not_default_group(self):
        config = legacy_config_50()
        config["upstream_2"]["api_key"] = ""
        model, _ = router_pool.migrate_legacy_config(config)
        self.assertFalse(router_pool.find_node(model, "api_upstream_2")["enabled"])
        self.assertNotIn(
            "api_upstream_2",
            {member["api_id"] for member in router_pool.default_group(model)["members"]},
        )

    def test_legacy_thinking_in_extra_body_is_preserved(self):
        raw = legacy_upstream(1)
        for extra in ('{"enable_thinking": true}', {"enable_thinking": True}):
            raw["extra_body"] = extra
            self.assertTrue(router_pool.legacy_node(1, raw)["enable_thinking"])
        raw["enable_thinking"] = False
        self.assertFalse(router_pool.legacy_node(1, raw)["enable_thinking"])

    def test_reasoning_effort_migrates_updates_and_normalizes(self):
        raw = legacy_upstream(1)
        self.assertEqual(router_pool.legacy_node(1, raw)["reasoning_effort"], "")
        for value in ("low", "medium", "high", " HIGH "):
            raw["reasoning_effort"] = value
            expected = value.strip().lower()
            self.assertEqual(
                router_pool.legacy_node(1, raw)["reasoning_effort"], expected
            )
        raw["reasoning_effort"] = "max"
        self.assertEqual(router_pool.legacy_node(1, raw)["reasoning_effort"], "")
        raw["reasoning_effort"] = "high"
        model, _ = router_pool.migrate_legacy_config({"upstream_1": raw})
        self.assertEqual(
            router_pool.find_node(model, "api_upstream_1")["reasoning_effort"], "high"
        )
        raw["reasoning_effort"] = "low"
        updated, _ = router_pool.migrate_legacy_config({"upstream_1": raw}, model)
        self.assertEqual(
            router_pool.find_node(updated, "api_upstream_1")["reasoning_effort"], "low"
        )
        raw.pop("reasoning_effort")
        cleared, _ = router_pool.migrate_legacy_config({"upstream_1": raw}, updated)
        self.assertEqual(
            router_pool.find_node(cleared, "api_upstream_1")["reasoning_effort"], ""
        )

    def test_default_policy_copies_legacy_global_values(self):
        model, _ = router_pool.migrate_legacy_config(legacy_config_50())
        policy = router_pool.default_group(model)["policy"]
        self.assertEqual(policy["per_try_timeout_seconds"], 45)
        self.assertEqual(policy["total_budget_seconds"], 100)
        self.assertEqual(policy["retry_count_per_node"], 1)
        self.assertEqual(policy["retry_interval_seconds"], 1.0)
        self.assertEqual(policy["max_nodes"], 4)
        self.assertEqual(policy["max_attempts"], 8)
        self.assertEqual(policy["max_input_chars"], 962144)
        self.assertEqual(policy["max_input_tokens"], 288643)
        self.assertEqual(policy["max_output_tokens"], 2048)
        self.assertEqual(policy["empty_response_degrade"], False)
        self.assertEqual(
            set(policy["retry_on"]), set(router_pool.ERROR_TOKENS)
        )
        self.assertEqual(
            set(policy["degrade_on"]), set(router_pool.ERROR_TOKENS)
        )

    def test_migration_is_idempotent_and_does_not_reset_order(self):
        config = legacy_config_50()
        model, _ = router_pool.migrate_legacy_config(config)
        default = router_pool.default_group(model)
        default["members"][0]["order"] = 5
        before = deepcopy(model)
        second, report = router_pool.migrate_legacy_config(config, model)
        self.assertEqual(second, before)
        self.assertEqual(report["created_nodes"], [])
        self.assertFalse(report["created_default_group"])
        self.assertEqual(
            [member["order"] for member in router_pool.default_group(second)["members"]],
            [5, 20, 30, 40],
        )

    def test_restart_only_adds_missing_nodes_and_keeps_groups(self):
        config = legacy_config_50()
        model, _ = router_pool.migrate_legacy_config(config)
        # 模拟用户新建了一个组。
        created = router_pool.create_group(model, "群聊主链")
        self.assertEqual(created["id"], "group_2")
        # 模拟旧配置新增一个槽位；再次迁移只补节点，不改默认组成员。
        config["upstream_14"] = legacy_upstream(14, enabled=True)
        second, report = router_pool.migrate_legacy_config(config, model)
        self.assertIn("api_upstream_14", report["created_nodes"])
        self.assertEqual(len(second["groups"]), 2)
        self.assertEqual(
            [member["api_id"] for member in router_pool.default_group(second)["members"]],
            [
                "api_upstream_2",
                "api_upstream_1",
                "api_upstream_3",
                "api_upstream_12",
            ],
        )
        self.assertIn("api_upstream_14", {node["id"] for node in second["nodes"]})

    def test_model_file_has_key_refs_and_backup_is_private(self):
        config = legacy_config_50()
        with tempfile.TemporaryDirectory() as tmp:
            model, _ = router_pool.load_or_migrate(config, tmp, persist=True)
            model_text = (Path(tmp) / "router_model.json").read_text(encoding="utf-8")
            self.assertNotIn("sk-test-fixture", model_text)
            node = router_pool.find_node(model, "api_upstream_1")
            self.assertEqual(
                node["api_key_ref"], "config://upstream_1.api_key"
            )
            backups = list((Path(tmp) / "backups").glob("legacy_config_backup_*.json"))
            self.assertEqual(len(backups), 1)
            backup_text = backups[0].read_text(encoding="utf-8")
            self.assertIn("sk-test-fixture-1", backup_text)
            self.assertEqual(stat.S_IMODE(os.stat(backups[0]).st_mode), 0o600)
            self.assertEqual(
                stat.S_IMODE(os.stat(Path(tmp) / "router_model.json").st_mode),
                0o600,
            )
            # 第二次加载不应再生成备份。
            router_pool.load_or_migrate(config, tmp, persist=True)
            self.assertEqual(
                len(list((Path(tmp) / "backups").glob("legacy_config_backup_*.json"))),
                1,
            )


    def test_key_resolver_is_centralized_and_versioned(self):
        config = legacy_config_50()
        model, _ = router_pool.migrate_legacy_config(config)
        node = router_pool.find_node(model, "api_upstream_1")
        resolver_v1 = router_pool.ApiKeyResolver(
            config, model["key_storage_version"]
        )
        self.assertEqual(resolver_v1.resolve(node), "sk-test-fixture-1")
        inline_node = {"id": "api_inline", "api_key": "sk-test-inline"}
        resolver_v2 = router_pool.ApiKeyResolver(
            config, router_pool.KEY_STORAGE_INLINE
        )
        self.assertEqual(resolver_v2.resolve(inline_node), "sk-test-inline")
        self.assertEqual(router_pool.ApiKeyResolver(config, 1).resolve(inline_node), "")
        with self.assertRaises(ValueError):
            router_pool.ApiKeyResolver(config, 99).resolve(node)


class GroupModelTests(unittest.TestCase):
    def setUp(self):
        self.model, _ = router_pool.migrate_legacy_config(legacy_config_50())

    def test_deleted_group_number_does_not_redirect_saved_provider_choices(self):
        old = router_pool.create_group(self.model, "旧组")
        router_pool.delete_group(self.model, old["id"])
        restored, _ = router_pool.migrate_legacy_config(legacy_config_50(), self.model)
        new = router_pool.create_group(restored, "新组")
        self.assertEqual(new["number"], old["number"] + 1)

    def test_removing_node_clears_schedule_and_protects_default_api(self):
        group = router_pool.create_group(self.model, "夜间", "time_slot")
        router_pool.update_group(self.model, group["id"], {
            "default_api_id": "api_upstream_1",
            "schedule": [{
                "api_id": "api_upstream_2", "start": "22:00", "end": "04:00",
                "enabled": True,
            }],
        })
        with self.assertRaisesRegex(ValueError, "夜间"):
            router_pool.validate_legacy_node_removal(self.model, {1})
        router_pool.validate_legacy_node_removal(self.model, {2})
        router_pool.remove_legacy_nodes(self.model, {2})
        self.assertEqual(group["schedule"], [])
        self.assertEqual(group["default_api_id"], "api_upstream_1")

    def test_group_number_auto_increment_and_many_to_many(self):
        first = router_pool.create_group(self.model, "群聊主链")
        second = router_pool.create_group(self.model, "视觉备用")
        self.assertEqual(first["number"], 2)
        self.assertEqual(first["id"], "group_2")
        self.assertEqual(second["number"], 3)
        router_pool.add_member(self.model, "group_2", "api_upstream_1")
        router_pool.add_member(self.model, "group_2", "api_upstream_2")
        router_pool.add_member(self.model, "group_3", "api_upstream_1")
        self.assertEqual(
            [row["api_id"] for row in first["members"]],
            ["api_upstream_1", "api_upstream_2"],
        )
        self.assertEqual(
            [row["order"] for row in first["members"]],
            [10, 20],
        )
        groups = router_pool.groups_for_node(self.model, "api_upstream_1")
        self.assertEqual(
            {group["id"] for group in groups}, {"group_1", "group_2", "group_3"}
        )

    def test_default_group_cannot_rename_or_delete(self):
        with self.assertRaises(ValueError):
            router_pool.update_group(
                self.model, "group_1", {"name": "改名"}
            )
        with self.assertRaises(ValueError):
            router_pool.delete_group(self.model, "group_1")
        # 默认组策略和成员仍可编辑。
        updated = router_pool.update_group(
            self.model, "group_1", {"policy": {"per_try_timeout_seconds": 30}}
        )
        self.assertEqual(updated["policy"]["per_try_timeout_seconds"], 30)

    def test_member_order_and_duplicate_validation(self):
        router_pool.create_group(self.model, "群聊主链")
        with self.assertRaises(ValueError):
            router_pool.update_group(self.model, "group_2", {
                "members": [
                    {"api_id": "api_upstream_1", "order": 10},
                    {"api_id": "api_upstream_2", "order": 10},
                ]
            })
        with self.assertRaises(ValueError):
            router_pool.update_group(self.model, "group_2", {
                "members": [
                    {"api_id": "api_upstream_1", "order": 10},
                    {"api_id": "api_upstream_1", "order": 20},
                ]
            })
        with self.assertRaises(ValueError):
            router_pool.update_group(self.model, "group_2", {
                "members": [{"api_id": "api_missing", "order": 10}]
            })

    def test_group_type_cannot_switch_after_creation(self):
        group = router_pool.create_group(self.model, "群聊主链")
        with self.assertRaises(ValueError):
            router_pool.update_group(self.model, group["id"], {"type": "time_slot"})
        self.assertEqual(
            router_pool.find_group(self.model, group["id"])["type"], "standard"
        )

    def test_time_slot_group_requires_default_and_rejects_overlap(self):
        group = router_pool.create_group(self.model, "白天/夜间", "time_slot")
        self.assertEqual(group["type"], "time_slot")
        self.assertIn("per_try_timeout_seconds", group["policy"])
        with self.assertRaises(ValueError):
            router_pool.update_group(self.model, group["id"], {
                "schedule": [{
                    "api_id": "api_upstream_1",
                    "start": "08:00",
                    "end": "20:00",
                }]
            })
        updated = router_pool.update_group(self.model, group["id"], {
            "default_api_id": "api_upstream_2",
            "timezone_mode": "offset",
            "timezone_offset_minutes": 480,
            "schedule": [
                {
                    "id": "slot_1",
                    "api_id": "api_upstream_1",
                    "start": "08:00",
                    "end": "20:00",
                    "days": [],
                }
            ],
        })
        self.assertEqual(updated["default_api_id"], "api_upstream_2")
        self.assertEqual(updated["timezone_mode"], "offset")
        self.assertEqual(updated["timezone_offset_minutes"], 480)
        self.assertEqual(updated["schedule"][0]["start"], "08:00")
        with self.assertRaises(ValueError) as overlap:
            router_pool.update_group(self.model, group["id"], {
                "schedule": [
                    {"id": "a", "api_id": "api_upstream_1", "start": "08:00", "end": "20:00"},
                    {"id": "b", "api_id": "api_upstream_2", "start": "09:00", "end": "10:00"},
                ]
            })
        self.assertIn("时段重叠", str(overlap.exception))
        # 跨天时段允许保存。
        cross_day = router_pool.update_group(self.model, group["id"], {
            "schedule": [{
                "id": "a", "api_id": "api_upstream_1",
                "start": "22:00", "end": "06:00",
            }]
        })
        self.assertEqual(cross_day["schedule"][0]["end"], "06:00")
        # 跨午夜的区间参与重叠检测。
        with self.assertRaises(ValueError) as cross_midnight_overlap:
            router_pool.update_group(self.model, group["id"], {
                "schedule": [
                    {"id": "a", "api_id": "api_upstream_1", "start": "22:00", "end": "06:00"},
                    {"id": "b", "api_id": "api_upstream_2", "start": "05:00", "end": "07:00"},
                ]
            })
        self.assertIn("时段重叠", str(cross_midnight_overlap.exception))
        # 相邻边界不算重叠；24:00 作为结束时间合法。
        adjacent = router_pool.update_group(self.model, group["id"], {
            "schedule": [
                {"id": "a", "api_id": "api_upstream_1", "start": "22:00", "end": "06:00"},
                {"id": "b", "api_id": "api_upstream_2", "start": "06:00", "end": "08:00"},
            ]
        })
        self.assertEqual(adjacent["schedule"][1]["start"], "06:00")
        # 24:00 作为结束时间合法，且全天时段与任何启用时段重叠。
        full_day = router_pool.update_group(self.model, group["id"], {
            "schedule": [
                {"id": "a", "api_id": "api_upstream_1", "start": "00:00", "end": "24:00"},
            ]
        })
        self.assertEqual(full_day["schedule"][0]["end"], "24:00")
        with self.assertRaises(ValueError):
            router_pool.update_group(self.model, group["id"], {
                "schedule": [
                    {"id": "a", "api_id": "api_upstream_1", "start": "00:00", "end": "24:00"},
                    {"id": "b", "api_id": "api_upstream_2", "start": "09:00", "end": "10:00"},
                ]
            })
        with self.assertRaises(ValueError):
            router_pool.update_group(self.model, group["id"], {
                "schedule": [
                    {"api_id": "api_upstream_1", "start": "24:00", "end": "24:00"}
                ]
            })
        with self.assertRaises(ValueError):
            router_pool.update_group(self.model, group["id"], {
                "schedule": [{"api_id": "api_upstream_1", "start": "25:00", "end": "26:00"}]
            })

    def test_remove_legacy_node_cleans_group_members(self):
        router_pool.remove_legacy_nodes(self.model, {1})
        self.assertIsNone(router_pool.find_node(self.model, "api_upstream_1"))
        default = router_pool.default_group(self.model)
        self.assertNotIn(
            "api_upstream_1",
            {member["api_id"] for member in default["members"]},
        )


class SchemaTests(unittest.TestCase):
    def test_reasoning_effort_is_declared_for_all_upstream_slots(self):
        schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        for slot in range(1, 51):
            field = schema[f"upstream_{slot}"]["items"]["reasoning_effort"]
            self.assertEqual(field["type"], "string")
            self.assertEqual(field["default"], "")
            self.assertEqual(field["options"], ["", "low", "medium", "high"])


if __name__ == "__main__":
    unittest.main()
