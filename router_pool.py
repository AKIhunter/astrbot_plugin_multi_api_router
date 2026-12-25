"""公共池 API 与路由组的数据模型、迁移和校验。

本模块只处理纯数据，不依赖 AstrBot，便于离线测试。连接信息（Base URL、
Key 引用、模型、能力）放在 ``nodes``；超时、重试、降级、预算和排序只放在
``groups``。旧 ``upstream_N`` 配置通过 ``migrate_legacy_config`` 读成节点和
默认组，旧配置本身不修改。
"""

from __future__ import annotations

import json
import re
import tempfile
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

SCHEMA_VERSION = 2
MIGRATION_VERSION = 1
KEY_STORAGE_VERSION = 1
KEY_STORAGE_CONFIG_REF = 1
KEY_STORAGE_INLINE = 2
MODEL_FILENAME = "router_model.json"
BACKUP_DIRNAME = "backups"

DEFAULT_GROUP_NAME = "默认路由"
DEFAULT_GROUP_NUMBER = 1
LEGACY_DEFAULT_INPUT_CHARS = 256 * 1024
LEGACY_DEFAULT_OUTPUT_TOKENS = 2048
GROUP_STANDARD = "standard"
GROUP_TIME_SLOT = "time_slot"
GROUP_TYPES = {GROUP_STANDARD, GROUP_TIME_SLOT}
TIMEZONE_MODE_LOCAL = "local"
TIMEZONE_MODE_OFFSET = "offset"
TIMEZONE_MODES = {TIMEZONE_MODE_LOCAL, TIMEZONE_MODE_OFFSET}
# Sunday is 0, matching the existing weekday controls.
ALL_WEEKDAYS = tuple(range(7))

CHAT_COMPATIBLE_TYPES = {"chat", "image_to_text", "multimodal"}
API_TYPE_LABELS = {
    "chat": "聊天",
    "image_generation": "文/生图",
    "image_to_text": "图转文",
    "embedding": "Embedding",
    "rerank": "Rerank",
    "stt": "STT",
    "tts": "TTS",
    "asr": "ASR",
    "multimodal": "多模态",
}

# 与 main.py 的 CAPABILITY_* 保持一致；这里独立一份，避免数据层反向依赖宿主。
CAPABILITY_KEYS = ("text", "image", "audio", "tool_use")
API_TYPE_CAPABILITIES = {
    "chat": {"text": True, "image": False, "audio": False, "tool_use": True},
    "image_generation": {"text": True, "image": False, "audio": False, "tool_use": False},
    "image_to_text": {"text": True, "image": True, "audio": False, "tool_use": False},
    "embedding": {"text": True, "image": False, "audio": False, "tool_use": False},
    "rerank": {"text": True, "image": False, "audio": False, "tool_use": False},
    "stt": {"text": False, "image": False, "audio": True, "tool_use": False},
    "tts": {"text": False, "image": False, "audio": True, "tool_use": False},
    "asr": {"text": False, "image": False, "audio": True, "tool_use": False},
}
CAPABILITY_EDITABLE_TYPES = {"multimodal"}
REASONING_EFFORT_VALUES = ("low", "medium", "high")
SYSTEM_PROMPT_FIELDS = frozenset({"system_prompt_enabled", "system_prompt"})
SYSTEM_PROMPT_MAX_LENGTH = 20_000
DEFAULT_MULTIMODAL_CAPABILITIES = {
    "text": True,
    "image": True,
    "audio": False,
    "tool_use": True,
}

# 错误分类 token 覆盖 main.py 里 classify() 的全部结果；默认组复制旧行为，
# 两份列表都覆盖全部 token，但运行时会继续遵守旧 disposition，认证/额度不会
# 因为出现在 retry_on 里就被原地重试。
ERROR_TOKENS = (
    "timeout",
    "connection",
    "5xx",
    "429",
    "auth",
    "quota",
    "not_found",
    "invalid_request",
    "client",
    "config",
    "unknown",
)
ALL_ERROR_TOKENS = list(ERROR_TOKENS)
CATEGORY_TO_TOKEN = {
    "timeout": "timeout",
    "connection_error": "connection",
    "http_5xx": "5xx",
    "http_429": "429",
    "authentication_error": "auth",
    "quota_exhausted": "quota",
    "not_found": "not_found",
    "invalid_request": "invalid_request",
    "client_error": "client",
    "configuration_error": "config",
    "model_execution_error": "unknown",
}

# 新组默认值：只作为创建新组时的起点，不是针对生产流量调过的定值。
NEW_GROUP_POLICY_DEFAULTS = {
    "per_try_timeout_seconds": 35,
    "total_budget_seconds": 100,
    "retry_count_per_node": 1,
    "retry_interval_seconds": 1.0,
    "max_nodes": 3,
    "max_attempts": 4,
    "retry_on": list(ALL_ERROR_TOKENS),
    "degrade_on": list(ALL_ERROR_TOKENS),
    "max_input_chars": 262144,
    "max_input_tokens": 300_000,
    "max_output_tokens": 100_000,
    "empty_response_degrade": False,
}
POLICY_INT_BOUNDS = {
    "per_try_timeout_seconds": (1, 600),
    "total_budget_seconds": (1, 600),
    "retry_count_per_node": (0, 5),
    "max_nodes": (1, 50),
    "max_attempts": (1, 100),
    "max_input_chars": (1000, 2_000_000),
    "max_input_tokens": (1000, 2_000_000),
    "max_output_tokens": (1, 131072),
}
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
END_TIME_RE = re.compile(r"^(24:00|([01]\d|2[0-3]):([0-5]\d))$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        parsed = default
    return max(low, min(high, parsed))


def _bounded_float(value: Any, default: float, low: float, high: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        parsed = default
    return max(low, min(high, parsed))


def empty_model() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "migration_version": 0,
        "key_storage_version": KEY_STORAGE_VERSION,
        "default_group_id": "",
        "nodes": [],
        "groups": [],
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }


def _safe_text(value: Any, limit: int = 2048) -> str:
    return str(value or "").strip()[:limit]


def normalize_reasoning_effort(value: Any) -> str:
    """归一化节点思考强度；留空或未知值均视为未设置。"""
    text = _safe_text(value, 16).lower()
    return text if text in REASONING_EFFORT_VALUES else ""


def legacy_slot_has_data(raw: Any) -> bool:
    """判断槽位是否真的有用户配置。

    AstrBot 会把缺失的 upstream_N 补齐成带默认名称/Base 的占位对象；
    只有 Key 或模型非空时才说明用户真的配置过，不能把占位默认值迁进
    公共池。
    """
    if not isinstance(raw, Mapping):
        return False
    return bool(
        str(raw.get("api_key") or "").strip()
        or str(raw.get("model") or "").strip()
    )


def _raw_complete(raw: Any) -> bool:
    return isinstance(raw, Mapping) and all(
        str(raw.get(key) or "").strip() for key in ("api_base", "api_key", "model")
    )


def _legacy_api_type(raw: Mapping) -> str:
    api_type = str(raw.get("api_type") or "chat").strip().lower()
    return api_type if api_type in API_TYPE_LABELS else "chat"


def _legacy_route_enabled(raw: Mapping) -> bool:
    """与 main.MultiApiRouterProvider._route_enabled 同口径。"""
    if not isinstance(raw, Mapping):
        return False
    if "route_enabled" in raw:
        return bool(raw.get("route_enabled"))
    if "enabled" in raw:
        return bool(raw.get("enabled"))
    return _raw_complete(raw)


def legacy_capability_flags(raw: Mapping) -> dict:
    source = raw if isinstance(raw, Mapping) else {}
    api_type = _legacy_api_type(source)
    if api_type in CAPABILITY_EDITABLE_TYPES:
        flags = {}
        for key in CAPABILITY_KEYS:
            field = {
                "text": "supports_text",
                "image": "supports_image",
                "audio": "supports_audio",
                "tool_use": "supports_tools",
            }[key]
            flags[key] = bool(source.get(field, DEFAULT_MULTIMODAL_CAPABILITIES[key]))
        return flags
    flags = dict(API_TYPE_CAPABILITIES.get(api_type, API_TYPE_CAPABILITIES["chat"]))
    if api_type in CHAT_COMPATIBLE_TYPES:
        flags["tool_use"] = bool(source.get("supports_tools", True))
    else:
        flags["tool_use"] = False
    return flags


def _parse_extra_body(raw: Mapping) -> dict:
    extra = raw.get("extra_body")
    if isinstance(extra, str):
        text = extra.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return dict(extra) if isinstance(extra, dict) else {}


def _valid_prompt_unicode(text: str) -> bool:
    # JSON can decode lone surrogate escapes that cannot be persisted as UTF-8.
    return not any("\ud800" <= char <= "\udfff" for char in text)


def node_system_prompt(node: Mapping) -> dict:
    """Normalize private node settings, failing closed on incompatible data."""
    text = node.get("system_prompt")
    api_type = node.get("api_type")
    if (
        not isinstance(text, str)
        or len(text) > SYSTEM_PROMPT_MAX_LENGTH
        or not text.strip()
        or not _valid_prompt_unicode(text)
    ):
        text = ""
    return {
        "system_prompt_enabled": (
            node.get("system_prompt_enabled") is True
            and bool(text)
            and isinstance(api_type, str)
            and api_type in CHAT_COMPATIBLE_TYPES
            and "messages" not in _parse_extra_body(node)
        ),
        "system_prompt": text,
    }


def validate_node_system_prompt(
    payload: Mapping, previous: Mapping, upstream: Mapping,
) -> dict:
    """Merge only submitted fields and validate against the resulting upstream."""
    if "system_prompt_enabled" in payload and not isinstance(
        payload["system_prompt_enabled"], bool
    ):
        raise ValueError("节点提示词开关必须是布尔值")
    if "system_prompt" in payload:
        text = payload["system_prompt"]
        if not isinstance(text, str):
            raise ValueError("节点提示词必须是字符串")
        if len(text) > SYSTEM_PROMPT_MAX_LENGTH:
            raise ValueError(f"节点提示词最多 {SYSTEM_PROMPT_MAX_LENGTH} 个 Unicode 字符")
        if not _valid_prompt_unicode(text):
            raise ValueError("节点提示词必须是有效的 Unicode 文本")
    settings = node_system_prompt(previous)
    settings.update({key: payload[key] for key in SYSTEM_PROMPT_FIELDS if key in payload})
    prospective = {
        **settings,
        "api_type": upstream.get("api_type"),
        "extra_body": upstream.get("extra_body"),
    }
    if (
        settings["system_prompt_enabled"]
        and settings["system_prompt"].strip()
        and prospective["api_type"] in CHAT_COMPATIBLE_TYPES
        and "messages" in _parse_extra_body(upstream)
    ):
        raise ValueError("节点提示词注入与自定义请求参数 messages 不能同时使用")
    return node_system_prompt(prospective)


def _legacy_priority(raw: Mapping, slot: int) -> int:
    return _bounded_int(raw.get("priority"), slot * 10, -10000, 10000)


def legacy_node(slot: int, raw: Mapping) -> dict:
    """把旧槽位读成稳定节点；Key 只存引用，不复制明文。"""
    api_type = _legacy_api_type(raw)
    name = (
        _safe_text(raw.get("name"), 80)
        or _safe_text(raw.get("model"), 256)
        or f"API {slot}"
    )
    capabilities = legacy_capability_flags(raw)
    extra_body = _parse_extra_body(raw)
    enable_thinking = bool(raw.get("enable_thinking", extra_body.get("enable_thinking", False)))
    reasoning_effort = normalize_reasoning_effort(raw.get("reasoning_effort"))
    return {
        "id": f"api_upstream_{slot}",
        "name": name,
        "api_type": api_type,
        "base_url": _safe_text(raw.get("api_base")),
        "api_key_ref": f"config://upstream_{slot}.api_key",
        "model": _safe_text(raw.get("model"), 256),
        "capabilities": [key for key in CAPABILITY_KEYS if capabilities.get(key)],
        "enabled": _raw_complete(raw),
        "legacy_slot": slot,
        "extra_body": extra_body,
        "enable_thinking": enable_thinking,
        "reasoning_effort": reasoning_effort,
        "system_prompt_enabled": False,
        "system_prompt": "",
    }


def default_group_policy(config: Mapping | None) -> dict:
    """默认组完整复制旧全局值，避免 multi_api_router 行为突变。"""
    cfg = config if isinstance(config, Mapping) else {}
    per_try = _bounded_int(cfg.get("request_timeout_seconds"), 45, 5, 600)
    total = _bounded_int(cfg.get("route_timeout_seconds"), 90, 5, 600)
    retry = _bounded_int(cfg.get("upstream_retry_count"), 1, 0, 5)
    max_nodes = _bounded_int(cfg.get("max_attempts"), 3, 1, 5)
    max_input_chars = _bounded_int(
        cfg.get("max_input_chars"), LEGACY_DEFAULT_INPUT_CHARS, 1000, 2_000_000
    )
    return {
        "per_try_timeout_seconds": per_try,
        "total_budget_seconds": total,
        "retry_count_per_node": retry,
        "retry_interval_seconds": _bounded_float(
            cfg.get("retry_interval_seconds"), 1.0, 0, 3600
        ),
        "max_nodes": max_nodes,
        "max_attempts": max(1, max_nodes * (retry + 1)),
        "retry_on": list(ALL_ERROR_TOKENS),
        "degrade_on": list(ALL_ERROR_TOKENS),
        "max_input_chars": max_input_chars,
        # 旧全局只有字符上限；按 AstrBot 的粗粒度估算换成一个 token 上限。
        "max_input_tokens": (
            max(1000, int(max_input_chars * 0.3)) if "max_input_chars" in cfg
            else NEW_GROUP_POLICY_DEFAULTS["max_input_tokens"]
        ),
        "max_output_tokens": _bounded_int(
            cfg.get("max_output_tokens"), NEW_GROUP_POLICY_DEFAULTS["max_output_tokens"], 1, 131072
        ),
        "empty_response_degrade": False,
    }


def new_group_policy() -> dict:
    return deepcopy(NEW_GROUP_POLICY_DEFAULTS)


def _node_id_set(model: Mapping) -> dict[str, dict]:
    return {
        str(node.get("id")): node
        for node in model.get("nodes") or []
        if isinstance(node, dict) and node.get("id")
    }


def find_group(model: Mapping, group_id: str) -> dict | None:
    for group in model.get("groups") or []:
        if isinstance(group, dict) and str(group.get("id")) == group_id:
            return group
    return None


def find_node(model: Mapping, node_id: str) -> dict | None:
    for node in model.get("nodes") or []:
        if isinstance(node, dict) and str(node.get("id")) == node_id:
            return node
    return None


def default_group(model: Mapping) -> dict | None:
    group_id = str(model.get("default_group_id") or "")
    if group_id:
        group = find_group(model, group_id)
        if group is not None:
            return group
    for group in model.get("groups") or []:
        if isinstance(group, dict) and group.get("default"):
            return group
    return None


def next_group_number(model: Mapping) -> int:
    numbers = [
        int(group.get("number") or 0)
        for group in model.get("groups") or []
        if isinstance(group, dict)
    ]
    return max(
        DEFAULT_GROUP_NUMBER, int(model.get("last_group_number") or 0), *numbers
    ) + 1


def group_provider_id(group: Mapping) -> str:
    return f"multi_api_router:group_{int(group.get('number') or 0)}"


def node_provider_id(node: Mapping) -> str:
    return f"multi_api_router:{str(node.get('id') or '').strip()}"


def groups_for_node(model: Mapping, node_id: str) -> list[dict]:
    result = []
    for group in model.get("groups") or []:
        if not isinstance(group, dict):
            continue
        in_members = any(
            isinstance(member, dict) and str(member.get("api_id")) == node_id
            for member in group.get("members") or []
        )
        in_schedule = any(
            isinstance(item, dict) and str(item.get("api_id")) == node_id
            for item in group.get("schedule") or []
        )
        is_default_for_slot = str(group.get("default_api_id") or "") == node_id
        if in_members or in_schedule or is_default_for_slot:
            result.append({
                "id": group.get("id"),
                "number": group.get("number"),
                "name": group.get("name"),
                "type": group.get("type"),
            })
    return result


def _resolve_config_ref(node: Mapping, config: Mapping | None) -> str:
    """解析 v1 的 config://upstream_N.api_key 引用。"""
    ref = _safe_text(node.get("api_key_ref"))
    if not ref.startswith("config://"):
        return ""
    target = ref[len("config://"):]
    slot_text, _, field = target.partition(".")
    match = re.fullmatch(r"upstream_(\d+)", slot_text)
    if not match:
        return ""
    slot = int(match.group(1))
    raw = (config or {}).get(f"upstream_{slot}")
    if not isinstance(raw, Mapping):
        return ""
    key_name = field or "api_key"
    return _safe_text(raw.get(key_name), 2048)


class ApiKeyResolver:
    """统一密钥读取层。

    v1 只读取旧配置引用，不复制明文；后续可以在这里整体切换到复制/加密
    存储，而不改 Provider 与迁移逻辑。解析结果只用于构造上游客户端，不打
    印、不写日志、不回传页面。
    """

    def __init__(
        self,
        config: Mapping | None,
        storage_version: int | None = KEY_STORAGE_VERSION,
    ):
        self.config = config if isinstance(config, Mapping) else {}
        try:
            self.storage_version = int(
                storage_version if storage_version is not None else KEY_STORAGE_VERSION
            )
        except (TypeError, ValueError):
            self.storage_version = KEY_STORAGE_VERSION

    def resolve(self, node: Mapping) -> str:
        if self.storage_version == KEY_STORAGE_CONFIG_REF:
            return _resolve_config_ref(node, self.config)
        if self.storage_version == KEY_STORAGE_INLINE:
            return _safe_text(node.get("api_key"))
        raise ValueError(
            f"不支持的 key_storage_version: {self.storage_version}"
        )


def resolve_api_key(node: Mapping, config: Mapping | None) -> str:
    """兼容旧调用名；新代码统一使用 ApiKeyResolver。"""
    return ApiKeyResolver(config).resolve(node)


def _route_member_order(node: Mapping, slot_priority: Mapping[int, int]) -> tuple:
    slot = int(node.get("legacy_slot") or 0)
    return (slot_priority.get(slot, slot * 10), slot)


def migrate_legacy_config(
    config: Mapping | None,
    existing_model: Mapping | None = None,
) -> tuple[dict, dict]:
    """把旧配置合并成新模型，幂等且不删除已有节点/组成员。

    只有首次迁移会生成默认组成员；后续只补缺失节点，不重复建组、不重置
    成员顺序。旧配置的勾选状态由 main 的 ``_route_enabled`` 同口径读取。
    """
    cfg = config if isinstance(config, Mapping) else {}
    model = deepcopy(existing_model) if isinstance(existing_model, Mapping) else empty_model()
    model.setdefault("schema_version", SCHEMA_VERSION)
    model.setdefault("migration_version", 0)
    try:
        storage_version = int(model.get("key_storage_version", KEY_STORAGE_VERSION))
    except (TypeError, ValueError):
        storage_version = KEY_STORAGE_VERSION
    if storage_version not in {KEY_STORAGE_CONFIG_REF, KEY_STORAGE_INLINE}:
        storage_version = KEY_STORAGE_VERSION
    model["key_storage_version"] = storage_version
    model.setdefault("nodes", [])
    model.setdefault("groups", [])
    model["nodes"] = [
        node for node in model["nodes"] if isinstance(node, dict) and node.get("id")
    ]
    model["groups"] = [
        group for group in model["groups"] if isinstance(group, dict) and group.get("id")
    ]
    nodes_by_id = _node_id_set(model)
    report = {
        "migrated": False,
        "created_nodes": [],
        "created_default_group": False,
        "default_group_id": "",
        "member_count": 0,
        "route_enabled_count": 0,
        "public_only_count": 0,
        "warnings": [],
    }

    priority: dict[int, int] = {}
    routed_nodes: list[dict] = []
    for slot in range(1, 51):
        raw = cfg.get(f"upstream_{slot}")
        if not legacy_slot_has_data(raw):
            continue
        node = legacy_node(slot, raw)
        priority[slot] = _legacy_priority(raw, slot)
        api_type = str(node.get("api_type") or "chat")
        if node["enabled"] and _legacy_route_enabled(raw) and api_type in CHAT_COMPATIBLE_TYPES:
            routed_nodes.append(node)
        existing = nodes_by_id.get(node["id"])
        if existing is None:
            model["nodes"].append(node)
            nodes_by_id[node["id"]] = node
            report["created_nodes"].append(node["id"])
        else:
            # 旧配置是兼容槽位的连接信息来源；保留节点上的其他扩展字段。
            for key in (
                "name", "api_type", "base_url", "api_key_ref", "model",
                "enabled", "legacy_slot", "extra_body", "enable_thinking",
                "reasoning_effort",
            ):
                existing[key] = node[key]
            if not existing.get("capabilities_customized"):
                existing["capabilities"] = node["capabilities"]

    # Prompt fields belong to the private model, never to legacy plugin config slots.
    for node in model["nodes"]:
        node.update(node_system_prompt(node))

    current_default = default_group(model)
    if current_default is None:
        used_numbers = {
            int(group.get("number") or 0)
            for group in model["groups"]
        }
        number = DEFAULT_GROUP_NUMBER
        while number in used_numbers:
            number += 1
        group_id = f"group_{number}"
        members = []
        if int(model.get("migration_version") or 0) < MIGRATION_VERSION:
            ordered = sorted(
                routed_nodes,
                key=lambda item: _route_member_order(item, priority),
            )
            members = [
                {
                    "api_id": node["id"],
                    "order": (index + 1) * 10,
                    "enabled": True,
                }
                for index, node in enumerate(ordered)
            ]
        policy = default_group_policy(cfg)
        if not model["nodes"]:
            # 宿主会给新安装补上旧全局默认值。空配置的默认组与新建组使用
            # 相同的 token 默认值；如有用户调整过的值，仍按旧配置迁移。
            if policy["max_input_chars"] == LEGACY_DEFAULT_INPUT_CHARS:
                policy["max_input_tokens"] = NEW_GROUP_POLICY_DEFAULTS["max_input_tokens"]
            if policy["max_output_tokens"] == LEGACY_DEFAULT_OUTPUT_TOKENS:
                policy["max_output_tokens"] = NEW_GROUP_POLICY_DEFAULTS["max_output_tokens"]
        current_default = {
            "id": group_id,
            "number": number,
            "name": DEFAULT_GROUP_NAME,
            "type": GROUP_STANDARD,
            "default": True,
            "members": members,
            "policy": policy,
            "schedule": [],
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        model["groups"].append(current_default)
        report["created_default_group"] = True
    else:
        # 默认组必须且只能有一个；禁止改名/删除由写入接口继续保证。
        for group in model["groups"]:
            if group is not current_default:
                group["default"] = False
        current_default["default"] = True
        current_default["type"] = GROUP_STANDARD
        current_default["name"] = DEFAULT_GROUP_NAME
        current_default.setdefault("members", [])
        current_default.setdefault("policy", default_group_policy(cfg))
        current_default.setdefault("schedule", [])
    model["default_group_id"] = str(current_default["id"])
    report["default_group_id"] = str(current_default["id"])

    if int(model.get("migration_version") or 0) < MIGRATION_VERSION:
        model["migration_version"] = MIGRATION_VERSION
        report["migrated"] = True
    model["schema_version"] = SCHEMA_VERSION
    model["updated_at"] = _now_iso()

    routed_ids = {node["id"] for node in routed_nodes}
    report["route_enabled_count"] = len(routed_ids)
    report["member_count"] = len(current_default.get("members") or [])
    report["public_only_count"] = max(
        0,
        len(model["nodes"]) - len(
            {
                str(member.get("api_id"))
                for member in current_default.get("members") or []
                if isinstance(member, dict)
            }
        ),
    )
    if not routed_ids:
        report["warnings"].append("没有 API 勾选参与路由；默认路由组保持为空。")
    return model, report


def _write_private_file(path: Path, payload: str, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False,
    ) as handle:
        tmp = Path(handle.name)
        try:
            handle.write(payload)
            handle.close()
            tmp.chmod(mode)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    return path


def backup_legacy_config(config: Mapping, data_dir: str | Path) -> Path:
    """迁移前备份旧配置，包含密钥，文件权限固定 0600。"""
    directory = Path(data_dir)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = directory / BACKUP_DIRNAME / f"legacy_config_backup_{timestamp}.json"
    suffix = 1
    while path.exists():
        path = directory / BACKUP_DIRNAME / (
            f"legacy_config_backup_{timestamp}_{suffix}.json"
        )
        suffix += 1
    return _write_private_file(
        path,
        json.dumps(config, ensure_ascii=False, indent=2, default=str),
    )


def model_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / MODEL_FILENAME


def load_model(data_dir: str | Path) -> dict | None:
    path = model_path(data_dir)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        try:
            path.replace(path.with_name(f"{MODEL_FILENAME}.corrupt-{stamp}"))
        except OSError:
            pass
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("nodes"), list):
        return None
    return payload


def save_model(model: Mapping, data_dir: str | Path, *, backup: bool = True) -> Path:
    """原子写入模型；已有文件先滚动备份到 router_model.json.bak。"""
    path = model_path(data_dir)
    if backup and path.exists():
        try:
            backup_path = path.with_suffix(path.suffix + ".bak")
            _write_private_file(backup_path, path.read_text(encoding="utf-8"))
        except OSError:
            pass
    payload = json.dumps(model, ensure_ascii=False, indent=2, default=str)
    return _write_private_file(path, payload)


def load_or_migrate(
    config: Mapping | None,
    data_dir: str | Path,
    *,
    persist: bool = True,
) -> tuple[dict, dict]:
    existing = load_model(data_dir)
    model, report = migrate_legacy_config(config, existing)
    if not persist:
        return model, report
    first_migration = existing is None or int(
        existing.get("migration_version") or 0
    ) < MIGRATION_VERSION
    if first_migration and isinstance(config, Mapping):
        backup_legacy_config(config, data_dir)
    if existing is None or model != existing:
        save_model(model, data_dir)
    return model, report


def validate_policy(payload: Mapping | None, base: Mapping | None = None) -> dict:
    source = payload if isinstance(payload, Mapping) else {}
    policy = new_group_policy()
    if isinstance(base, Mapping):
        policy.update(deepcopy(base))
    for key, (low, high) in POLICY_INT_BOUNDS.items():
        current = _bounded_int(policy.get(key), NEW_GROUP_POLICY_DEFAULTS[key], low, high)
        policy[key] = _bounded_int(source.get(key), current, low, high)
    if "retry_interval_seconds" in source:
        policy["retry_interval_seconds"] = _bounded_float(
            source["retry_interval_seconds"],
            float(policy.get("retry_interval_seconds", 1.0)),
            0,
            3600,
        )
    else:
        policy["retry_interval_seconds"] = _bounded_float(
            policy.get("retry_interval_seconds"), 1.0, 0, 3600
        )
    for key in ("retry_on", "degrade_on"):
        value = source.get(key, policy.get(key))
        if not isinstance(value, list):
            raise ValueError(f"{key} 必须是数组")
        normalized = []
        for item in value:
            token = str(item or "").strip()
            if token not in ERROR_TOKENS:
                raise ValueError(f"{key} 含不支持的错误类型: {token}")
            if token not in normalized:
                normalized.append(token)
        policy[key] = normalized
    if "empty_response_degrade" in source:
        policy["empty_response_degrade"] = bool(source["empty_response_degrade"])
    else:
        policy["empty_response_degrade"] = bool(policy.get("empty_response_degrade", False))
    return policy


def _validate_members(model: Mapping, members: Any) -> list[dict]:
    if members is None:
        return []
    if not isinstance(members, list):
        raise ValueError("members 必须是数组")
    node_ids = set(_node_id_set(model))
    result = []
    seen_api: set[str] = set()
    seen_order: set[int] = set()
    for index, item in enumerate(members):
        if not isinstance(item, Mapping):
            raise ValueError(f"members[{index}] 必须是对象")
        api_id = _safe_text(item.get("api_id"), 128)
        if api_id not in node_ids:
            raise ValueError(f"members[{index}] 引用了不存在的 API: {api_id}")
        try:
            order = int(item.get("order"))
        except (TypeError, ValueError):
            raise ValueError(f"members[{index}] 的 order 必须是整数")
        if order < 1 or order > 10000:
            raise ValueError(f"members[{index}] 的 order 必须在 1 到 10000 之间")
        if api_id in seen_api:
            raise ValueError(f"同一个组内不能重复添加 API: {api_id}")
        if order in seen_order:
            raise ValueError(f"同一个组内的 order 不能重复: {order}")
        seen_api.add(api_id)
        seen_order.add(order)
        result.append({
            "api_id": api_id,
            "order": order,
            "enabled": bool(item.get("enabled", True)),
        })
    return sorted(result, key=lambda row: (row["order"], row["api_id"]))


def parse_hhmm(value: Any, *, allow_end_of_day: bool = False) -> int | None:
    text = _safe_text(value, 5)
    if allow_end_of_day and text == "24:00":
        return 1440
    match = TIME_RE.fullmatch(text)
    if not match:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def time_range_segments(start: int, end: int) -> list[tuple[int, int]]:
    """把左闭右开区间拆成不跨午夜的线性段，便于重叠检测。"""
    if start < end:
        return [(start, end)]
    if start > end:
        return [(start, 1440), (0, end)]
    return []


def time_ranges_overlap(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    for seg_a_start, seg_a_end in time_range_segments(start_a, end_a):
        for seg_b_start, seg_b_end in time_range_segments(start_b, end_b):
            if seg_a_start < seg_b_end and seg_b_start < seg_a_end:
                return True
    return False


def format_utc_offset(minutes: int) -> str:
    sign = "+" if minutes >= 0 else "-"
    absolute = abs(int(minutes))
    return f"UTC{sign}{absolute // 60:02d}:{absolute % 60:02d}"


def server_timezone_info() -> dict:
    now = datetime.now().astimezone()
    offset_minutes = int(now.utcoffset().total_seconds() // 60) if now.utcoffset() else 0
    return {
        "name": now.tzname() or "服务器本地",
        "offset_minutes": offset_minutes,
        "label": f"服务器本地 {format_utc_offset(offset_minutes)}",
    }


def timezone_for(mode: Any, offset_minutes: Any = 0):
    kind = _safe_text(mode, 16) or TIMEZONE_MODE_LOCAL
    if kind == TIMEZONE_MODE_OFFSET:
        return timezone(timedelta(minutes=_bounded_int(offset_minutes, 0, -720, 840)))
    return datetime.now().astimezone().tzinfo


def timezone_label(mode: Any, offset_minutes: Any = 0) -> str:
    kind = _safe_text(mode, 16) or TIMEZONE_MODE_LOCAL
    if kind == TIMEZONE_MODE_OFFSET:
        return f"UTC{format_utc_offset(_bounded_int(offset_minutes, 0, -720, 840))[3:]}"
    info = server_timezone_info()
    return f"服务器本地（{info['name']}，{format_utc_offset(info['offset_minutes'])}）"


def time_slot_weekdays(group: Mapping) -> list[int]:
    days = group.get("active_weekdays")
    return list(days) if isinstance(days, list) else list(ALL_WEEKDAYS)


def _validate_schedule(model: Mapping, schedule: Any) -> list[dict]:
    if schedule is None:
        return []
    if not isinstance(schedule, list):
        raise ValueError("schedule 必须是数组")
    node_ids = set(_node_id_set(model))
    result = []
    seen_ids: set[str] = set()
    for index, item in enumerate(schedule):
        if not isinstance(item, Mapping):
            raise ValueError(f"schedule[{index}] 必须是对象")
        api_id = _safe_text(item.get("api_id"), 128)
        if api_id not in node_ids:
            raise ValueError(f"schedule[{index}] 引用了不存在的 API: {api_id}")
        start = _safe_text(item.get("start"), 5)
        end = _safe_text(item.get("end"), 5)
        if not TIME_RE.fullmatch(start) or not END_TIME_RE.fullmatch(end):
            raise ValueError(
                f"schedule[{index}] 的 start 必须是 00:00–23:59，"
                "end 必须是 00:00–24:00"
            )
        start_minutes = parse_hhmm(start)
        end_minutes = parse_hhmm(end, allow_end_of_day=True)
        if start_minutes is None or end_minutes is None:
            raise ValueError(f"schedule[{index}] 的时间格式无效")
        if start_minutes == end_minutes:
            raise ValueError(f"schedule[{index}] 的开始和结束时间不能相同")
        slot_id = _safe_text(item.get("id"), 32) or f"slot_{index + 1}"
        if slot_id in seen_ids:
            raise ValueError(f"schedule[{index}] 的时间段 ID 重复: {slot_id}")
        seen_ids.add(slot_id)
        result.append({
            "id": slot_id,
            "api_id": api_id,
            "start": start,
            "end": end,
            "enabled": bool(item.get("enabled", True)),
        })
    enabled_ranges = [
        (
            parse_hhmm(item["start"]),
            parse_hhmm(item["end"], allow_end_of_day=True),
            item["id"],
            item["start"],
            item["end"],
        )
        for item in result
        if item["enabled"]
    ]
    for left in range(len(enabled_ranges)):
        for right in range(left + 1, len(enabled_ranges)):
            start_a, end_a, id_a, text_a_start, text_a_end = enabled_ranges[left]
            start_b, end_b, id_b, text_b_start, text_b_end = enabled_ranges[right]
            if start_a is None or end_a is None or start_b is None or end_b is None:
                continue
            if time_ranges_overlap(start_a, end_a, start_b, end_b):
                raise ValueError(
                    f"时段重叠，禁止保存：{id_a}（{text_a_start}-{text_a_end}）"
                    f" 与 {id_b}（{text_b_start}-{text_b_end}）"
                )
    return result


def create_group(model: dict, name: Any, group_type: Any = GROUP_STANDARD) -> dict:
    clean_name = _safe_text(name, 80)
    if not clean_name:
        raise ValueError("组名不能为空")
    kind = _safe_text(group_type, 16) or GROUP_STANDARD
    if kind not in GROUP_TYPES:
        raise ValueError(f"组类型无效，可选值: {sorted(GROUP_TYPES)}")
    number = next_group_number(model)
    group = {
        "id": f"group_{number}",
        "number": number,
        "name": clean_name,
        "type": kind,
        "default": False,
        "members": [],
        "policy": new_group_policy(),
        "schedule": [],
        "default_api_id": "",
        "timezone_mode": TIMEZONE_MODE_LOCAL,
        "timezone_offset_minutes": 0,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }
    if kind == GROUP_TIME_SLOT:
        group["active_weekdays"] = list(ALL_WEEKDAYS)
    model.setdefault("groups", []).append(group)
    model["last_group_number"] = number
    model["updated_at"] = _now_iso()
    return group


def update_group(model: dict, group_id: str, payload: Mapping) -> dict:
    group = find_group(model, group_id)
    if group is None:
        raise ValueError(f"路由组不存在: {group_id}")
    if not isinstance(payload, Mapping):
        raise ValueError("组配置必须是对象")
    is_default = bool(group.get("default")) or group_id == str(
        model.get("default_group_id") or ""
    )
    if "name" in payload:
        name = _safe_text(payload.get("name"), 80)
        if not name:
            raise ValueError("组名不能为空")
        if is_default and name != DEFAULT_GROUP_NAME:
            raise ValueError("“默认路由”组禁止改名")
        group["name"] = name
    if "type" in payload:
        kind = _safe_text(payload.get("type"), 16)
        if kind not in GROUP_TYPES:
            raise ValueError(f"组类型无效，可选值: {sorted(GROUP_TYPES)}")
        if is_default and kind != GROUP_STANDARD:
            raise ValueError("“默认路由”组必须是标准路由组")
        if group.get("type") != kind:
            # 类型切换会改变执行语义，本次只允许创建时确定。
            raise ValueError("路由组类型创建后不可切换；请新建对应类型的组")
    if is_default:
        group["type"] = GROUP_STANDARD
        group["name"] = DEFAULT_GROUP_NAME
    if "members" in payload:
        if group.get("type") == GROUP_TIME_SLOT:
            raise ValueError("时段组不使用 members；请编辑时间段和默认 API")
        group["members"] = _validate_members(model, payload.get("members"))
    if "policy" in payload:
        group["policy"] = validate_policy(payload.get("policy"), group.get("policy"))
        # 页面不再逐项勾选；保存时统一写回全部分类，避免旧配置把条件收窄。
        group["policy"]["retry_on"] = list(ALL_ERROR_TOKENS)
        group["policy"]["degrade_on"] = list(ALL_ERROR_TOKENS)
    if "schedule" in payload:
        if group.get("type") != GROUP_TIME_SLOT:
            raise ValueError("只有时段组可以编辑 schedule")
        group["schedule"] = _validate_schedule(model, payload.get("schedule"))
    if "active_weekdays" in payload:
        if group.get("type") != GROUP_TIME_SLOT:
            raise ValueError("只有时段组可以设置生效星期")
        days = payload["active_weekdays"]
        if not isinstance(days, list) or any(
            type(day) is not int or day not in ALL_WEEKDAYS for day in days
        ):
            raise ValueError("生效星期必须是 0 到 6 的数字数组")
        group["active_weekdays"] = sorted(set(days))
    if "default_api_id" in payload:
        if group.get("type") != GROUP_TIME_SLOT:
            raise ValueError("只有时段组可以设置默认 API")
        group["default_api_id"] = _safe_text(payload.get("default_api_id"), 128)
    if "timezone_mode" in payload:
        if group.get("type") != GROUP_TIME_SLOT:
            raise ValueError("只有时段组可以设置时区")
        mode = _safe_text(payload.get("timezone_mode"), 16) or TIMEZONE_MODE_LOCAL
        if mode not in TIMEZONE_MODES:
            raise ValueError(f"时区模式无效，可选值: {sorted(TIMEZONE_MODES)}")
        group["timezone_mode"] = mode
    if "timezone_offset_minutes" in payload:
        if group.get("type") != GROUP_TIME_SLOT:
            raise ValueError("只有时段组可以设置时区偏移")
        group["timezone_offset_minutes"] = _bounded_int(
            payload.get("timezone_offset_minutes"), 0, -720, 840
        )
    if group.get("type") == GROUP_TIME_SLOT:
        default_api_id = _safe_text(group.get("default_api_id"), 128)
        if not default_api_id or default_api_id not in set(_node_id_set(model)):
            raise ValueError("时段组必须设置一个存在的默认 API")
        group["default_api_id"] = default_api_id
        group["timezone_mode"] = _safe_text(
            group.get("timezone_mode"), 16
        ) or TIMEZONE_MODE_LOCAL
        group["timezone_offset_minutes"] = _bounded_int(
            group.get("timezone_offset_minutes"), 0, -720, 840
        )
        group.setdefault("policy", new_group_policy())
        group.setdefault("members", [])
    group["updated_at"] = _now_iso()
    model["updated_at"] = _now_iso()
    return group


def delete_group(model: dict, group_id: str) -> None:
    group = find_group(model, group_id)
    if group is None:
        raise ValueError(f"路由组不存在: {group_id}")
    if group.get("default") or group_id == str(model.get("default_group_id") or ""):
        raise ValueError("“默认路由”组禁止删除")
    # 删除最高编号后也不回收，避免已有 Provider 选择指向另一个组。
    model["last_group_number"] = next_group_number(model) - 1
    model["groups"] = [
        item for item in model.get("groups") or [] if item is not group
    ]
    model["updated_at"] = _now_iso()


def validate_legacy_node_removal(model: Mapping, slots: set[int]) -> None:
    ids = {f"api_upstream_{slot}" for slot in slots}
    groups = [
        str(group.get("name") or group.get("id"))
        for group in model.get("groups") or []
        if isinstance(group, dict) and group.get("default_api_id") in ids
    ]
    if groups:
        raise ValueError(f"请先更换时段组的默认 API：{'、'.join(groups)}")


def remove_legacy_nodes(model: dict, slots: set[int] | list[int]) -> list[str]:
    """显式删除旧槽位时，一并清理组成员和时段引用。

    常规启动迁移不会调用这里；只有在用户保存删除清单后才执行。
    """
    ids = {f"api_upstream_{int(slot)}" for slot in slots}
    if not ids:
        return []
    model["nodes"] = [
        node for node in model.get("nodes") or []
        if str(node.get("id")) not in ids
    ]
    for group in model.get("groups") or []:
        if not isinstance(group, dict):
            continue
        group["members"] = [
            member for member in group.get("members") or []
            if str(member.get("api_id")) not in ids
        ]
        group["schedule"] = [
            item for item in group.get("schedule") or []
            if str(item.get("api_id")) not in ids
        ]
    model["updated_at"] = _now_iso()
    return sorted(ids)


def add_member(model: dict, group_id: str, api_id: str, order: int | None = None) -> dict:
    group = find_group(model, group_id)
    if group is None:
        raise ValueError(f"路由组不存在: {group_id}")
    if group.get("type") == GROUP_TIME_SLOT:
        raise ValueError("时段组不使用 members；请编辑时间段")
    members = list(group.get("members") or [])
    existing = next(
        (item for item in members if str(item.get("api_id")) == api_id), None
    )
    if existing is not None:
        if order is not None:
            existing["order"] = int(order)
        existing["enabled"] = True
    else:
        if order is None:
            order = max(
                [int(item.get("order") or 0) for item in members] or [0]
            ) + 10
        members.append({"api_id": api_id, "order": int(order), "enabled": True})
    group["members"] = _validate_members(model, members)
    group["updated_at"] = _now_iso()
    model["updated_at"] = _now_iso()
    return group


def remove_member(model: dict, group_id: str, api_id: str) -> dict:
    group = find_group(model, group_id)
    if group is None:
        raise ValueError(f"路由组不存在: {group_id}")
    group["members"] = [
        item for item in group.get("members") or []
        if str(item.get("api_id")) != api_id
    ]
    group["updated_at"] = _now_iso()
    model["updated_at"] = _now_iso()
    return group


def health_snapshot(model: Mapping) -> dict:
    return {
        "node_count": len(model.get("nodes") or []),
        "group_count": len(model.get("groups") or []),
        "default_group_id": model.get("default_group_id"),
    }
