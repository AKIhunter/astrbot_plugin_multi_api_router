from __future__ import annotations

import asyncio
import base64
import io
import inspect
import json
import math
import os
import re
import struct
import time
import wave
import zlib
from collections.abc import AsyncGenerator, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import Provider
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.api.web import error_response, json_response, request
from astrbot.core import sp
from astrbot.core.agent.message import ContentPart, Message
from astrbot.core.agent.tool import ToolSet
from astrbot.core.provider.entities import LLMResponse, ToolCallsResult
from astrbot.core.provider.register import provider_cls_map, register_provider_adapter
from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
from astrbot.core.star.star import StarMetadata, star_map
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.core.workspace import API_KEY_USERNAME_PREFIX
from openai import APITimeoutError, AsyncOpenAI

try:
    from .request_budget import RequestBudget, measure_request
    from .image_history import compact_contexts
    from . import router_pool
except ImportError:
    from request_budget import RequestBudget, measure_request
    from image_history import compact_contexts
    import router_pool

PLUGIN_NAME = "astrbot_plugin_multi_api_router"
PROVIDER_TYPE = "multi_api_router"
# 旧指定上游 ID 仅供已有绑定按 ID 调用，不再出现在选择列表。
PINNED_PROVIDER_PREFIX = f"{PROVIDER_TYPE}:upstream_"
# 新模型 Provider ID：group_<组号> 是路由组，api_<节点 ID> 是散节点。
GROUP_PROVIDER_PREFIX = f"{PROVIDER_TYPE}:group_"
API_PROVIDER_PREFIX = f"{PROVIDER_TYPE}:api_"
MAX_UPSTREAMS = 50
SLOT_PROVIDER_REFERENCE = re.compile(
    rf"{re.escape(PROVIDER_TYPE)}:(?:api_)?upstream_([0-9]{{1,2}})(?![0-9])"
)
MIN_UPSTREAMS = 5
ROUTER_MODE_LEGACY = "legacy"
ROUTER_MODE_GROUP = "group"
ROUTER_MODE_STANDALONE = "standalone"

# 统一错误分类：重试、健康跳过、页面文案与失败记账都从这里取结论，
# 禁止在各处再单独枚举状态码，避免 429 与 5xx 走出两套路径。
DISPOSITION_RETRY = "retry_then_rotate"
DISPOSITION_ROTATE = "rotate_now_report"
DISPOSITION_IGNORE = "not_an_error"
DISPOSITION_FAIL = "fail_report"

CATEGORY_QUOTA = "quota_exhausted"
CATEGORY_TIMEOUT = "timeout"
CATEGORY_HTTP_5XX = "http_5xx"
CATEGORY_CONNECTION = "connection_error"
CATEGORY_HTTP_429 = "http_429"
CATEGORY_AUTH = "authentication_error"
CATEGORY_NOT_FOUND = "not_found"
CATEGORY_INVALID_REQUEST = "invalid_request"
CATEGORY_CLIENT = "client_error"
CATEGORY_CONFIG = "configuration_error"
CATEGORY_INTENTIONAL = "intentional"
CATEGORY_UNKNOWN = "model_execution_error"

# 429 也可能来自余额/额度耗尽；命中这些关键字时不再重试，直接切换并上报。
QUOTA_KEYWORDS = (
    "insufficient_quota",
    "insufficient quota",
    "not enough quota",
    "quota exceeded",
    "insufficient balance",
    "余额不足",
    "额度不足",
    "欠费",
)
# 撤回、上下文过期、策略变更与主动沉默都属预期结果，不计错误、不告警。
INTENTIONAL_KEYWORDS = (
    "message_recalled",
    "message_expired",
    "context_changed",
    "stale_context",
    "policy_changed",
    "no_reply",
    "intentional_silence",
    "proactive_silence",
    "superseded_by_new_message",
)
HEALTH_STATUS_LABELS = {
    CATEGORY_QUOTA: "额度不足或欠费",
    CATEGORY_AUTH: "认证失败",
    CATEGORY_NOT_FOUND: "接口或模型不存在",
    CATEGORY_HTTP_429: "限流或额度不足",
    CATEGORY_HTTP_5XX: "服务端异常",
    CATEGORY_TIMEOUT: "请求超时",
    CATEGORY_CONNECTION: "连接或请求失败",
    CATEGORY_INVALID_REQUEST: "请求参数或模型不兼容",
    CATEGORY_CLIENT: "请求被上游拒绝",
    CATEGORY_CONFIG: "配置不完整",
}
MODEL_LIST_ERROR_MESSAGES = {
    CATEGORY_AUTH: "认证失败，请检查 API Key 或模型列表权限",
    CATEGORY_QUOTA: "账户余额或额度不足，请充值或更换 API Key",
    CATEGORY_NOT_FOUND: "该服务未提供 OpenAI 兼容的 /models 接口",
    CATEGORY_HTTP_429: "请求过于频繁或额度受限，请稍后重试",
    CATEGORY_HTTP_5XX: "上游服务暂时异常，请稍后重试",
    CATEGORY_TIMEOUT: "获取模型列表超时，请检查 API Base 或稍后重试",
    CATEGORY_CONNECTION: "无法连接上游，请检查 API Base 和网络连接",
}
DEFAULT_MODEL_LIST_ERROR = "无法获取模型列表，请检查 API Base 和网络连接"
MAX_MODEL_OPTIONS = 500
# 读图检测用的提问：图片由 _health_check_image_url() 生成，左半红、右半蓝，
# 因此回复里必须同时出现红与蓝（或 red/blue）才算真的读到了图。
IMAGE_PROBE_PROMPT = "这张图片左半边和右半边分别是什么颜色？只回答两个颜色，例如：红色、蓝色。"
# 控制台接口默认只回显掩码：保留前缀与末 4 位，中间固定 ****。
# 兼容开关 expose_plain_api_keys（默认关闭）可恢复旧行为。
API_KEY_MASK = "****"
# 明文 Key 揭示审计文件名，存放在插件数据目录下；记录内容不包含 Key 本身。
API_KEY_REVEAL_AUDIT = "api_key_reveal_audit.jsonl"
DEFAULT_MAX_INPUT_CHARS = 256 * 1024
API_TYPE_LABELS = {
    "chat": "聊天",
    "image_generation": "文/图生图",
    "image_to_text": "图转文",
    "embedding": "Embedding",
    "rerank": "Rerank",
    "stt": "STT",
    "tts": "TTS",
    "asr": "ASR",
    "multimodal": "多模态",
}
# AstrBot 的聊天 Provider 只能调用 Chat Completions 协议。视觉理解仍属于
# Chat Completions；生图、向量、排序与语音 API 只做对应协议的健康检测。
CHAT_COMPATIBLE_API_TYPES = {"chat", "image_to_text", "multimodal"}
# 自动健康检测避免每小时触发生图或语音生成等高成本请求；这些类型仍可手动检测。
AUTO_HEALTH_CHECK_API_TYPES = {
    "chat",
    "image_to_text",
    "embedding",
    "rerank",
    "multimodal",
}
# 「能力勾选」四项，与 AstrBot provider.modalities 的取值一一对应。
# 工具调用沿用既有 supports_tools 字段，文字/图像/音频为本版新增的三个布尔字段。
CAPABILITY_KEYS = ("text", "image", "audio", "tool_use")
CAPABILITY_LABELS = {
    "text": "文字",
    "image": "图像",
    "audio": "音频",
    "tool_use": "工具",
}
CAPABILITY_CONFIG_FIELDS = {
    "text": "supports_text",
    "image": "supports_image",
    "audio": "supports_audio",
    "tool_use": "supports_tools",
}
# 「多模态」以外的类型由协议本身决定能力，页面只做展示（置灰），不取用户勾选。
API_TYPE_CAPABILITIES = {
    "chat": {"text": True, "image": False, "audio": False, "tool_use": True},
    # 图转文是纯转写协议（OCR / 图像理解），不做工具调用；
    # 既要读图又要聊天和工具调用的，请用 multimodal。
    "image_to_text": {"text": True, "image": True, "audio": False, "tool_use": False},
    "image_generation": {"text": True, "image": False, "audio": False, "tool_use": False},
    "embedding": {"text": True, "image": False, "audio": False, "tool_use": False},
    "rerank": {"text": True, "image": False, "audio": False, "tool_use": False},
    "stt": {"text": False, "image": False, "audio": True, "tool_use": False},
    "asr": {"text": False, "image": False, "audio": True, "tool_use": False},
    "tts": {"text": False, "image": False, "audio": True, "tool_use": False},
}
# 只有该类型允许用户自由组合能力；其余类型一律按协议推导。
CAPABILITY_EDITABLE_API_TYPES = {"multimodal"}
DEFAULT_MULTIMODAL_CAPABILITIES = {
    "text": True,
    "image": True,
    "audio": False,
    "tool_use": True,
}


def _modalities_of(capabilities: dict | None) -> list[str]:
    """把四项能力转成 AstrBot 的 provider.modalities。

    顺序固定；绝不返回空数组——核心把 [] 当作「未配置、全支持」，
    而 null/缺字段又会被判成「不支持任何模态」，两种语义都不可控。
    """
    flags = capabilities if isinstance(capabilities, dict) else {}
    modalities = [key for key in CAPABILITY_KEYS if bool(flags.get(key))]
    return modalities or ["text"]


def _capability_text(capabilities: dict | None) -> str:
    """能力标签，例如「文字·图像·工具」，用于页面卡片展示。"""
    flags = capabilities if isinstance(capabilities, dict) else {}
    labels = [CAPABILITY_LABELS[key] for key in CAPABILITY_KEYS if bool(flags.get(key))]
    return "·".join(labels)


AUTO_BIND_TARGETS = {
    "astrbot_plugin_bilibili_ai_bot": {
        "config_flag": "auto_bind_bilibili",
        "label": "B站后台任务",
        "paths": (
            ("SUMMARY_PROVIDER_ID",),
            ("GENERATION_PROVIDER_ID",),
            ("SCHEDULE_PLAN_PROVIDER_ID",),
        ),
    },
    "astrbot_plugin_memewiki": {
        "config_flag": "auto_bind_memewiki",
        "label": "梗百科轻量门控",
        "paths": (("gate_provider_id",),),
    },
}


class RetryBudgetExhausted(RuntimeError):
    """剩余总预算不足以完成一次完整重试时的切换信号。

    携带原始异常，外层仍按那次真实失败记账，但不再发起注定被截断的重试。
    """

    def __init__(self, message: str, last_error: Exception):
        super().__init__(message)
        self.last_error = last_error


class RouterConfigError(RuntimeError):
    """路由配置缺陷（无可用上游、指定上游缺失等），归类为 fail_report。"""


class BindingRollbackError(RuntimeError):
    """下游恢复失败且回滚也未完成，不能汇报完整回滚成功。"""


class HealthProbeMismatch(RuntimeError):
    """探测请求成功（HTTP 200）但内容不符合预期，例如读图答错颜色。

    这类结果只用于展示，不参与自动跳过：可能是模型能力不足，
    也可能是中转把图片降级成了占位符，据此冻结上游风险太大。
    """


def _error_status(error: object) -> int | None:
    """从异常或健康结果字典里取 HTTP 状态码，取不到时返回 None。"""
    if isinstance(error, Mapping):
        raw = error.get("status_code", error.get("http_status"))
    else:
        raw = getattr(error, "status_code", None)
        if raw is None:
            raw = getattr(getattr(error, "response", None), "status_code", None)
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _error_text(error: object) -> str:
    """收集用于关键字判定的文本；解析失败时退回异常自身描述。"""
    if isinstance(error, str):
        return error
    if isinstance(error, Mapping):
        parts = [
            str(error.get(key))
            for key in ("message", "detail", "error", "body", "text", "status", "reason")
            if error.get(key) not in (None, "")
        ]
        return " ".join(parts)
    parts: list[str] = []
    body = getattr(error, "body", None)
    if body not in (None, ""):
        try:
            parts.append(json.dumps(body, ensure_ascii=False, default=str))
        except Exception:
            parts.append(str(body))
    response = getattr(error, "response", None)
    if response is not None:
        try:
            if response.text:
                parts.append(response.text)
        except Exception:
            pass
    try:
        parts.append(str(error))
    except Exception:
        pass
    return " ".join(parts)


# 文案里的 HTTP 状态码只用于日志诊断：classify 仍只认 status_code 属性，
# 保证新增锚点不改变任何分类结果。
_TEXT_STATUS = re.compile(r"HTTP\s*([1-5]\d{2})", re.IGNORECASE)


def _reply_fault(code: str, stage: str, reason: str, *, category: str = "",
                 disposition: str = "", slot: int = 0) -> None:
    """统一故障锚点：一条事件一行，取不到的字段不占位。"""
    fields = [f"[ReplyFault] code={code}", f"stage={stage}"]
    if category:
        fields.append(f"category={category}")
    if disposition:
        fields.append(f"disposition={disposition}")
    if slot:
        fields.append(f"slot=#{slot}")
    fields.append("reason=" + " ".join(str(reason).split())[:160])
    logger.warning(" ".join(fields))


def _blank_completion(response: object) -> bool:
    """与调用方 failed() 同口径：无正文、无工具调用、无结果链才算空。"""
    if getattr(response, "role", "") == "err":
        return False
    try:
        text = str(getattr(response, "completion_text", "") or "").strip()
    except Exception:
        return False
    chain = getattr(getattr(response, "result_chain", None), "chain", None)
    return not (text or getattr(response, "tools_call_name", None) or chain)


def classify(error: object) -> tuple[str, str]:
    """把所有上游错误收敛为 ``(category, disposition)``。

    category 只用于展示与日志；disposition 决定统一处置：
    ``retry_then_rotate`` / ``rotate_now_report`` / ``not_an_error`` / ``fail_report``。
    429 与 5xx 走同一分类路径，只有响应体带配额关键字时才改为立即切换。
    """
    text = _error_text(error).casefold()
    if any(keyword in text for keyword in QUOTA_KEYWORDS):
        return CATEGORY_QUOTA, DISPOSITION_ROTATE
    if any(keyword in text for keyword in INTENTIONAL_KEYWORDS):
        return CATEGORY_INTENTIONAL, DISPOSITION_IGNORE
    if isinstance(error, RouterConfigError):
        return CATEGORY_CONFIG, DISPOSITION_FAIL
    if isinstance(error, Mapping):
        error_type = str(error.get("error_type") or "").strip().casefold()
        if error_type in {"configurationerror", CATEGORY_CONFIG}:
            return CATEGORY_CONFIG, DISPOSITION_FAIL
    # SDK 超时与内置 TimeoutError 都是临时故障，允许同上游重试一次。
    if isinstance(error, (TimeoutError, APITimeoutError)):
        return CATEGORY_TIMEOUT, DISPOSITION_RETRY
    status = _error_status(error)
    if status is not None:
        if status == 408:
            return CATEGORY_TIMEOUT, DISPOSITION_RETRY
        if status == 429:
            return CATEGORY_HTTP_429, DISPOSITION_RETRY
        if 500 <= status <= 599:
            return CATEGORY_HTTP_5XX, DISPOSITION_RETRY
        if status in {401, 403}:
            return CATEGORY_AUTH, DISPOSITION_ROTATE
        if status == 402:
            return CATEGORY_QUOTA, DISPOSITION_ROTATE
        if status == 404:
            return CATEGORY_NOT_FOUND, DISPOSITION_ROTATE
        if status in {400, 422}:
            return CATEGORY_INVALID_REQUEST, DISPOSITION_ROTATE
        if 400 <= status <= 499:
            return CATEGORY_CLIENT, DISPOSITION_ROTATE
    # 连接失败在不同 SDK 版本里可能没有状态码，按类名识别以保持兼容。
    if type(error).__name__ == "APIConnectionError":
        return CATEGORY_CONNECTION, DISPOSITION_RETRY
    return CATEGORY_UNKNOWN, DISPOSITION_ROTATE


def _retry_after_seconds(error: object) -> float | None:
    """读取 Retry-After 头（秒数或 HTTP 日期），无有效值时返回 None。"""
    if isinstance(error, Mapping):
        headers = error.get("headers")
    else:
        headers = getattr(getattr(error, "response", None), "headers", None)
        if headers is None:
            headers = getattr(error, "headers", None)
    if not headers:
        return None
    try:
        raw = headers.get("retry-after") or headers.get("Retry-After")
    except Exception:
        return None
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        seconds = float(text)
        # NaN/Infinity are not valid durations; retain the configured retry fallback.
        return max(0.0, seconds) if math.isfinite(seconds) else None
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, (moment - datetime.now(timezone.utc)).total_seconds())


RATE_LIMIT_LOG_LIMIT = 160
RATE_LIMIT_ABSENT = "不可得"
RATE_LIMIT_HEADER_ABSENT = "响应头不可得"
RATE_LIMIT_NO_VALUE = "无"


def _rate_limit_text(value: object, limit: int = RATE_LIMIT_LOG_LIMIT) -> str:
    """日志字段压成单行并截断，避免响应体的换行破坏 grep/awk。"""
    if value in (None, ""):
        return RATE_LIMIT_ABSENT
    text = " ".join(str(value).split()).replace('"', "'")
    return text[:limit] + "..." if len(text) > limit else text


def _rate_limit_model(upstream: "UpstreamState") -> str:
    try:
        return _rate_limit_text(upstream.client.get_model())
    except Exception:
        return RATE_LIMIT_ABSENT


def _rate_limit_error_fields(error: object) -> tuple[str, str, str]:
    """只提取 error.type / error.code / error.message，拿不到就记「不可得」。"""
    if isinstance(error, Mapping):
        raw: object = error.get("body")
    else:
        raw = getattr(error, "body", None)
    payload: object = None
    if isinstance(raw, Mapping):
        payload = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        payload = parsed if isinstance(parsed, Mapping) else None
    if payload is None:
        if isinstance(error, Mapping):
            payload = error
        else:
            response = getattr(error, "response", None)
            if response is not None:
                try:
                    parsed = response.json()
                except Exception:
                    parsed = None
                payload = parsed if isinstance(parsed, Mapping) else None
    if not isinstance(payload, Mapping):
        return (RATE_LIMIT_ABSENT, RATE_LIMIT_ABSENT, RATE_LIMIT_ABSENT)
    detail = payload.get("error")
    if not isinstance(detail, Mapping):
        detail = payload
    return (
        _rate_limit_text(detail.get("type")),
        _rate_limit_text(detail.get("code")),
        _rate_limit_text(detail.get("message")),
    )


def _rate_limit_retry_after(error: object) -> tuple[str, str]:
    """返回 (原始值, 换算秒数)，区分「无」与「响应头不可得」。"""
    if isinstance(error, Mapping):
        headers = error.get("headers")
    else:
        headers = getattr(getattr(error, "response", None), "headers", None)
        if headers is None:
            headers = getattr(error, "headers", None)
    if headers is None:
        return (RATE_LIMIT_HEADER_ABSENT, RATE_LIMIT_HEADER_ABSENT)
    try:
        raw = headers.get("retry-after")
        if raw is None:
            raw = headers.get("Retry-After")
    except Exception:
        return (RATE_LIMIT_HEADER_ABSENT, RATE_LIMIT_HEADER_ABSENT)
    if raw is None or not str(raw).strip():
        return (RATE_LIMIT_NO_VALUE, RATE_LIMIT_NO_VALUE)
    parsed = _retry_after_seconds(error)
    return (
        _rate_limit_text(raw),
        f"{parsed:.2f}" if parsed is not None else "不可解析",
    )


def _rate_limit_ts() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")


def _rate_limit_quota_hit(error: object) -> str:
    text = _error_text(error).casefold()
    return "yes" if any(keyword in text for keyword in QUOTA_KEYWORDS) else "no"


def _emit_rate_limit(line: str) -> None:
    """留痕失败绝不能影响真实调用。"""
    try:
        logger.warning(line)
    except Exception:
        pass


def _log_rate_limit_received(
    upstream: "UpstreamState", error: object, attempt: int, total: int
) -> None:
    try:
        if upstream.system_prompt:
            # A gateway can echo request content in any error field or header.
            error_type = error_code = error_message = raw = RATE_LIMIT_ABSENT
            parsed = _retry_after_seconds(error)
            seconds = f"{parsed:.2f}" if parsed is not None else RATE_LIMIT_ABSENT
        else:
            error_type, error_code, error_message = _rate_limit_error_fields(error)
            raw, seconds = _rate_limit_retry_after(error)
        line = " ".join([
            "[RateLimit]",
            "event=received",
            f"ts={_rate_limit_ts()}",
            f"slot=#{upstream.slot}",
            f'upstream="{_rate_limit_text(upstream.name)}"',
            f'model="{_rate_limit_model(upstream)}"',
            f"http={_error_status(error) or 429}",
            f"attempt={attempt}/{total}",
            f'error_type="{error_type}"',
            f'error_code="{error_code}"',
            f'error_message="{error_message}"',
            f'retry_after_raw="{raw}"',
            f"retry_after_s={seconds}",
            f"quota_hit={_rate_limit_quota_hit(error)}",
        ])
    except Exception:
        return
    _emit_rate_limit(line)


def _log_rate_limit_resolved(
    upstream: "UpstreamState",
    error: object | None,
    *,
    retried: bool,
    wait_s: float,
    result: str,
    next_action: str,
) -> None:
    try:
        line = " ".join([
            "[RateLimit]",
            "event=resolved",
            f"ts={_rate_limit_ts()}",
            f"slot=#{upstream.slot}",
            f'upstream="{_rate_limit_text(upstream.name)}"',
            f'model="{_rate_limit_model(upstream)}"',
            f"http={_error_status(error) or 429}",
            f"retried={'yes' if retried else 'no'}",
            f"wait_s={wait_s:.2f}",
            f"retry_result={result}",
            f"next={next_action}",
            "health=unchanged_by_rate_limit",
        ])
    except Exception:
        return
    _emit_rate_limit(line)


def _log_rate_limit_route(outcome: str, attempts: int, final: str) -> None:
    _emit_rate_limit(
        "[RateLimit]"
        f" event=route ts={_rate_limit_ts()}"
        f" attempts={attempts} outcome={outcome} final={final}"
    )


@dataclass
class UpstreamState:
    name: str
    priority: int
    supports_tools: bool
    client: ProviderOpenAIOfficial
    slot: int = 0
    api_type: str = "chat"
    route_enabled: bool = False
    api_id: str = ""
    member_order: int = 0
    consecutive_failures: int = 0
    circuit_open_until: float = 0.0
    calls: int = 0
    successes: int = 0
    failures: int = 0
    last_error: str = ""
    last_latency_ms: int = 0
    last_category: str = ""
    last_disposition: str = ""
    system_prompt: str = field(default="", repr=False)

    def merge_system_prompt(self, caller_prompt: str | None) -> str | None:
        if not self.system_prompt:
            return caller_prompt
        if not caller_prompt:
            return self.system_prompt
        return f"{caller_prompt}\n\n{self.system_prompt}"

    def available(self, now: float) -> bool:
        # 兼容旧状态，但历史失败不能冻结后续请求的接口。
        return True


class GroupBudgetExhausted(RuntimeError):
    """组总预算不足一次完整尝试；直接报错，不再硬拖。"""


class StandaloneUpstreamError(RuntimeError):
    """Safe upstream error with HTTP status retained for callers."""

    def __init__(self, message: str, status_code: int | None):
        super().__init__(message)
        self.status_code = status_code


class TimeSlotGroupPending(RuntimeError):
    """时段组执行规则尚未确认；Provider 入口存在但明确拒绝选路。"""


def _register_router_adapter(cls):
    existing = provider_cls_map.get(PROVIDER_TYPE)
    if existing is not None:
        existing.cls_type = cls
        # 控制台「新增服务提供商」列表需要类型模板，否则选不到本插件。
        existing.default_config_tmpl = _router_default_config_tmpl()
        existing.provider_display_name = "多 API 路由"
        return cls
    return register_provider_adapter(
        PROVIDER_TYPE,
        "按优先级自动降级的多 API 路由 Provider",
        default_config_tmpl=_router_default_config_tmpl(),
        provider_display_name="多 API 路由",
    )(cls)


def _router_default_config_tmpl() -> dict:
    """AstrBot 控制台新增 Provider 时展示的默认模板。"""
    return {
        "id": PROVIDER_TYPE,
        "type": PROVIDER_TYPE,
        "provider_type": "chat_completion",
        "model": "automatic",
        "enable": True,
        "key": [""],
    }


@_register_router_adapter
class MultiApiRouterProvider(Provider):
    def __init__(self, plugin_config: dict, provider_settings: dict | None = None):
        original_config = dict(plugin_config) if isinstance(plugin_config, dict) else {}
        self.router_mode = self._detect_router_mode(original_config)
        self.group_id = str(original_config.get("group_id") or "").strip()
        self.node_id = str(original_config.get("node_id") or "").strip()
        if self.router_mode != ROUTER_MODE_LEGACY:
            plugin_config = self._resolve_plugin_config(original_config)
            self.pinned_slot = 0
            self._init_pool_provider(
                original_config, plugin_config, provider_settings or {}
            )
            return
        plugin_config = self._resolve_plugin_config(plugin_config)
        # 「指定上游」模式：AstrBot 可以为每个上游建一个 Provider 条目，
        # 条目里带 upstream_slot；调用方选中它时只走这个上游，不做自动分配。
        self.pinned_slot = self._detect_pinned_slot(original_config)
        # 整体 Provider ID 是所有下游插件引用路由的固定标识：恒定使用
        # PROVIDER_TYPE，忽略配置覆盖；指定上游实例按槽位号生成，不受影响。
        provider_id = (
            f"{PINNED_PROVIDER_PREFIX}{self.pinned_slot}"
            if self.pinned_slot
            else PROVIDER_TYPE
        )
        pinned_model = "automatic"
        if self.pinned_slot:
            raw = plugin_config.get(f"upstream_{self.pinned_slot}") or {}
            if isinstance(raw, dict) and str(raw.get("model") or "").strip():
                pinned_model = str(raw.get("model")).strip()
        display_name = str(
            original_config.get("display_name")
            or original_config.get("label")
            or ""
        ).strip()
        parent_provider_id = str(
            original_config.get("parent_provider_id") or ""
        ).strip()
        super().__init__(
            {
                "id": provider_id,
                "type": PROVIDER_TYPE,
                "model": pinned_model,
                "key": [""],
                "upstream_slot": self.pinned_slot,
                # ID 保持稳定供调用方保存；选择器优先展示干净名称。
                "display_name": display_name,
                "label": display_name,
                "name": display_name,
                "parent_provider_id": parent_provider_id,
            },
            provider_settings or {},
        )
        self.set_model(pinned_model)
        # 旧配置/控制台保留字段兼容，固定熔断策略已停用。
        self.failure_threshold = 0
        self.cooldown_seconds = 0
        self.max_attempts = self._bounded_int(
            plugin_config.get("max_attempts"), 3, 1, 5
        )
        self.request_timeout_seconds = self._bounded_int(
            plugin_config.get("request_timeout_seconds"), 45, 5, 600
        )
        self.upstream_retry_count = self._bounded_int(
            plugin_config.get("upstream_retry_count"), 1, 0, 5
        )
        self.retry_interval_seconds = self._bounded_float(
            plugin_config.get("retry_interval_seconds"), 1.0, 0, 3600
        )
        self.route_timeout_seconds = self._bounded_int(
            plugin_config.get("route_timeout_seconds"), 90, 5, 600
        )
        self.max_input_chars = self._bounded_int(
            plugin_config.get("max_input_chars"),
            DEFAULT_MAX_INPUT_CHARS,
            1000,
            2_000_000,
        )
        self.max_image_bytes = self._bounded_int(
            plugin_config.get("max_image_bytes"), 8 * 1024 * 1024, 1024, 64 * 1024 * 1024
        )
        self.max_total_image_bytes = self._bounded_int(
            plugin_config.get("max_total_image_bytes"), 32 * 1024 * 1024, 1024, 128 * 1024 * 1024
        )
        self.max_image_count = self._bounded_int(plugin_config.get("max_image_count"), 32, 1, 128)
        self.history_image_compaction_enabled = bool(
            plugin_config.get("history_image_compaction_enabled", True)
        )
        self.max_output_tokens = self._bounded_int(
            plugin_config.get("max_output_tokens"), 2048, 1, 131072
        )
        # 健康结果只用于展示和确认配置错误，临时异常不能阻止新请求。
        self.health_lookup: Any = None
        # 真实调用成功后回写健康结果，用于自动解除此前的健康跳过。
        self.health_recorder: Any = None
        self.skip_unhealthy = bool(plugin_config.get("skip_unhealthy_upstreams", True))
        self.health_skip_ttl_seconds = self._bounded_int(
            plugin_config.get("health_skip_ttl_seconds"), 21600, 60, 604800
        )
        # 真实调用全部失败后才回退到主模型（由插件侧注入解析函数）。
        self.fallback_to_main = bool(plugin_config.get("fallback_to_main_model", True))
        self.fallback_resolver: Any = None
        max_concurrency = self._bounded_int(
            plugin_config.get("max_concurrency"), 4, 1, 128
        )
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._state_lock = asyncio.Lock()
        self._all_upstreams = self._build_upstreams(
            plugin_config,
            only_slot=self.pinned_slot,
        )
        # 指定上游模式只保留目标上游，绝不自动分配到其它上游。
        if self.pinned_slot:
            self.upstreams = self._all_upstreams
        else:
            # “启用路由”只控制是否进入自动候选链；关闭后仍保留指定 Provider。
            self.upstreams = [
                item for item in self._all_upstreams if item.route_enabled
            ]

    @staticmethod
    def _detect_router_mode(provider_config: dict) -> str:
        mode = str(provider_config.get("router_mode") or "").strip().lower()
        if mode in {ROUTER_MODE_LEGACY, ROUTER_MODE_GROUP, ROUTER_MODE_STANDALONE}:
            return mode
        provider_id = str(provider_config.get("id") or "")
        if provider_id.startswith(GROUP_PROVIDER_PREFIX):
            return ROUTER_MODE_GROUP
        if provider_id.startswith(API_PROVIDER_PREFIX):
            return ROUTER_MODE_STANDALONE
        return ROUTER_MODE_LEGACY

    @staticmethod
    def _resolve_pool_model(provider_config: dict, plugin_config: dict) -> dict:
        raw = provider_config.get("router_model")
        if isinstance(raw, dict):
            return deepcopy(raw)
        try:
            data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        except Exception:
            data_dir = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
        model = router_pool.load_model(data_dir)
        if isinstance(model, dict):
            return model
        model, _ = router_pool.migrate_legacy_config(plugin_config)
        return model

    @staticmethod
    def _read_policy_int(policy: Mapping, key: str, default: int, low: int, high: int) -> int:
        return MultiApiRouterProvider._bounded_int(policy.get(key), default, low, high)

    def _init_pool_provider(
        self,
        original_config: dict,
        plugin_config: dict,
        provider_settings: dict,
    ) -> None:
        """初始化散节点或路由组 Provider。

        散节点只转发；组 Provider 才拥有超时/重试/降级/预算。两类实例都
        不使用旧全局 request_timeout_seconds 作为兜底。
        """
        self.router_model = self._resolve_pool_model(original_config, plugin_config)
        self._plugin_config_for_keys = plugin_config
        self.key_resolver = router_pool.ApiKeyResolver(
            plugin_config,
            self.router_model.get(
                "key_storage_version", router_pool.KEY_STORAGE_VERSION
            ),
        )
        self.failure_threshold = 0
        self.cooldown_seconds = 0
        self.max_image_bytes = self._bounded_int(
            plugin_config.get("max_image_bytes"), 8 * 1024 * 1024, 1024, 64 * 1024 * 1024
        )
        self.max_total_image_bytes = self._bounded_int(
            plugin_config.get("max_total_image_bytes"), 32 * 1024 * 1024, 1024, 128 * 1024 * 1024
        )
        self.max_image_count = self._bounded_int(
            plugin_config.get("max_image_count"), 32, 1, 128
        )
        self.health_lookup = None
        self.health_recorder = None
        self.health_skip_ttl_seconds = self._bounded_int(
            plugin_config.get("health_skip_ttl_seconds"), 21600, 60, 604800
        )
        # 组内降级与宿主 fallback 是两层；Router 组不主动回退宿主。
        self.fallback_to_main = False
        self.fallback_resolver = None
        max_concurrency = self._bounded_int(
            plugin_config.get("max_concurrency"), 4, 1, 128
        )
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._state_lock = asyncio.Lock()
        self.group = {}
        self.group_type = router_pool.GROUP_STANDARD
        self.empty_response_degrade = False
        self.retry_on: set[str] = set()
        self.degrade_on: set[str] = set()
        self.group_max_nodes = 1
        self.group_max_attempts = 1
        self.time_slot_default_api_id = ""
        self.time_slot_timezone_mode = router_pool.TIMEZONE_MODE_LOCAL
        self.time_slot_timezone_offset_minutes = 0
        self.time_slot_default_upstream: UpstreamState | None = None
        self.time_slot_upstreams: dict[str, UpstreamState] = {}
        self.standalone_hard_cap_enabled = bool(
            plugin_config.get("standalone_hard_timeout_enabled", False)
        )
        self.standalone_hard_cap_seconds = self._bounded_int(
            plugin_config.get("standalone_hard_timeout_seconds"), 600, 1, 3600
        )

        if self.router_mode == ROUTER_MODE_GROUP:
            group_id = self.group_id or str(original_config.get("group_id") or "")
            group = router_pool.find_group(self.router_model, group_id)
            if group is None:
                # 允许构造出空壳实例，调用时给出明确配置错误，避免插件启动崩溃。
                group = {
                    "id": group_id,
                    "number": 0,
                    "name": "未找到的路由组",
                    "type": router_pool.GROUP_STANDARD,
                    "members": [],
                    "policy": {},
                    "schedule": [],
                }
            self.group = group
            self.group_type = str(group.get("type") or router_pool.GROUP_STANDARD)
            self.time_slot_default_api_id = str(
                group.get("default_api_id") or ""
            ).strip()
            self.time_slot_timezone_mode = str(
                group.get("timezone_mode") or router_pool.TIMEZONE_MODE_LOCAL
            )
            self.time_slot_timezone_offset_minutes = self._bounded_int(
                group.get("timezone_offset_minutes"), 0, -720, 840
            )
            policy = group.get("policy") if isinstance(group.get("policy"), Mapping) else {}
            self.per_try_timeout_seconds = self._read_policy_int(
                policy, "per_try_timeout_seconds", 45, 1, 600
            )
            self.total_budget_seconds = self._read_policy_int(
                policy, "total_budget_seconds", 90, 1, 600
            )
            self.retry_count_per_node = self._read_policy_int(
                policy, "retry_count_per_node", 1, 0, 5
            )
            self.retry_interval_seconds = self._bounded_float(
                policy.get("retry_interval_seconds"), 1.0, 0, 3600
            )
            self.group_max_nodes = self._read_policy_int(policy, "max_nodes", 3, 1, 50)
            self.group_max_attempts = self._read_policy_int(
                policy, "max_attempts", 4, 1, 100
            )
            self.max_input_tokens = self._read_policy_int(
                policy, "max_input_tokens", router_pool.NEW_GROUP_POLICY_DEFAULTS["max_input_tokens"],
                *router_pool.POLICY_INT_BOUNDS["max_input_tokens"],
            )
            self.max_output_tokens = self._read_policy_int(
                policy, "max_output_tokens", router_pool.NEW_GROUP_POLICY_DEFAULTS["max_output_tokens"],
                *router_pool.POLICY_INT_BOUNDS["max_output_tokens"],
            )
            self.empty_response_degrade = bool(policy.get("empty_response_degrade", False))
            # 页面不再提供逐项勾选；历史配置即使收窄过分类，也统一按全部分类生效。
            self.retry_on = set(router_pool.ALL_ERROR_TOKENS)
            self.degrade_on = set(router_pool.ALL_ERROR_TOKENS)
            # 对旧字段保持可读，状态页和日志仍能看到生效值。
            self.request_timeout_seconds = self.per_try_timeout_seconds
            self.route_timeout_seconds = self.total_budget_seconds
            self.max_attempts = self.group_max_attempts
            self.upstream_retry_count = self.retry_count_per_node
            self.skip_unhealthy = bool(plugin_config.get("skip_unhealthy_upstreams", True))
            self.history_image_compaction_enabled = bool(
                plugin_config.get("history_image_compaction_enabled", True)
            )
            display_name = str(
                original_config.get("display_name")
                or group.get("name")
                or "路由组"
            ).strip()
            provider_id = str(original_config.get("id") or "").strip() or (
                router_pool.group_provider_id(group) if group.get("number") else ""
            )
            model_name = "automatic"
        else:
            node = router_pool.find_node(
                self.router_model, self.node_id
            ) if self.node_id else None
            if node is None:
                node = {
                    "id": self.node_id or "api_missing",
                    "name": "未找到的 API",
                    "model": "",
                    "api_type": "chat",
                    "capabilities": [],
                    "enabled": False,
                }
            self.node = node
            self.group_type = ""
            # 散节点不套 Router 超时：关闭硬上限时 SDK timeout 也显式置空。
            self.per_try_timeout_seconds = (
                self.standalone_hard_cap_seconds
                if self.standalone_hard_cap_enabled
                else 0
            )
            self.total_budget_seconds = self.per_try_timeout_seconds
            self.retry_count_per_node = 0
            self.retry_interval_seconds = 0.0
            self.group_max_nodes = 1
            self.group_max_attempts = 1
            self.max_attempts = 1
            self.upstream_retry_count = 0
            self.request_timeout_seconds = self.per_try_timeout_seconds
            self.route_timeout_seconds = self.per_try_timeout_seconds
            self.skip_unhealthy = False
            self.history_image_compaction_enabled = False
            display_name = str(
                original_config.get("display_name")
                or node.get("name")
                or node.get("model")
                or "API"
            ).strip()
            provider_id = str(original_config.get("id") or "").strip() or (
                router_pool.node_provider_id(node) if node.get("id") else ""
            )
            model_name = str(node.get("model") or "automatic").strip() or "automatic"

        super().__init__(
            {
                "id": provider_id or PROVIDER_TYPE,
                "type": PROVIDER_TYPE,
                "provider_type": "chat_completion",
                "model": model_name,
                "key": [""],
                "display_name": display_name,
                "label": display_name,
                "name": display_name,
                "parent_provider_id": str(
                    original_config.get("parent_provider_id") or ""
                ).strip(),
                "router_mode": self.router_mode,
                "group_id": str(self.group.get("id") or "") if self.group else "",
                "node_id": str(self.node.get("id") or "") if hasattr(self, "node") else "",
            },
            provider_settings,
        )
        self.set_model(model_name)
        if self.router_mode == ROUTER_MODE_GROUP:
            if self.group_type == router_pool.GROUP_TIME_SLOT:
                self._all_upstreams = self._build_time_slot_upstreams(self.group)
            else:
                self._all_upstreams = self._build_group_upstreams(
                    self.group, plugin_config
                )
        else:
            self._all_upstreams = self._build_node_upstreams(self.node, plugin_config)
        self.upstreams = [
            item for item in self._all_upstreams
            if item.route_enabled
        ]

    def _client_for_node(self, node: Mapping, timeout: int | float | None) -> ProviderOpenAIOfficial | None:
        api_type = str(node.get("api_type") or "chat")
        if api_type not in CHAT_COMPATIBLE_API_TYPES:
            logger.warning(
                "[MultiApiRouter] 节点 %s 类型 %s 不是聊天兼容协议，未注册路由。",
                node.get("id"),
                api_type,
            )
            return None
        api_base = str(node.get("base_url") or "").strip().rstrip("/")
        api_key = self.key_resolver.resolve(node)
        model = str(node.get("model") or "").strip()
        if not api_base or not api_key or not model:
            logger.warning(
                "[MultiApiRouter] 节点 %s 连接信息不完整，未注册路由。",
                node.get("id"),
            )
            return None
        extra_body = node.get("extra_body")
        extra_body = dict(extra_body) if isinstance(extra_body, dict) else {}
        # For pool nodes the group or caller owns the output budget, not the connection.
        token_field = "max_completion_tokens" if "max_completion_tokens" in extra_body else "max_tokens"
        for field in ("max_tokens", "max_completion_tokens"):
            extra_body.pop(field, None)
        extra_body["enable_thinking"] = bool(node.get("enable_thinking", False))
        reasoning_effort = self._reasoning_effort_value(node)
        if reasoning_effort:
            extra_body["reasoning_effort"] = reasoning_effort
        return ProviderOpenAIOfficial(
            {
                "id": f"{PROVIDER_TYPE}:{node.get('id')}",
                "type": "openai_chat_completion",
                "provider": "custom",
                "key": [api_key],
                "api_base": api_base,
                "model": model,
                "timeout": timeout,
                "proxy": "",
                "custom_headers": {},
                "custom_extra_body": extra_body,
                "router_output_token_field": token_field,
            },
            self.provider_settings,
        )

    def _upstream_from_node(
        self, node: Mapping | None, order: int = 0
    ) -> UpstreamState | None:
        if node is None or not bool(node.get("enabled", False)):
            return None
        client = self._client_for_node(node, self.per_try_timeout_seconds)
        if client is None:
            return None
        api_id = str(node.get("id") or "")
        capabilities = set(node.get("capabilities") or [])
        return UpstreamState(
            name=str(node.get("name") or node.get("model") or api_id),
            priority=order,
            supports_tools="tool_use" in capabilities,
            client=client,
            slot=int(node.get("legacy_slot") or 0),
            api_type=str(node.get("api_type") or "chat"),
            route_enabled=True,
            api_id=api_id,
            member_order=order,
            system_prompt=self._enabled_node_system_prompt(node),
        )

    @staticmethod
    def _enabled_node_system_prompt(node: Mapping) -> str:
        text = node.get("system_prompt")
        if node.get("system_prompt_enabled") is True and isinstance(text, str) and text.strip():
            return text
        return ""

    def _build_group_upstreams(
        self, group: Mapping, plugin_config: dict
    ) -> list[UpstreamState]:
        upstreams: list[UpstreamState] = []
        members = group.get("members") if isinstance(group.get("members"), list) else []
        for member in sorted(
            (item for item in members if isinstance(item, Mapping)),
            key=lambda item: (int(item.get("order") or 0), str(item.get("api_id") or "")),
        ):
            if not bool(member.get("enabled", True)):
                continue
            api_id = str(member.get("api_id") or "")
            upstream = self._upstream_from_node(
                router_pool.find_node(self.router_model, api_id),
                int(member.get("order") or 0),
            )
            if upstream is not None:
                upstreams.append(upstream)
        return upstreams

    def _build_time_slot_upstreams(self, group: Mapping) -> list[UpstreamState]:
        """构建时段组引用的默认 API 与时段 API；顺序不参与执行。"""
        upstreams_by_api: dict[str, UpstreamState] = {}
        schedule = group.get("schedule") if isinstance(group.get("schedule"), list) else []
        for index, item in enumerate(schedule):
            if not isinstance(item, Mapping):
                continue
            api_id = str(item.get("api_id") or "")
            if api_id in upstreams_by_api:
                continue
            upstream = self._upstream_from_node(
                router_pool.find_node(self.router_model, api_id),
                (index + 1) * 10,
            )
            if upstream is not None:
                upstreams_by_api[api_id] = upstream
        default_id = str(group.get("default_api_id") or "")
        default_upstream = upstreams_by_api.get(default_id)
        if default_upstream is None and default_id:
            default_upstream = self._upstream_from_node(
                router_pool.find_node(self.router_model, default_id), 0
            )
            if default_upstream is not None:
                upstreams_by_api[default_id] = default_upstream
        self.time_slot_upstreams = upstreams_by_api
        self.time_slot_default_upstream = default_upstream
        return list(upstreams_by_api.values())

    def _build_node_upstreams(
        self, node: Mapping, plugin_config: dict
    ) -> list[UpstreamState]:
        if not bool(node.get("enabled", False)):
            return []
        timeout = (
            self.standalone_hard_cap_seconds
            if self.standalone_hard_cap_enabled
            else None
        )
        client = self._client_for_node(node, timeout)
        if client is None:
            return []
        capabilities = set(node.get("capabilities") or [])
        return [
            UpstreamState(
                name=str(node.get("name") or node.get("model") or "API"),
                priority=0,
                supports_tools="tool_use" in capabilities,
                client=client,
                slot=int(node.get("legacy_slot") or 0),
                api_type=str(node.get("api_type") or "chat"),
                route_enabled=True,
                api_id=str(node.get("id") or ""),
                member_order=0,
                system_prompt=self._enabled_node_system_prompt(node),
            )
        ]

    @staticmethod
    def _detect_pinned_slot(provider_config: dict) -> int:
        raw = provider_config.get("upstream_slot")
        try:
            slot = int(raw)
        except (TypeError, ValueError):
            slot = 0
        if 1 <= slot <= MAX_UPSTREAMS:
            return slot
        # 兼容按 ID 命名（multi_api_router:upstream_3）直接实例化的场景。
        provider_id = str(provider_config.get("id") or "")
        if provider_id.startswith(PINNED_PROVIDER_PREFIX):
            try:
                slot = int(provider_id[len(PINNED_PROVIDER_PREFIX) :])
            except ValueError:
                slot = 0
        return slot if 1 <= slot <= MAX_UPSTREAMS else 0

    @staticmethod
    def _resolve_plugin_config(provider_config: dict) -> dict:
        if any(f"upstream_{slot}" in provider_config for slot in range(1, MAX_UPSTREAMS + 1)):
            return provider_config
        config_path = (
            Path(get_astrbot_data_path())
            / "config"
            / "astrbot_plugin_multi_api_router_config.json"
        )
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, TypeError):
            return provider_config
        if not isinstance(loaded, dict):
            return provider_config
        resolved = dict(loaded)
        public_id = str(provider_config.get("id") or "").strip()
        if public_id:
            resolved["provider_id"] = public_id
        return resolved

    @staticmethod
    def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
        return max(minimum, min(maximum, parsed))

    @staticmethod
    def _bounded_float(value: Any, default: float, minimum: float, maximum: float) -> float:
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            parsed = default
        if not math.isfinite(parsed):
            parsed = default
        return max(minimum, min(maximum, parsed))

    @staticmethod
    def _enable_thinking_value(raw: dict, extra_body: dict | None = None) -> bool:
        """兼容旧配置：优先读显式开关，其次读取 extra_body.enable_thinking。"""
        if not isinstance(raw, dict):
            return False
        if "enable_thinking" in raw:
            return bool(raw.get("enable_thinking", False))
        body = extra_body
        if body is None:
            body = raw.get("extra_body")
            if isinstance(body, str) and body.strip():
                try:
                    body = json.loads(body)
                except (ValueError, TypeError):
                    body = {}
        if isinstance(body, dict) and "enable_thinking" in body:
            return bool(body.get("enable_thinking", False))
        return False

    @staticmethod
    def _reasoning_effort_value(raw: Mapping) -> str:
        """读取节点思考强度；留空或未知值不往请求体写入该字段。"""
        if not isinstance(raw, Mapping):
            return ""
        return router_pool.normalize_reasoning_effort(raw.get("reasoning_effort"))

    @staticmethod
    def _api_type(raw: dict) -> str:
        """旧配置没有 api_type 时按聊天 API 兼容。"""
        if not isinstance(raw, dict):
            return "chat"
        api_type = str(raw.get("api_type") or "chat").strip().lower()
        return api_type if api_type in API_TYPE_LABELS else "chat"

    @staticmethod
    def _capability_flags(raw: dict) -> dict:
        """归一化四项能力。

        只有「多模态」的输入能力采用配置里的勾选；其余类型由协议决定，
        避免旧配置的脏值或前端漏传字段导致语义漂移。
        工具调用是独立的路由开关，聊天兼容类型始终沿用配置值（默认开）。
        """
        source = raw if isinstance(raw, dict) else {}
        api_type = MultiApiRouterProvider._api_type(source)
        if api_type in CAPABILITY_EDITABLE_API_TYPES:
            flags: dict[str, bool] = {}
            for key in CAPABILITY_KEYS:
                field = CAPABILITY_CONFIG_FIELDS[key]
                if field in source:
                    flags[key] = bool(source.get(field))
                else:
                    flags[key] = bool(DEFAULT_MULTIMODAL_CAPABILITIES[key])
            return flags
        flags = dict(
            API_TYPE_CAPABILITIES.get(api_type, API_TYPE_CAPABILITIES["chat"])
        )
        if api_type in CHAT_COMPATIBLE_API_TYPES:
            flags["tool_use"] = bool(source.get("supports_tools", True))
        else:
            flags["tool_use"] = False
        return flags

    @staticmethod
    def _route_enabled(raw: dict) -> bool:
        """兼容旧 enabled 字段；配置完整且无显式开关时默认参与路由。"""
        if not isinstance(raw, dict):
            return False
        if "route_enabled" in raw:
            return bool(raw.get("route_enabled"))
        if "enabled" in raw:
            return bool(raw.get("enabled"))
        return bool(
            str(raw.get("api_base") or "").strip()
            and str(raw.get("api_key") or "").strip()
            and str(raw.get("model") or "").strip()
        )

    @staticmethod
    def _upstream_enabled(raw: dict) -> bool:
        """保留旧内部调用名，语义等同“启用路由”."""
        return MultiApiRouterProvider._route_enabled(raw)

    @staticmethod
    def _chat_route_enabled(raw: dict) -> bool:
        return (
            MultiApiRouterProvider._route_enabled(raw)
            and MultiApiRouterProvider._api_type(raw)
            in CHAT_COMPATIBLE_API_TYPES
        )

    def _build_upstreams(
        self,
        plugin_config: dict,
        *,
        only_slot: int = 0,
    ) -> list[UpstreamState]:
        timeout = self.request_timeout_seconds
        upstreams: list[UpstreamState] = []
        for index in range(1, MAX_UPSTREAMS + 1):
            if only_slot and index != only_slot:
                continue
            raw = plugin_config.get(f"upstream_{index}") or {}
            if not isinstance(raw, dict):
                continue
            api_type = self._api_type(raw)
            if api_type not in CHAT_COMPATIBLE_API_TYPES:
                continue
            api_base = str(raw.get("api_base") or "").strip().rstrip("/")
            api_key = str(raw.get("api_key") or "").strip()
            model = str(raw.get("model") or "").strip()
            if not api_base or not api_key or not model:
                if self._route_enabled(raw):
                    logger.warning(
                        "[MultiApiRouter] 上游 %s 已启用路由但配置不完整，已跳过。",
                        index,
                    )
                continue
            name = str(raw.get("name") or f"upstream-{index}").strip()
            priority = self._bounded_int(raw.get("priority"), index * 10, -10000, 10000)
            extra_body = raw.get("extra_body") or {}
            if isinstance(extra_body, str):
                extra_body = extra_body.strip()
                if extra_body:
                    try:
                        extra_body = json.loads(extra_body)
                    except (ValueError, TypeError):
                        logger.warning(
                            "[MultiApiRouter] 上游 %s 的 extra_body 不是合法 JSON，已忽略：%s",
                            index,
                            extra_body[:80],
                        )
                        extra_body = {}
                else:
                    extra_body = {}
            if not isinstance(extra_body, dict):
                extra_body = {}
            # 思考开关给常见推理模型使用；旧的 extra_body 会继续保留，其它参数不受影响。
            extra_body["enable_thinking"] = self._enable_thinking_value(raw, extra_body)
            reasoning_effort = self._reasoning_effort_value(raw)
            if reasoning_effort:
                extra_body["reasoning_effort"] = reasoning_effort
            client = ProviderOpenAIOfficial(
                {
                    "id": f"{self.meta().id}:{index}",
                    "type": "openai_chat_completion",
                    "provider": "custom",
                    "key": [api_key],
                    "api_base": api_base,
                    "model": model,
                    "timeout": timeout,
                    "proxy": "",
                    "custom_headers": {},
                    "custom_extra_body": extra_body,
                },
                self.provider_settings,
            )
            capability_flags = self._capability_flags(raw)
            upstreams.append(
                UpstreamState(
                    name=name,
                    priority=priority,
                    # 工具调用来自「能力勾选」；个别中转不支持时由用户在页面取消。
                    supports_tools=bool(capability_flags.get("tool_use")),
                    client=client,
                    slot=index,
                    api_type=api_type,
                    route_enabled=self._route_enabled(raw),
                )
            )
        return sorted(upstreams, key=lambda item: item.priority)

    def get_current_key(self) -> str:
        return ""

    def get_keys(self) -> list[str]:
        return []

    def set_key(self, key: str) -> None:
        return None

    async def get_models(self) -> list[str]:
        return [item.client.get_model() for item in self.upstreams]

    @staticmethod
    def _text_size(value: Any) -> int:
        return measure_request(contexts=value).text_chars

    def _request_size(
        self,
        prompt: str | None,
        contexts: list[Message] | list[dict] | None,
        system_prompt: str | None,
    ) -> int:
        return measure_request(prompt, contexts, system_prompt).text_chars

    def _node_input_fits(
        self, upstream: UpstreamState, budget: RequestBudget, merged_prompt: str | None
    ) -> bool:
        return not upstream.system_prompt or (
            budget.total_tokens_with_system_prompt(merged_prompt or "") <= self.max_input_tokens
        )

    def _node_input_budget_error(self) -> ValueError:
        return ValueError(
            f"合并节点提示词后，输入 token 估算超过组预算 "
            f"{self.max_input_tokens} tokens，未调用上游。"
        )

    async def _record_success(self, upstream: UpstreamState, latency_ms: int) -> None:
        async with self._state_lock:
            previous_category = upstream.last_category
            previous_disposition = upstream.last_disposition
            upstream.calls += 1
            upstream.successes += 1
            upstream.consecutive_failures = 0
            upstream.circuit_open_until = 0.0
            upstream.last_error = ""
            upstream.last_latency_ms = latency_ms
            upstream.last_category = ""
            upstream.last_disposition = ""
        if previous_disposition == DISPOSITION_ROTATE:
            # 只有 rotate_now_report 会触发健康跳过；真实成功是解除它的最强证据。
            _reply_fault(
                "HEALTH_SKIP_CLEAR", "router",
                "真实调用成功，解除该槽位的健康跳过",
                category=previous_category, disposition=DISPOSITION_IGNORE,
                slot=upstream.slot,
            )
        if callable(self.health_recorder) and upstream.slot:
            # 真实调用成功是比探针更强的证据：直接把该槽位写成健康，
            # 让下一次自动路由立即解除健康跳过，不必等 TTL 或手动检测。
            protocol = "Chat Completions"
            if upstream.api_type in {"image_to_text", "multimodal"}:
                protocol = f"Chat Completions（{API_TYPE_LABELS[upstream.api_type]}）"
            try:
                self.health_recorder(
                    upstream.slot,
                    {
                        "ok": True,
                        "checked_at": int(time.time()),
                        "latency_ms": latency_ms,
                        "status": "正常",
                        "http_status": 200,
                        "error_type": None,
                        "disposition": DISPOSITION_IGNORE,
                        "api_type": upstream.api_type,
                        "protocol": protocol,
                    },
                )
            except Exception as exc:
                # 记账失败不能推翻已经成功的模型调用。
                logger.warning(
                    "[MultiApiRouter] 回写成功健康状态失败：%s。",
                    self._safe_error(exc),
                )

    @staticmethod
    def _safe_error(exc: Exception) -> str:
        status = _error_status(exc)
        label = type(exc).__name__
        return f"{label} (HTTP {status})" if status else label

    async def _record_failure(
        self, upstream: UpstreamState, exc: Exception, latency_ms: int
    ) -> None:
        safe_error = self._safe_error(exc)
        category, disposition = classify(exc)
        # 分类结果已经落在下面的失败日志里；这里只补「为什么没认出来」的锚点。
        if _error_status(exc) is None:
            match = _TEXT_STATUS.search(_error_text(exc))
            if match:
                _reply_fault(
                    "PLAINTEXT_STATUS_UNPARSED", "router",
                    f"文案含 HTTP {match.group(1)}，但异常没有 status_code，按未知错误处理",
                    category=category, disposition=disposition, slot=upstream.slot,
                )
            elif (isinstance(exc, (ConnectionError, OSError))
                  and category == CATEGORY_UNKNOWN):
                # TimeoutError 也是 OSError 子类，但已有明确分类，不算「未知」。
                _reply_fault(
                    "RAW_CONN_UNKNOWN", "router",
                    f"连接类异常 {type(exc).__name__} 未命中连接分类，按未知错误处理",
                    category=category, disposition=disposition, slot=upstream.slot,
                )
        async with self._state_lock:
            upstream.calls += 1
            upstream.failures += 1
            upstream.consecutive_failures += 1
            upstream.last_error = safe_error
            upstream.last_latency_ms = latency_ms
            upstream.last_category = category
            upstream.last_disposition = disposition
            upstream.circuit_open_until = 0.0
        logger.warning(
            "[MultiApiRouter] 上游 %s 调用失败：%s；分类 %s/%s，将尝试下一个上游。",
            upstream.name,
            safe_error,
            category,
            disposition,
        )

    def _health_skip_reason(self, upstream: UpstreamState) -> str:
        """自动路由只跳过 rotate_now_report，不移除上游。

        临时超时、连接错误、429 与 5xx 只用于展示，不能冻结真实请求；
        只有近期检测确认的认证/接口/额度等配置错误才参与自动跳过。
        """
        # 固定选择某个 API 时必须真实调用目标，不能被自动路由的健康跳过策略拦截。
        if (
            self.pinned_slot
            or not self.skip_unhealthy
            or not callable(self.health_lookup)
        ):
            return ""
        try:
            result = self.health_lookup(upstream.slot)
        except Exception:
            return ""
        if not isinstance(result, dict) or result.get("ok"):
            return ""
        checked_at = int(result.get("checked_at") or 0)
        if checked_at and time.time() - checked_at > self.health_skip_ttl_seconds:
            # 检测结果过期（例如插件刚启动、长时间未复检），不据此拦截真实请求。
            return ""
        status_code = result.get("http_status")
        disposition = str(result.get("disposition") or "").strip()
        if not disposition:
            # 兼容旧检测结果：只让明确的错误状态码参与判定，2xx/空响应不拦截。
            if not isinstance(status_code, int) or status_code < 400:
                return ""
            _, disposition = classify(result)
        if disposition != DISPOSITION_ROTATE:
            return ""
        status = str(result.get("status") or "健康检查未通过")
        # 带上具体状态码，日志和页面可区分不同错误。
        return f"{status} / HTTP {status_code}" if status_code is not None else status

    @staticmethod
    def _retryable_error(exc: Exception) -> bool:
        """同上游重试与否完全由 classify() 的 disposition 决定。"""
        return classify(exc)[1] == DISPOSITION_RETRY

    async def _call_fallback(
        self,
        *,
        prompt: str | None,
        image_urls: list[str] | None,
        audio_urls: list[str] | None,
        func_tool: ToolSet | None,
        contexts: list[Message] | list[dict] | None,
        system_prompt: str | None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None,
        extra_user_content_parts: list[ContentPart] | None,
        tool_choice: Literal["auto", "required"],
        kwargs: dict,
    ) -> LLMResponse | None:
        """所有上游真实调用都失败后，回退到主模型一次。

        健康检查跳过不算真实失败，不会触发回退；指定上游模式也不回退，
        以保证调用方选中某个 API 时行为可预期。
        """
        if (
            self.pinned_slot
            or not self.fallback_to_main
            or not callable(self.fallback_resolver)
        ):
            return None
        try:
            fallback = self.fallback_resolver()
            if inspect.isawaitable(fallback):
                fallback = await fallback
        except Exception as exc:
            logger.warning(
                "[MultiApiRouter] 解析主模型失败，无法回退：%s",
                self._safe_error(exc),
            )
            return None
        if fallback is None or fallback is self:
            return None
        logger.warning(
            "[MultiApiRouter] 所有上游真实调用失败，回退到主模型 %s。",
            getattr(fallback.meta(), "id", "<unknown>"),
        )
        return await fallback.text_chat(
            prompt=prompt,
            image_urls=image_urls,
            audio_urls=audio_urls,
            func_tool=func_tool,
            contexts=contexts,
            system_prompt=system_prompt,
            tool_calls_result=tool_calls_result,
            model=None,
            extra_user_content_parts=extra_user_content_parts,
            tool_choice=tool_choice,
            **kwargs,
        )

    async def _call_once(
        self,
        upstream: UpstreamState,
        *,
        prompt: str | None,
        image_urls: list[str] | None,
        audio_urls: list[str] | None,
        func_tool: ToolSet | None,
        contexts: list[Message] | list[dict] | None,
        system_prompt: str | None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None,
        extra_user_content_parts: list[ContentPart] | None,
        tool_choice: Literal["auto", "required"],
        kwargs: dict,
        deadline: float | None = None,
        rate_limit_trace: dict | None = None,
        single_attempt: bool = False,
        clamp_output: bool = True,
        transport_retries: int = 1,
    ) -> LLMResponse:
        if func_tool and not func_tool.empty() and not upstream.supports_tools:
            raise RuntimeError("upstream does not support tool calls")

        payloads, _ = await upstream.client._prepare_chat_payload(
            prompt,
            image_urls,
            audio_urls,
            contexts,
            system_prompt,
            tool_calls_result,
            model=upstream.client.get_model(),
            extra_user_content_parts=extra_user_content_parts,
        )
        if clamp_output:
            token_field = "max_tokens"
            if self.router_mode == ROUTER_MODE_GROUP:
                token_field = (
                    "max_completion_tokens" if kwargs.get("max_completion_tokens") is not None
                    else upstream.client.provider_config.get("router_output_token_field", "max_tokens")
                )
            requested_max = kwargs.get(token_field)
            if requested_max is None:
                requested_max = kwargs.get("max_tokens")
            payloads[token_field] = self._bounded_int(
                requested_max, self.max_output_tokens, 1, self.max_output_tokens
            )
        else:
            for field in ("max_tokens", "max_completion_tokens"):
                if kwargs.get(field) is not None:
                    payloads[field] = kwargs[field]
        for key in (
            "temperature",
            "top_p",
            "stop",
            "seed",
            "frequency_penalty",
            "presence_penalty",
            "response_format",
        ):
            if key in kwargs and kwargs[key] is not None:
                payloads[key] = kwargs[key]
        if func_tool and not func_tool.empty():
            payloads["tool_choice"] = tool_choice
        # 首次调用不计入重试次数；设为 0 时每个上游只调用一次。
        max_calls = 1 if single_attempt else self.upstream_retry_count + 1
        # 仅用于 [RateLimit] 留痕：不参与重试判定、等待与切换。
        rate_limit_retried = False
        rate_limit_wait = 0.0
        for attempt in range(max_calls):
            try:
                # _query 会改写 payload，重试必须复用相同输入；SDK 本层只尝试一次。
                response = await upstream.client._query(
                    deepcopy(payloads),
                    func_tool,
                    request_max_retries=transport_retries,
                    conversation_id=kwargs.get("conversation_id"),
                )
                if rate_limit_retried:
                    _log_rate_limit_resolved(
                        upstream,
                        None,
                        retried=True,
                        wait_s=rate_limit_wait,
                        result="success",
                        next_action="return_to_caller",
                    )
                if upstream.system_prompt and getattr(response, "role", "") == "err":
                    return LLMResponse("err", completion_text="上游返回聊天错误。")
                return response
            except Exception as exc:
                rate_limited = _error_status(exc) == 429
                if rate_limited:
                    if rate_limit_trace is not None:
                        rate_limit_trace["hit"] = True
                    _log_rate_limit_received(upstream, exc, attempt + 1, max_calls)
                if attempt + 1 >= max_calls or not self._retryable_error(exc):
                    if rate_limited or rate_limit_retried:
                        _log_rate_limit_resolved(
                            upstream,
                            exc,
                            retried=rate_limit_retried,
                            wait_s=rate_limit_wait,
                            result="failed" if rate_limit_retried else "not_retried",
                            next_action=(
                                "raise_to_caller" if self.pinned_slot else "rotate"
                            ),
                        )
                    if self.router_mode == ROUTER_MODE_STANDALONE and upstream.system_prompt:
                        safe_error = self._safe_error(exc)
                        if isinstance(exc, (TimeoutError, APITimeoutError)):
                            raise TimeoutError(safe_error) from None
                        raise StandaloneUpstreamError(safe_error, _error_status(exc)) from None
                    raise
                # 上游给了 Retry-After 就优先遵守，否则用固定配置间隔；
                # 两种等待都要通过下面的总预算校验，绝不无限期占用路由时间片。
                retry_after = _retry_after_seconds(exc)
                delay = (
                    retry_after
                    if retry_after is not None
                    else self.retry_interval_seconds
                )
                # 只有剩余总预算够「一次完整调用 + 重试间隔」时才重试；
                # 否则外层 wait_for 会在中途截断，等于白占一个上游的时间片。
                if deadline is not None:
                    left = deadline - time.monotonic()
                    if left < self.request_timeout_seconds + delay:
                        logger.warning(
                            "[MultiApiRouter] 上游 %s 剩余预算 %.1fs，不足一次完整重试"
                            "（单次超时 %ds + 重试间隔 %.2fs），跳过重试并切换下一个上游。",
                            upstream.name,
                            max(left, 0.0),
                            self.request_timeout_seconds,
                            delay,
                        )
                        if rate_limited or rate_limit_retried:
                            _log_rate_limit_resolved(
                                upstream,
                                exc,
                                retried=rate_limit_retried,
                                wait_s=rate_limit_wait,
                                result="budget_exhausted",
                                next_action=(
                                    "raise_to_caller" if self.pinned_slot else "rotate"
                                ),
                            )
                        raise RetryBudgetExhausted(
                            f"{upstream.name} 剩余预算不足，未重试", exc
                        ) from exc
                logger.warning(
                    "[MultiApiRouter] 上游 %s 临时异常：%s；%.2fs 后重试（%s/%s）。",
                    upstream.name, self._safe_error(exc), delay,
                    attempt + 1, self.upstream_retry_count,
                )
                if rate_limited:
                    rate_limit_retried = True
                    rate_limit_wait += delay
                # 外层总时限同时覆盖本次等待；取消直接传播，不执行或重放工具。
                await asyncio.sleep(delay)

    async def _text_chat_standalone(
        self,
        *,
        prompt: str | None,
        image_urls: list[str] | None,
        audio_urls: list[str] | None,
        func_tool: ToolSet | None,
        contexts: list[Message] | list[dict] | None,
        system_prompt: str | None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None,
        extra_user_content_parts: list[ContentPart] | None,
        tool_choice: Literal["auto", "required"],
        kwargs: dict,
    ) -> LLMResponse:
        """散节点：只转发一次。

        不压缩上下文、不检查 Router 输入/输出预算、不重试、不降级、不跳过
        健康状态，也不回退宿主。硬上限是唯一由 Router 施加的超时，且只在
        全局开关打开时存在。
        """
        if not self.upstreams:
            raise RouterConfigError(
                f"散节点 {self.meta().id} 未启用或连接信息不完整，"
                "请在公共池中检查 API Base / Key / 模型。"
            )
        upstream = self.upstreams[0]
        call = self._call_once(
            upstream,
            prompt=prompt,
            image_urls=image_urls,
            audio_urls=audio_urls,
            func_tool=func_tool,
            contexts=contexts,
            system_prompt=upstream.merge_system_prompt(system_prompt),
            tool_calls_result=tool_calls_result,
            extra_user_content_parts=extra_user_content_parts,
            tool_choice=tool_choice,
            kwargs=kwargs,
            single_attempt=True,
            clamp_output=False,
            transport_retries=0,
        )
        if self.standalone_hard_cap_enabled:
            return await asyncio.wait_for(
                call, timeout=self.standalone_hard_cap_seconds
            )
        return await call

    def _time_slot_now(self) -> datetime:
        tz = router_pool.timezone_for(
            self.time_slot_timezone_mode,
            self.time_slot_timezone_offset_minutes,
        )
        return datetime.now(tz)

    def _active_time_slot(self, now: datetime) -> dict | None:
        # Match the calendar day in the group's timezone, including the early
        # portion of an overnight slot. Unselected days use the default API.
        if (now.weekday() + 1) % 7 not in router_pool.time_slot_weekdays(self.group):
            return None
        schedule = self.group.get("schedule") if isinstance(self.group, Mapping) else []
        enabled = [
            item for item in schedule or []
            if isinstance(item, Mapping) and bool(item.get("enabled", True))
        ]
        hits = []
        for item in enabled:
            start = router_pool.parse_hhmm(item.get("start"))
            end = router_pool.parse_hhmm(
                item.get("end"), allow_end_of_day=True
            )
            if start is None or end is None or start == end:
                raise TimeSlotGroupPending(
                    f"时段组「{self.group.get('name') or self.group_id}」的时间段"
                    f"（{item.get('id')}）格式无效，暂不支持执行。"
                )
            now_minutes = now.hour * 60 + now.minute
            if start < end:
                hit = start <= now_minutes < end
            else:
                # 跨天：22:00–08:00 = [22:00, 24:00) ∪ [00:00, 08:00)
                hit = now_minutes >= start or now_minutes < end
            if hit:
                hits.append(item)
        if len(hits) > 1:
            hit_ids = "、".join(str(item.get("id")) for item in hits)
            raise TimeSlotGroupPending(
                f"时段组「{self.group.get('name') or self.group_id}」当前命中多个"
                f"重叠时段（{hit_ids}）；已拒绝执行，请先修正重叠配置。"
            )
        return hits[0] if hits else None

    async def _text_chat_time_slot(
        self,
        *,
        prompt: str | None,
        image_urls: list[str] | None,
        audio_urls: list[str] | None,
        func_tool: ToolSet | None,
        contexts: list[Message] | list[dict] | None,
        system_prompt: str | None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None,
        model: str | None,
        extra_user_content_parts: list[ContentPart] | None,
        tool_choice: Literal["auto", "required"],
        kwargs: dict,
    ) -> LLMResponse:
        """时段组：命中时段只调该 API 一次，失败后转默认 API。

        默认 API 使用组级重试次数和间隔，重试完仍失败就返回错误；时段 API
        和默认 API 共用组总预算，不跨组、不回退宿主。
        """
        del model
        default_upstream = self.time_slot_default_upstream
        if default_upstream is None:
            raise RouterConfigError(
                f"时段组「{self.group.get('name') or self.group_id}」没有可用的默认 API；"
                "请在组编辑器里设置一个存在且配置完整的默认 API。"
            )
        current_in_contexts = (
            bool(contexts) and prompt is None and not image_urls and not audio_urls
        )
        if self.history_image_compaction_enabled:
            contexts, _ = compact_contexts(
                contexts, current_in_contexts=current_in_contexts
            )
        try:
            budget = measure_request(
                prompt, contexts, system_prompt, image_urls=image_urls,
                extra_user_content_parts=extra_user_content_parts, func_tool=func_tool,
                tool_calls_result=tool_calls_result,
                current_in_contexts=current_in_contexts,
                max_image_bytes=self.max_image_bytes,
                max_total_image_bytes=self.max_total_image_bytes,
                max_image_count=self.max_image_count,
            )
        except ValueError as exc:
            _reply_fault(
                "BUDGET_VALUEERROR", "router", f"{exc}（时段组输入预算校验失败）",
                category=CATEGORY_UNKNOWN, disposition=DISPOSITION_ROTATE,
            )
            raise
        if budget.total_tokens > self.max_input_tokens:
            raise ValueError(
                f"输入 token 估算 {budget.total_tokens} 超过时段组预算 "
                f"{self.max_input_tokens} tokens，未调用上游。"
            )
        needs_tools = bool(func_tool and not func_tool.empty())
        if needs_tools and not default_upstream.supports_tools:
            raise RouterConfigError(
                "本次请求需要调用工具，但时段组的默认 API 没有声明支持工具调用；"
                "已按原样失败，未执行任何工具调用。"
            )
        now = self._time_slot_now()
        active_slot = self._active_time_slot(now)
        deadline = time.monotonic() + self.total_budget_seconds
        errors: list[str] = []
        acquired = False
        calls = 0
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GroupBudgetExhausted(
                    f"时段组「{self.group.get('name') or self.group_id}」"
                    "budget_exhausted：总预算为 0，没有发起调用。"
                )
            try:
                await asyncio.wait_for(self._semaphore.acquire(), timeout=remaining)
                acquired = True
            except TimeoutError as exc:
                raise GroupBudgetExhausted(
                    f"时段组「{self.group.get('name') or self.group_id}」"
                    "budget_exhausted：等待并发槽位时耗尽总预算，未发起调用。"
                ) from exc

            if active_slot is not None:
                slot_api_id = str(active_slot.get("api_id") or "")
                slot_upstream = self.time_slot_upstreams.get(slot_api_id)
                if slot_upstream is None or (needs_tools and not slot_upstream.supports_tools):
                    errors.append(
                        f"时段 {active_slot.get('id')} 的 API 不可用或缺少工具能力"
                    )
                    logger.warning(
                        "[MultiApiRouter] 时段组 %s 命中时段 %s，但 API %s 不可用，"
                        "直接使用默认 API。",
                        self.group.get("id"),
                        active_slot.get("id"),
                        slot_api_id,
                    )
                elif not self._node_input_fits(
                    slot_upstream, budget,
                    slot_prompt := slot_upstream.merge_system_prompt(system_prompt),
                ):
                    errors.append("时段 API 合并节点提示词后超过组输入预算")
                else:
                    remaining = deadline - time.monotonic()
                    if remaining < self.per_try_timeout_seconds:
                        raise GroupBudgetExhausted(
                            f"时段组「{self.group.get('name') or self.group_id}」"
                            f"budget_exhausted：剩余预算 {max(remaining, 0):.1f}s，"
                            f"不够时段 API 单次超时 {self.per_try_timeout_seconds}s；"
                            "已停止，不硬拖。"
                        )
                    calls += 1
                    started = time.monotonic()
                    try:
                        response = await asyncio.wait_for(
                            self._call_once(
                                slot_upstream,
                                prompt=prompt,
                                image_urls=image_urls,
                                audio_urls=audio_urls,
                                func_tool=func_tool,
                                contexts=contexts,
                                system_prompt=slot_prompt,
                                tool_calls_result=tool_calls_result,
                                extra_user_content_parts=extra_user_content_parts,
                                tool_choice=tool_choice,
                                kwargs=kwargs,
                                single_attempt=True,
                                transport_retries=0,
                            ),
                            timeout=self.per_try_timeout_seconds,
                        )
                        latency_ms = int((time.monotonic() - started) * 1000)
                        if _blank_completion(response):
                            if not self.empty_response_degrade:
                                await self._record_success(slot_upstream, latency_ms)
                                return response
                            await self._record_failure(
                                slot_upstream, RuntimeError("empty response"), latency_ms
                            )
                            errors.append(f"{slot_upstream.name}: 空响应")
                        else:
                            await self._record_success(slot_upstream, latency_ms)
                            return response
                    except Exception as exc:
                        latency_ms = int((time.monotonic() - started) * 1000)
                        await self._record_failure(slot_upstream, exc, latency_ms)
                        errors.append(
                            f"{slot_upstream.name}: {self._safe_error(exc)}"
                        )
                        logger.warning(
                            "[MultiApiRouter] 时段组 %s 命中时段 API %s 失败：%s；"
                            "不重试，转默认 API。",
                            self.group.get("id"),
                            slot_upstream.name,
                            self._safe_error(exc),
                        )

            default_prompt = default_upstream.merge_system_prompt(system_prompt)
            if self._node_input_fits(default_upstream, budget, default_prompt):
                max_default_attempts = max(1, self.retry_count_per_node + 1)
            elif calls == 0:
                raise self._node_input_budget_error()
            else:
                errors.append("默认 API 合并节点提示词后超过组输入预算")
                max_default_attempts = 0
            for attempt in range(max_default_attempts):
                remaining = deadline - time.monotonic()
                need = float(self.per_try_timeout_seconds)
                more_attempts = attempt + 1 < max_default_attempts
                if more_attempts:
                    need += self.retry_interval_seconds
                if remaining < need:
                    raise GroupBudgetExhausted(
                        f"时段组「{self.group.get('name') or self.group_id}」"
                        f"budget_exhausted：剩余预算 {max(remaining, 0):.1f}s，"
                        f"不够默认 API 完整尝试（单次 {self.per_try_timeout_seconds}s"
                        + (
                            f" + 重试间隔 {self.retry_interval_seconds:g}s"
                            if more_attempts
                            else ""
                        )
                        + "）；已停止，不硬拖。"
                    )
                calls += 1
                started = time.monotonic()
                try:
                    response = await asyncio.wait_for(
                        self._call_once(
                            default_upstream,
                            prompt=prompt,
                            image_urls=image_urls,
                            audio_urls=audio_urls,
                            func_tool=func_tool,
                            contexts=contexts,
                            system_prompt=default_prompt,
                            tool_calls_result=tool_calls_result,
                            extra_user_content_parts=extra_user_content_parts,
                            tool_choice=tool_choice,
                            kwargs=kwargs,
                            single_attempt=True,
                            transport_retries=0,
                        ),
                        timeout=self.per_try_timeout_seconds,
                    )
                    latency_ms = int((time.monotonic() - started) * 1000)
                    if _blank_completion(response):
                        if not self.empty_response_degrade:
                            await self._record_success(default_upstream, latency_ms)
                            return response
                        await self._record_failure(
                            default_upstream, RuntimeError("empty response"), latency_ms
                        )
                        errors.append(f"{default_upstream.name}: 空响应")
                        blank_failure = True
                    else:
                        await self._record_success(default_upstream, latency_ms)
                        return response
                except Exception as exc:
                    latency_ms = int((time.monotonic() - started) * 1000)
                    await self._record_failure(default_upstream, exc, latency_ms)
                    category, disposition = classify(exc)
                    token = router_pool.CATEGORY_TO_TOKEN.get(category, "unknown")
                    errors.append(
                        f"{default_upstream.name}: {self._safe_error(exc)}"
                    )
                    blank_failure = False
                    can_retry = (
                        more_attempts
                        and disposition == DISPOSITION_RETRY
                        and token in self.retry_on
                    )
                    if can_retry:
                        logger.warning(
                            "[MultiApiRouter] 时段组 %s 默认 API 失败：%s；"
                            "%.2fs 后重试（%s/%s）。",
                            self.group.get("id"),
                            self._safe_error(exc),
                            self.retry_interval_seconds,
                            attempt + 1,
                            max_default_attempts - 1,
                        )
                        if self.retry_interval_seconds > 0:
                            await asyncio.sleep(self.retry_interval_seconds)
                        continue
                    raise RuntimeError(
                        f"时段组「{self.group.get('name') or self.group_id}」"
                        f"默认 API 失败，已发起 {calls} 次调用：{'; '.join(errors)}"
                    ) from (None if default_upstream.system_prompt else exc)
                if blank_failure:
                    if attempt + 1 < max_default_attempts:
                        logger.warning(
                            "[MultiApiRouter] 时段组 %s 默认 API 空响应，按失败重试"
                            "（%s/%s）。",
                            self.group.get("id"),
                            attempt + 1,
                            max_default_attempts - 1,
                        )
                        if self.retry_interval_seconds > 0:
                            await asyncio.sleep(self.retry_interval_seconds)
                        continue
                    break
        finally:
            if acquired:
                self._semaphore.release()

        raise RuntimeError(
            f"时段组「{self.group.get('name') or self.group_id}」失败，"
            f"已发起 {calls} 次调用：{'; '.join(errors)}"
        )

    async def _text_chat_group(
        self,
        *,
        prompt: str | None,
        image_urls: list[str] | None,
        audio_urls: list[str] | None,
        func_tool: ToolSet | None,
        contexts: list[Message] | list[dict] | None,
        system_prompt: str | None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None,
        model: str | None,
        extra_user_content_parts: list[ContentPart] | None,
        tool_choice: Literal["auto", "required"],
        kwargs: dict,
    ) -> LLMResponse:
        """组内按 order 路由：先重试同一节点，再降级下一个。

        预算不足一次完整尝试时立即报 budget_exhausted；只在组内降级，
        不跨组，也不回退宿主主模型。
        """
        current_in_contexts = (
            bool(contexts) and prompt is None and not image_urls and not audio_urls
        )
        if self.history_image_compaction_enabled:
            contexts, _ = compact_contexts(
                contexts, current_in_contexts=current_in_contexts
            )
        try:
            budget = measure_request(
                prompt, contexts, system_prompt, image_urls=image_urls,
                extra_user_content_parts=extra_user_content_parts, func_tool=func_tool,
                tool_calls_result=tool_calls_result,
                current_in_contexts=current_in_contexts,
                max_image_bytes=self.max_image_bytes,
                max_total_image_bytes=self.max_total_image_bytes,
                max_image_count=self.max_image_count,
            )
        except ValueError as exc:
            _reply_fault(
                "BUDGET_VALUEERROR", "router", f"{exc}（组输入预算校验失败）",
                category=CATEGORY_UNKNOWN, disposition=DISPOSITION_ROTATE,
            )
            raise
        if budget.total_tokens > self.max_input_tokens:
            raise ValueError(
                f"输入 token 估算 {budget.total_tokens} 超过路由组预算 "
                f"{self.max_input_tokens} tokens，未调用上游。"
            )
        if not self.upstreams:
            raise RouterConfigError(
                f"路由组「{self.group.get('name') or self.group_id}」没有可用成员，"
                "请在组编辑器里添加已启用且配置完整的 API。"
            )
        candidates = list(self.upstreams)
        if model:
            pinned = [item for item in candidates if item.client.get_model() == model]
            if not pinned:
                raise RouterConfigError(
                    f"路由组「{self.group.get('name') or self.group_id}」"
                    f"没有模型 {model} 的成员。"
                )
            candidates = pinned
        needs_tools = bool(func_tool and not func_tool.empty())
        if needs_tools:
            candidates = [item for item in candidates if item.supports_tools]
            if not candidates:
                raise RouterConfigError(
                    "本次请求需要调用工具，但该路由组没有声明支持工具调用的成员；"
                    "已按原样失败，未执行任何工具调用。"
                )

        deadline = time.monotonic() + self.total_budget_seconds
        errors: list[str] = []
        health_skipped: list[str] = []
        calls = 0
        nodes_used = 0
        input_skips = 0
        acquired = False
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GroupBudgetExhausted(
                    f"路由组「{self.group.get('name') or self.group_id}」"
                    "budget_exhausted：总预算为 0，没有发起调用。"
                )
            try:
                await asyncio.wait_for(self._semaphore.acquire(), timeout=remaining)
                acquired = True
            except TimeoutError as exc:
                raise GroupBudgetExhausted(
                    f"路由组「{self.group.get('name') or self.group_id}」"
                    "budget_exhausted：等待并发槽位时耗尽总预算，未发起调用。"
                ) from exc

            for upstream in candidates:
                if nodes_used >= self.group_max_nodes or calls >= self.group_max_attempts:
                    break
                node_prompt = upstream.merge_system_prompt(system_prompt)
                if not self._node_input_fits(upstream, budget, node_prompt):
                    input_skips += 1
                    continue
                skip_reason = self._health_skip_reason(upstream)
                if skip_reason:
                    health_skipped.append(f"{upstream.name}: {skip_reason}")
                    logger.warning(
                        "[MultiApiRouter] 组 %s 跳过不健康成员 %s：%s。",
                        self.group.get("id"),
                        upstream.name,
                        skip_reason,
                    )
                    continue
                nodes_used += 1
                retries = 0
                while True:
                    if calls >= self.group_max_attempts:
                        break
                    remaining = deadline - time.monotonic()
                    need = float(self.per_try_timeout_seconds)
                    if retries < self.retry_count_per_node:
                        need += self.retry_interval_seconds
                    if remaining < need:
                        raise GroupBudgetExhausted(
                            f"路由组「{self.group.get('name') or self.group_id}」"
                            f"budget_exhausted：剩余预算 {max(remaining, 0):.1f}s，"
                            f"不够一次完整尝试"
                            f"（单次超时 {self.per_try_timeout_seconds}s"
                            + (
                                f" + 重试间隔 {self.retry_interval_seconds:g}s"
                                if retries < self.retry_count_per_node
                                else ""
                            )
                            + f"）；已停止，不硬拖。"
                        )
                    calls += 1
                    started = time.monotonic()
                    try:
                        response = await asyncio.wait_for(
                            self._call_once(
                                upstream,
                                prompt=prompt,
                                image_urls=image_urls,
                                audio_urls=audio_urls,
                                func_tool=func_tool,
                                contexts=contexts,
                                system_prompt=node_prompt,
                                tool_calls_result=tool_calls_result,
                                extra_user_content_parts=extra_user_content_parts,
                                tool_choice=tool_choice,
                                kwargs=kwargs,
                                single_attempt=True,
                                transport_retries=0,
                            ),
                            timeout=self.per_try_timeout_seconds,
                        )
                        latency_ms = int((time.monotonic() - started) * 1000)
                        if _blank_completion(response):
                            if not self.empty_response_degrade:
                                await self._record_success(upstream, latency_ms)
                                return response
                            await self._record_failure(
                                upstream, RuntimeError("empty response"), latency_ms
                            )
                            errors.append(f"{upstream.name}: 空响应（已降级）")
                            _reply_fault(
                                "EMPTY_RESPONSE_DEGRADE", "router",
                                f"组 {self.group.get('id')} 空响应按失败处理并降级",
                                category="empty_response",
                                disposition=DISPOSITION_ROTATE,
                                slot=upstream.slot,
                            )
                            break
                        await self._record_success(upstream, latency_ms)
                        return response
                    except Exception as exc:
                        latency_ms = int((time.monotonic() - started) * 1000)
                        await self._record_failure(upstream, exc, latency_ms)
                        category, disposition = classify(exc)
                        token = router_pool.CATEGORY_TO_TOKEN.get(category, "unknown")
                        errors.append(f"{upstream.name}: {self._safe_error(exc)}")
                        can_retry = (
                            retries < self.retry_count_per_node
                            and disposition == DISPOSITION_RETRY
                            and token in self.retry_on
                        )
                        if can_retry:
                            retries += 1
                            logger.warning(
                                "[MultiApiRouter] 组 %s 成员 %s 失败：%s；"
                                "%.2fs 后原地重试（%s/%s）。",
                                self.group.get("id"),
                                upstream.name,
                                self._safe_error(exc),
                                self.retry_interval_seconds,
                                retries,
                                self.retry_count_per_node,
                            )
                            if self.retry_interval_seconds > 0:
                                await asyncio.sleep(self.retry_interval_seconds)
                            continue
                        if token not in self.degrade_on:
                            failure = RuntimeError(
                                f"路由组「{self.group.get('name') or self.group_id}」"
                                f"成员 {upstream.name} 失败（{token}），"
                                "该错误类型不在 degrade_on 内，已停止，不换下一个成员。"
                            )
                            if upstream.system_prompt:
                                raise failure from None
                            raise failure
                        break
        finally:
            if acquired:
                self._semaphore.release()

        if calls == 0:
            if input_skips == len(candidates):
                raise self._node_input_budget_error()
            detail = "；".join(health_skipped) or "没有可用成员"
            raise RouterConfigError(f"路由组没有可调用的成员：{detail}。")
        raise RuntimeError(
            f"路由组「{self.group.get('name') or self.group_id}」失败，"
            f"已发起 {calls} 次调用：{'; '.join(errors)}"
        )

    async def text_chat(
        self,
        prompt: str | None = None,
        session_id: str | None = None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        func_tool: ToolSet | None = None,
        contexts: list[Message] | list[dict] | None = None,
        system_prompt: str | None = None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None = None,
        model: str | None = None,
        extra_user_content_parts: list[ContentPart] | None = None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs,
    ) -> LLMResponse:
        del session_id, request_max_retries
        if self.router_mode == ROUTER_MODE_STANDALONE:
            return await self._text_chat_standalone(
                prompt=prompt,
                image_urls=image_urls,
                audio_urls=audio_urls,
                func_tool=func_tool,
                contexts=contexts,
                system_prompt=system_prompt,
                tool_calls_result=tool_calls_result,
                extra_user_content_parts=extra_user_content_parts,
                tool_choice=tool_choice,
                kwargs=kwargs,
            )
        if self.router_mode == ROUTER_MODE_GROUP:
            if self.group_type == router_pool.GROUP_TIME_SLOT:
                return await self._text_chat_time_slot(
                    prompt=prompt,
                    image_urls=image_urls,
                    audio_urls=audio_urls,
                    func_tool=func_tool,
                    contexts=contexts,
                    system_prompt=system_prompt,
                    tool_calls_result=tool_calls_result,
                    model=model,
                    extra_user_content_parts=extra_user_content_parts,
                    tool_choice=tool_choice,
                    kwargs=kwargs,
                )
            return await self._text_chat_group(
                prompt=prompt,
                image_urls=image_urls,
                audio_urls=audio_urls,
                func_tool=func_tool,
                contexts=contexts,
                system_prompt=system_prompt,
                tool_calls_result=tool_calls_result,
                model=model,
                extra_user_content_parts=extra_user_content_parts,
                tool_choice=tool_choice,
                kwargs=kwargs,
            )
        # 发送副本在路由边界压缩；不替换 runner 的消息，原生历史仍保存原图。
        current_in_contexts = bool(contexts) and prompt is None and not image_urls and not audio_urls
        if self.history_image_compaction_enabled:
            contexts, _ = compact_contexts(contexts, current_in_contexts=current_in_contexts)
        try:
            budget = measure_request(
                prompt, contexts, system_prompt, image_urls=image_urls,
                extra_user_content_parts=extra_user_content_parts, func_tool=func_tool,
                tool_calls_result=tool_calls_result, current_in_contexts=current_in_contexts,
                max_image_bytes=self.max_image_bytes,
                max_total_image_bytes=self.max_total_image_bytes,
                max_image_count=self.max_image_count,
            )
        except ValueError as exc:
            # 预算/格式校验是确定性失败，但调用方只看到无状态码的 ValueError。
            _reply_fault(
                "BUDGET_VALUEERROR", "router", f"{exc}（确定性失败，调用方可能按可重试处理）",
                category=CATEGORY_UNKNOWN, disposition=DISPOSITION_ROTATE,
            )
            raise
        size = budget.text_chars
        if size > self.max_input_chars:
            _reply_fault(
                "BUDGET_VALUEERROR", "router",
                f"输入字符数 {size} 超过路由预算 {self.max_input_chars}，未调用上游"
                "（确定性失败，调用方可能按可重试处理）",
                category=CATEGORY_UNKNOWN, disposition=DISPOSITION_ROTATE,
            )
            raise ValueError(
                f"输入字符数 {size} 超过路由预算 {self.max_input_chars}，未调用上游。"
            )
        if not self.upstreams:
            if self.pinned_slot:
                _reply_fault(
                    "CONFIG_ERROR_DISPOSITION", "router",
                    f"指定上游 #{self.pinned_slot} 未启用或配置不完整，路由判 fail_report",
                    category=CATEGORY_CONFIG, disposition=DISPOSITION_FAIL,
                    slot=self.pinned_slot,
                )
                raise RouterConfigError(
                    f"指定上游 #{self.pinned_slot} 未启用或配置不完整，"
                    "请在多 API 路由插件中检查。"
                )
            _reply_fault(
                "CONFIG_ERROR_DISPOSITION", "router",
                "没有可用上游，路由判 fail_report",
                category=CATEGORY_CONFIG, disposition=DISPOSITION_FAIL,
            )
            raise RouterConfigError(
                "多 API 路由器没有可用上游，请先在插件配置中填写 API。"
            )

        # 指定了 model 时，只走 model 匹配的上游（供「智能过滤」等插件锁定
        # 路由下某个具体模型，跳过优先级自动降级）；未指定则保持原降级链路。
        # 指定上游模式下 self.upstreams 已只有一个，不受 model 影响。
        candidates = self.upstreams
        if model and not self.pinned_slot:
            pinned = [u for u in self.upstreams if u.client.get_model() == model]
            if pinned:
                candidates = pinned

        errors: list[str] = []
        health_skipped: list[str] = []
        quota_seen = False  # 仅用于聚合错误锚点，不参与任何路由判断。
        # 仅用于 [RateLimit] 留痕：记录本次请求是否遇到过 429，不参与任何路由判断。
        rate_limit_trace: dict[str, bool] = {"hit": False}
        attempts = 0
        route_timed_out = False
        # 排队、单上游重试与备用切换共用总时限，指定上游也不能无限等待。
        deadline = time.monotonic() + self.route_timeout_seconds
        # 带工具请求：只考虑声明支持工具的上游；一个都没有时明确报错，
        # 绝不静默丢掉工具、假装执行成功。
        needs_tools = bool(func_tool and not func_tool.empty())
        if needs_tools:
            candidates = [u for u in candidates if u.supports_tools]
            if not candidates:
                _reply_fault(
                    "CONFIG_ERROR_DISPOSITION", "router",
                    "请求需要工具但没有声明支持工具的上游，路由判 fail_report",
                    category=CATEGORY_CONFIG, disposition=DISPOSITION_FAIL,
                )
                raise RouterConfigError(
                    "本次请求需要调用工具，但当前路由没有任何声明支持工具调用的上游；"
                    "已按原样失败，未执行任何工具调用。请在上游列表中勾选"
                    "「支持工具调用」，或改用支持工具的主模型。"
                )
        acquired = False
        try:
            if deadline is None:
                await self._semaphore.acquire()
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    route_timed_out = True
                else:
                    try:
                        await asyncio.wait_for(
                            self._semaphore.acquire(),
                            timeout=remaining,
                        )
                    except TimeoutError:
                        route_timed_out = True
            acquired = not route_timed_out

            for upstream in candidates:
                if route_timed_out or attempts >= self.max_attempts:
                    break
                remaining = (
                    deadline - time.monotonic()
                    if deadline is not None
                    else None
                )
                if remaining is not None and remaining <= 0:
                    route_timed_out = True
                    break
                # 历史调用失败不阻止新请求；只跳过已确认的配置错误。
                skip_reason = self._health_skip_reason(upstream)
                if skip_reason:
                    health_skipped.append(f"{upstream.name}: {skip_reason}")
                    logger.warning(
                        "[MultiApiRouter] 跳过不健康上游 %s（#%d）：%s。",
                        upstream.name,
                        upstream.slot,
                        skip_reason,
                    )
                    continue
                attempts += 1
                started = time.monotonic()
                try:
                    call = self._call_once(
                        upstream,
                        prompt=prompt,
                        image_urls=image_urls,
                        audio_urls=audio_urls,
                        func_tool=func_tool,
                        contexts=contexts,
                        system_prompt=system_prompt,
                        tool_calls_result=tool_calls_result,
                        extra_user_content_parts=extra_user_content_parts,
                        tool_choice=tool_choice,
                        kwargs=kwargs,
                        deadline=deadline,
                        rate_limit_trace=rate_limit_trace,
                    )
                    response = (
                        await asyncio.wait_for(call, timeout=remaining)
                        if remaining is not None
                        else await call
                    )
                    latency_ms = int((time.monotonic() - started) * 1000)
                    await self._record_success(upstream, latency_ms)
                    # 200 空正文在路由侧仍算成功；调用方会按空响应重试，
                    # 这里给出根因锚点，避免只看到调用方反复重试。
                    if _blank_completion(response):
                        _reply_fault(
                            "EMPTY_BODY_200", "router",
                            "HTTP 200 但正文为空且无工具调用，已记为上游成功；"
                            "调用方会按空响应重试",
                            category="empty_response", disposition=DISPOSITION_IGNORE,
                            slot=upstream.slot,
                        )
                    if rate_limit_trace["hit"]:
                        _log_rate_limit_route(
                            "served_by", attempts, f"#{upstream.slot}"
                        )
                    return response
                except RetryBudgetExhausted as exc:
                    latency_ms = int((time.monotonic() - started) * 1000)
                    # 真实失败已记在上游状态里；跳过重试的原因已在 _call_once 单独打日志。
                    await self._record_failure(upstream, exc.last_error, latency_ms)
                    quota_seen = quota_seen or upstream.last_category == CATEGORY_QUOTA
                    rate_limit_trace["hit"] = (
                        rate_limit_trace["hit"]
                        or _error_status(exc.last_error) == 429
                    )
                    errors.append(
                        f"{upstream.name}: {self._safe_error(exc.last_error)}"
                        "（剩余预算不足，未重试）"
                    )
                except Exception as exc:
                    latency_ms = int((time.monotonic() - started) * 1000)
                    await self._record_failure(upstream, exc, latency_ms)
                    quota_seen = quota_seen or upstream.last_category == CATEGORY_QUOTA
                    rate_limit_trace["hit"] = (
                        rate_limit_trace["hit"] or _error_status(exc) == 429
                    )
                    errors.append(f"{upstream.name}: {self._safe_error(exc)}")
                    if (
                        deadline is not None
                        and time.monotonic() >= deadline - 0.01
                    ):
                        route_timed_out = True
                        break
        finally:
            if acquired:
                self._semaphore.release()

        # 只有真实调用失败（attempts > 0）才回退主模型；健康检查跳过不算。
        if attempts > 0 and not route_timed_out:
            try:
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        route_timed_out = True
                        fallback_response = None
                    else:
                        fallback_response = await asyncio.wait_for(
                            self._call_fallback(
                                prompt=prompt,
                                image_urls=image_urls,
                                audio_urls=audio_urls,
                                func_tool=func_tool,
                                contexts=contexts,
                                system_prompt=system_prompt,
                                tool_calls_result=tool_calls_result,
                                extra_user_content_parts=extra_user_content_parts,
                                tool_choice=tool_choice,
                                kwargs=kwargs,
                            ),
                            timeout=remaining,
                        )
                else:
                    fallback_response = await self._call_fallback(
                        prompt=prompt,
                        image_urls=image_urls,
                        audio_urls=audio_urls,
                        func_tool=func_tool,
                        contexts=contexts,
                        system_prompt=system_prompt,
                        tool_calls_result=tool_calls_result,
                        extra_user_content_parts=extra_user_content_parts,
                        tool_choice=tool_choice,
                        kwargs=kwargs,
                    )
            except TimeoutError:
                route_timed_out = True
                fallback_response = None
            except Exception as exc:
                logger.warning(
                    "[MultiApiRouter] 主模型回退也失败：%s。",
                    self._safe_error(exc),
                )
                fallback_response = None
            if fallback_response is not None:
                if rate_limit_trace["hit"]:
                    _log_rate_limit_route("fallback", attempts, "main_model")
                return fallback_response

        if route_timed_out:
            if rate_limit_trace["hit"]:
                _log_rate_limit_route("route_timeout", attempts, "-")
            raise RuntimeError(
                f"多 API 路由超过总时限 {self.route_timeout_seconds} 秒，"
                f"已停止后续调用；已尝试 {attempts} 个上游。"
            )
        if attempts == 0:
            detail = "；".join(health_skipped) or "无可用上游"
            # 文案里嵌了上游状态（如 HTTP 401），调用方可能据此误判为认证错误。
            _reply_fault(
                "HEALTH_SKIP_ALL_401" if "HTTP 401" in detail else "HEALTH_SKIP_ALL",
                "router", f"全部上游被健康跳过：{detail}；路由判 fail_report",
                category=CATEGORY_CONFIG, disposition=DISPOSITION_FAIL,
            )
            raise RouterConfigError(f"没有可调用的上游：{detail}。")
        if quota_seen:
            # 聚合文案只保留 HTTP 429，配额关键字已丢失；调用方会按普通限流重试。
            _reply_fault(
                "AGGREGATE_DROP_QUOTA", "router",
                "配额类失败被聚合为普通 HTTP 429，调用方会重试而不是立即切换",
                category=CATEGORY_QUOTA, disposition=DISPOSITION_ROTATE,
            )
        if rate_limit_trace["hit"]:
            _log_rate_limit_route("failed", attempts, "-")
        raise RuntimeError(
            f"多 API 路由失败，已尝试 {attempts} 个上游：{'; '.join(errors)}"
        )

    async def text_chat_stream(self, **kwargs) -> AsyncGenerator[LLMResponse, None]:
        response = await self.text_chat(**kwargs)
        yield response

    async def _close_pool_clients(self) -> None:
        for upstream in getattr(self, "_all_upstreams", []):
            try:
                await upstream.client.client.close()
            except Exception:
                pass

    def status_lines(self) -> list[str]:
        if self.router_mode == ROUTER_MODE_STANDALONE:
            mode = "散节点（调用方托管超时/重试，不降级）"
        elif self.router_mode == ROUTER_MODE_GROUP:
            mode = (
                f"路由组 {self.group.get('id')}（{self.group.get('name')}，"
                f"{'时段组' if self.group_type == router_pool.GROUP_TIME_SLOT else '组内顺序路由'}）"
            )
        else:
            mode = (
                f"指定上游 #{self.pinned_slot}（不自动分配）"
                if self.pinned_slot
                else "整体自动分配（按优先级，失败切换）"
            )
        lines = [
            f"Provider: {self.meta().id}",
            f"模式: {mode}",
            (
                f"上游: {len(self.upstreams)}，每次最多尝试 {self.max_attempts} 个，"
                f"临时异常最多重试 {self.upstream_retry_count} 次，"
                f"重试间隔 {self.retry_interval_seconds:g}s，不冻结接口，"
                f"单次接口超时 {self.request_timeout_seconds}s，"
                f"总路由超时 {self.route_timeout_seconds}s，"
                + (
                    "输入与输出 token 不限，由调用方约束"
                    if self.router_mode == ROUTER_MODE_STANDALONE
                    else f"输出上限 {self.max_output_tokens} tokens"
                )
            ),
        ]
        if not self.upstreams:
            lines.append("尚未配置可用上游。")
            return lines
        for upstream in self.upstreams:
            state = "可用"
            skip_reason = self._health_skip_reason(upstream)
            if skip_reason:
                state = f"跳过（{skip_reason}）"
            lines.append(
                f"- {upstream.name}: {state}，成功/调用 "
                f"{upstream.successes}/{upstream.calls}，最近 {upstream.last_latency_ms}ms"
            )
        return lines


@register(
    PLUGIN_NAME,
    "AKIhunter",
    "集中管理 OpenAI 兼容 API，按优先级或时段为 AstrBot 分配模型",
    "2.1.0",
)
class MultiApiRouterPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self.router: MultiApiRouterProvider | None = None
        self.router_model: dict = router_pool.empty_model()
        self._migration_report: dict = {}
        self._model_persist_enabled = True
        # 同时跟踪公开 Provider 和只供旧绑定查找的兼容实例。
        self._router_instances: list[MultiApiRouterProvider] = []
        self._public_provider_configs: list[dict] = []
        self._binding_lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()
        self._binding_state: dict = {"version": 1, "bindings": {}}
        self._binding_messages: list[str] = []
        self._health_results: dict[int, dict] = {}
        self._health_inflight: set[int] = set()
        self._health_semaphore = asyncio.Semaphore(2)
        self._model_list_semaphore = asyncio.Semaphore(2)
        self._auto_check_task: asyncio.Task | None = None
        self._auto_check_stop: asyncio.Event | None = None
        self._state_path = Path(
            StarTools.get_data_dir(PLUGIN_NAME)
        ) / "auto_bindings.json"
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._load_binding_state()
        self._register_web_apis()

    async def initialize(self):
        self._prepare_router_model()
        # 总开关只控制整体自动路由父节点；子 Provider 始终注册，
        # 保证关闭后仍可被其他插件按 multi_api_router:upstream_N 直接点名。
        provider_id = await self._install_router_providers()
        await self._reconcile_auto_bindings()
        logger.info(
            "[MultiApiRouter] 父 Provider %s %s；公共池 API %d 个，路由组 %d 个；"
            "指定上游 Provider %d 个。",
            provider_id,
            "已注册" if self.config.get("enabled", True) else "已关闭（仅保留分组与指定上游）",
            len(self.router_model.get("nodes") or []),
            len(self.router_model.get("groups") or []),
            sum(1 for item in self._router_instances if item.pinned_slot),
        )
        self._log_legacy_retired_slots()
        await self._verify_public_providers()
        self._start_auto_health_check()

    def _router_model_dir(self) -> Path:
        override = getattr(self, "_router_data_dir", None)
        if override:
            return Path(override)
        try:
            return Path(StarTools.get_data_dir(PLUGIN_NAME))
        except Exception:
            return Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME

    def _ui_preferences_path(self) -> Path:
        return self._router_model_dir() / "ui_preferences.json"

    def _ui_preferences(self) -> dict:
        """读取插件页面展示偏好；文件不存在或损坏时回到默认卡片视图。"""
        try:
            data = json.loads(self._ui_preferences_path().read_text(encoding="utf-8"))
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        public_view = str(data.get("public_view") or "").strip()
        return {"public_view": public_view if public_view in {"cards", "list"} else "cards"}

    def _save_ui_preferences(self, updates: Mapping) -> dict:
        preferences = self._ui_preferences()
        preferences.update(
            (str(key), value) for key, value in updates.items() if isinstance(key, str)
        )
        path = self._ui_preferences_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_suffix(".tmp")
        temp_path.write_text(
            json.dumps(preferences, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.chmod(temp_path, 0o600)
        temp_path.replace(path)
        return preferences

    def _prepare_router_model(self) -> None:
        """启动时自动迁移到独立 router_model.json，旧配置保持不变。"""
        try:
            self.router_model, self._migration_report = router_pool.load_or_migrate(
                self.config, self._router_model_dir(), persist=True
            )
        except Exception as exc:
            # 备份/落盘失败时退回内存迁移，保证路由入口仍可用；
            # 但不写模型文件，避免在未备份的情况下覆盖旧数据。
            logger.error(
                "[MultiApiRouter] 路由模型迁移或落盘失败，暂用内存模型：%s",
                type(exc).__name__,
            )
            self.router_model, self._migration_report = (
                router_pool.migrate_legacy_config(self.config)
            )
            self._migration_report["error"] = type(exc).__name__
        report = self._migration_report
        if report.get("created_nodes") or report.get("created_default_group"):
            logger.info(
                "[MultiApiRouter] 公共池迁移：新增节点 %d 个，默认组 %s，成员 %d 个。",
                len(report.get("created_nodes") or []),
                "已创建" if report.get("created_default_group") else "已存在",
                report.get("member_count", 0),
            )

    def _ensure_router_model(self) -> dict:
        if not isinstance(getattr(self, "router_model", None), dict) or not (
            self.router_model.get("nodes") or self.router_model.get("groups")
        ):
            self.router_model, self._migration_report = (
                router_pool.migrate_legacy_config(self.config)
            )
        return self.router_model

    def _key_resolver(self) -> router_pool.ApiKeyResolver:
        model = self._ensure_router_model()
        return router_pool.ApiKeyResolver(
            self.config,
            model.get("key_storage_version", router_pool.KEY_STORAGE_VERSION),
        )

    def _refresh_router_model(self, *, persist: bool = True) -> None:
        self.router_model, self._migration_report = router_pool.migrate_legacy_config(
            self.config, self._ensure_router_model()
        )
        if persist:
            router_pool.save_model(self.router_model, self._router_model_dir())

    def _log_legacy_retired_slots(self) -> None:
        """旧 retired_slots 只做迁移提示，不再阻止编号复用。

        删除即释放；是否可复用改由「该编号是否仍被外部引用」动态决定。
        """
        legacy = self._legacy_retired_slots()
        if not legacy:
            return
        references = self._scan_slot_references()
        if references is None:
            logger.warning(
                "[MultiApiRouter] 配置目录不可读，旧 retired_slots 的引用状态未知。"
            )
            return
        blocked = [slot for slot in legacy if references.get(slot)]
        recyclable = [
            slot for slot in legacy
            if not references.get(slot) and f"upstream_{slot}" not in self.config
        ]
        logger.info(
            "[MultiApiRouter] 旧 retired_slots 不再永久占用编号：可回收 %s；"
            "仍被外部引用、暂不复用 %s（保存一次上游配置后该字段会被移除）。",
            recyclable or "无",
            blocked or "无",
        )

    async def _verify_public_providers(self) -> None:
        """补齐框架初始化阶段遗漏的公开 Provider。"""
        try:
            manager = self.context.provider_manager
            entries = [
                item for item in manager.providers_config
                if isinstance(item, dict) and str(item.get("type")) == PROVIDER_TYPE
            ]
            missing = [
                item.get("id") for item in entries
                if item.get("id") and item.get("id") not in manager.inst_map
            ]
            logger.warning(
                "[MultiApiRouter] 公开 Provider 自检：配置 %d 个，已注册 %d 个，缺失 %s",
                len(entries), len(entries) - len(missing), missing or "无",
            )
            for provider_id in missing:
                entry = next((i for i in entries if i.get("id") == provider_id), None)
                if entry is None:
                    continue
                try:
                    await manager.load_provider(entry)
                    logger.warning("[MultiApiRouter] 已补齐缺失 Provider：%s", provider_id)
                except Exception as exc:
                    logger.warning("[MultiApiRouter] 补齐 %s 失败：%s", provider_id, exc)
        except Exception as exc:
            logger.warning("[MultiApiRouter] 自检异常：%s", exc)

    @staticmethod
    def _pinned_provider_id(slot: int) -> str:
        return f"{PINNED_PROVIDER_PREFIX}{slot}"

    @staticmethod
    def _upstream_provider_label(upstream: UpstreamState) -> str:
        name = str(upstream.name or "").strip()
        model = str(upstream.client.get_model() or "").strip()
        return name or model or f"上游 {upstream.slot}"

    @staticmethod
    def _provider_source_id(label: str, slot: int, used: set[str]) -> str:
        """保留线上 4.29 兼容逻辑：source 使用上游名称，重名按槽位区分。"""
        base = str(label or "").strip() or f"上游 {slot}"
        candidate = base
        if candidate in used:
            candidate = f"{base}（{slot}）"
        index = 2
        while candidate in used:
            candidate = f"{base}（{slot}-{index}）"
            index += 1
        used.add(candidate)
        return candidate

    def _provider_entry(
        self,
        provider_id: str,
        model: str,
        slot: int = 0,
        display_name: str = "",
        parent_provider_id: str = "",
        provider_source_id: str = "",
        capabilities: dict | None = None,
        router_mode: str = "",
        group_id: str = "",
        node_id: str = "",
    ) -> dict:
        entry = {
            "id": provider_id,
            "type": PROVIDER_TYPE,
            "provider_type": "chat_completion",
            "model": model,
            "enable": True,
            "display_name": display_name,
            "label": display_name,
            "name": display_name,
            # 核心按该字段决定是否把图片/音频塞进上下文：missing 或 null 会被
            # 判成「不支持」，图片会被替换成 [Image] 文本，所以必须显式写全。
            "modalities": _modalities_of(capabilities),
        }
        if provider_source_id:
            entry["provider_source_id"] = provider_source_id
        if router_mode:
            entry["router_mode"] = router_mode
        if group_id:
            entry["group_id"] = group_id
        if node_id:
            entry["node_id"] = node_id
        if slot:
            # AstrBot Provider 条目本身不认识这个字段，插件实例化时用它锁定上游。
            entry["upstream_slot"] = slot
            entry["parent_provider_id"] = parent_provider_id
        elif parent_provider_id:
            entry["parent_provider_id"] = parent_provider_id
        return entry

    async def _close_router_instance(self, inst: "MultiApiRouterProvider") -> None:
        for upstream in getattr(inst, "_all_upstreams", []):
            try:
                await upstream.client.client.close()
            except Exception:
                pass

    def _resolve_fallback_provider(self):
        """真实调用全部失败时使用的「主模型」。

        优先用配置里的 fallback_provider_id；未填写则用 AstrBot 默认主模型。
        返回 None 表示不回退，避免路由调用自己造成递归。
        """
        provider_manager = self.context.provider_manager
        fallback_id = str(self.config.get("fallback_provider_id") or "").strip()
        if not fallback_id:
            fallback_id = str(
                getattr(provider_manager, "default_chat_provider_id", "") or ""
            ).strip()
        if not fallback_id:
            current = getattr(provider_manager, "curr_provider_inst", None)
            fallback_id = str(getattr(current, "provider_config", {}).get("id", ""))
        if not fallback_id:
            return None
        if fallback_id in self._router_ids():
            return None
        candidate = provider_manager.inst_map.get(fallback_id)
        if candidate is None or not isinstance(candidate, Provider):
            return None
        if getattr(candidate, "provider_config", {}).get("type") == PROVIDER_TYPE:
            return None
        return candidate

    def _router_ids(self) -> set[str]:
        return {
            str(inst.meta().id)
            for inst in self._router_instances
        } | {PROVIDER_TYPE}

    @staticmethod
    def _is_router_instance(inst: object) -> bool:
        if isinstance(inst, MultiApiRouterProvider):
            return True
        # 宿主热重载会重新导入类，旧实例不能用 isinstance 识别。
        config = getattr(inst, "provider_config", None)
        if not isinstance(config, Mapping) or config.get("type") != PROVIDER_TYPE:
            return False
        provider_id = str(config.get("id") or "")
        return provider_id == PROVIDER_TYPE or provider_id.startswith(
            (PINNED_PROVIDER_PREFIX, GROUP_PROVIDER_PREFIX, API_PROVIDER_PREFIX)
        )

    async def _install_router_providers(self) -> str:
        manager = self.context.provider_manager
        snapshot = (
            dict(manager.inst_map), list(manager.provider_insts),
            deepcopy(manager.providers_config), deepcopy(manager.provider_sources_config),
            self.router, list(self._router_instances),
            list(self._public_provider_configs), getattr(manager, "curr_provider_inst", None),
        )
        self._pending_router_instances = []
        try:
            provider_id = await self._replace_router_providers()
        except (Exception, asyncio.CancelledError):
            # 新实例构造或注册失败时，旧实例尚未关闭，原注册表可直接恢复。
            manager.inst_map.clear()
            manager.inst_map.update(snapshot[0])
            manager.provider_insts[:] = snapshot[1]
            manager.providers_config[:] = snapshot[2]
            manager.provider_sources_config[:] = snapshot[3]
            self.router = snapshot[4]
            self._router_instances = snapshot[5]
            self._public_provider_configs = snapshot[6]
            if hasattr(manager, "curr_provider_inst"):
                manager.curr_provider_inst = snapshot[7]
            for inst in self._pending_router_instances:
                await self._close_router_instance(inst)
            raise
        finally:
            self._pending_router_instances = []
        stale = list(snapshot[5])
        for inst in (*snapshot[0].values(), *snapshot[1], snapshot[7]):
            if self._is_router_instance(inst) and inst not in stale:
                stale.append(inst)
        if snapshot[4] is not None and snapshot[4] not in stale:
            stale.append(snapshot[4])
        for inst in stale:
            await self._close_router_instance(inst)
        return provider_id

    @staticmethod
    def _node_capabilities(node: Mapping) -> dict:
        flags = set(node.get("capabilities") or [])
        return {key: key in flags for key in CAPABILITY_KEYS}

    @staticmethod
    def _group_capabilities(group: Mapping, model: Mapping) -> dict:
        flags = {key: False for key in CAPABILITY_KEYS}
        node_ids = {
            str(member.get("api_id"))
            for member in group.get("members") or []
            if isinstance(member, Mapping) and bool(member.get("enabled", True))
        }
        node_ids |= {
            str(item.get("api_id"))
            for item in group.get("schedule") or []
            if isinstance(item, Mapping) and bool(item.get("enabled", True))
        }
        default_api_id = str(group.get("default_api_id") or "")
        if default_api_id:
            node_ids.add(default_api_id)
        for node in model.get("nodes") or []:
            if (
                not isinstance(node, Mapping)
                or str(node.get("id")) not in node_ids
                or not bool(node.get("enabled", False))
            ):
                continue
            for key in node.get("capabilities") or []:
                if key in flags:
                    flags[key] = True
        if not any(flags.values()):
            flags["text"] = True
        return flags

    async def _replace_router_providers(self) -> str:
        """公开新版组与散节点，单独保留旧 ID 的运行时查找。"""
        provider_manager = self.context.provider_manager
        # 先清理上一轮（热重载/插件重载）遗留的本插件实例。
        stale_instances = list(self._router_instances)
        current = getattr(provider_manager, "curr_provider_inst", None)
        for inst in (*provider_manager.inst_map.values(), *provider_manager.provider_insts, current):
            if self._is_router_instance(inst) and inst not in stale_instances:
                stale_instances.append(inst)
        self._ensure_router_model()
        model = self.router_model
        key_resolver = self._key_resolver()
        default = router_pool.default_group(model)
        if default is None:
            default = {
                "id": "", "number": 0, "name": router_pool.DEFAULT_GROUP_NAME,
                "members": [], "policy": {},
            }
        overall_config = dict(self.config)
        overall_config.update({
            "id": PROVIDER_TYPE,
            "router_mode": ROUTER_MODE_GROUP,
            "group_id": str(default.get("id") or ""),
            "router_model": deepcopy(model),
            "display_name": f"{default.get('name') or router_pool.DEFAULT_GROUP_NAME}（旧入口）",
            "parent_provider_id": "",
        })
        router = MultiApiRouterProvider(overall_config)
        self._pending_router_instances.append(router)
        provider_id = router.meta().id
        existing = provider_manager.inst_map.get(provider_id)
        if existing is not None:
            existing_meta = existing.meta()
            if existing_meta.type != PROVIDER_TYPE:
                raise RuntimeError(
                    f"Provider ID {provider_id} 已被其他类型占用，"
                    "请修改多 API 路由插件的 provider_id。"
                )
            if existing not in stale_instances:
                stale_instances.append(existing)

        router.health_lookup = self._health_results.get
        router.health_recorder = self._record_health_success
        # 组内降级不跨组、不回退宿主；默认组沿用旧行为但不注入主模型回退。
        router.fallback_resolver = None
        router.fallback_to_main = False
        router_enabled = bool(self.config.get("enabled", True))
        router.provider_config["modalities"] = _modalities_of(self._group_capabilities(default, model))
        compatibility = [router] if router_enabled else []
        instances = []
        # 保留线上 source 名称映射，重载时排除本插件旧 source，避免追加后缀。
        used_source_ids = {
            str(item.get("id") or "") for item in provider_manager.providers_config
            if isinstance(item, dict) and item.get("type") != PROVIDER_TYPE
        }
        used_source_ids |= {
            str(item.get("id") or "") for item in provider_manager.provider_sources_config
            if isinstance(item, dict) and item.get("type") != PROVIDER_TYPE
        }
        entries = []
        # 每个路由组只公开一个 Provider（包括默认组）。
        for group in model.get("groups") or []:
            if not isinstance(group, Mapping):
                continue
            group_id = str(group.get("id") or "")
            group_provider = router_pool.group_provider_id(group)
            group_config = dict(self.config)
            group_config.update({
                "router_mode": ROUTER_MODE_GROUP,
                "group_id": group_id,
                "router_model": deepcopy(model),
                "display_name": str(group.get("name") or group_id),
                "parent_provider_id": "",
            })
            group_config["id"] = group_provider
            group_instance = MultiApiRouterProvider(group_config)
            self._pending_router_instances.append(group_instance)
            group_instance.health_lookup = self._health_results.get
            group_instance.health_recorder = self._record_health_success
            group_instance.fallback_resolver = None
            group_instance.fallback_to_main = False
            instances.append(group_instance)
            label = str(group.get("name") or group_id)
            entries.append(
                self._provider_entry(
                    group_provider,
                    "automatic",
                    display_name=label,
                    provider_source_id=self._provider_source_id(
                        label, int(group.get("number") or 0), used_source_ids
                    ),
                    capabilities=self._group_capabilities(group, model),
                    router_mode=ROUTER_MODE_GROUP,
                    group_id=group_id,
                )
            )

        # 公共池散节点：每个启用且聊天兼容的节点注册 api_<节点 ID>。
        for node in model.get("nodes") or []:
            if not isinstance(node, Mapping) or not bool(node.get("enabled", False)):
                continue
            if str(node.get("api_type") or "chat") not in CHAT_COMPATIBLE_API_TYPES:
                continue
            if not (
                str(node.get("base_url") or "").strip()
                and str(node.get("model") or "").strip()
                and key_resolver.resolve(node)
            ):
                continue
            node_id = str(node.get("id") or "")
            node_provider = router_pool.node_provider_id(node)
            slot = int(node.get("legacy_slot") or 0)
            node_config = dict(self.config)
            node_config.update({
                "router_mode": ROUTER_MODE_STANDALONE,
                "node_id": node_id,
                "router_model": deepcopy(model),
                "display_name": str(node.get("name") or node_id),
                "parent_provider_id": "",
            })
            node_config["id"] = node_provider
            node_instance = MultiApiRouterProvider(node_config)
            self._pending_router_instances.append(node_instance)
            node_instance.fallback_resolver = None
            node_instance.fallback_to_main = False
            if slot:
                # 宿主插件据此把该条目识别为锁定单 API；模式仍是新版 standalone。
                node_instance.provider_config["upstream_slot"] = slot
            instances.append(node_instance)
            label = str(node.get("name") or node_id)
            entries.append(
                self._provider_entry(
                    node_provider,
                    str(node.get("model") or "automatic"),
                    slot=slot,
                    display_name=label,
                    provider_source_id=self._provider_source_id(
                        label, slot, used_source_ids
                    ),
                    capabilities=self._node_capabilities(node),
                    router_mode=ROUTER_MODE_STANDALONE,
                    node_id=node_id,
                )
            )

        # 旧 multi_api_router:upstream_N 继续保留旧 Router 托管行为，
        # 只做兼容别名，不静默切到散节点语义。
        for slot in range(1, MAX_UPSTREAMS + 1):
            raw = self.config.get(f"upstream_{slot}")
            if not isinstance(raw, Mapping):
                continue
            if MultiApiRouterProvider._api_type(dict(raw)) not in CHAT_COMPATIBLE_API_TYPES:
                continue
            if not all(
                str(raw.get(key) or "").strip()
                for key in ("api_base", "api_key", "model")
            ):
                continue
            pinned_id = self._pinned_provider_id(slot)
            pinned_config = dict(self.config)
            pinned_config["provider_id"] = pinned_id
            pinned_config["upstream_slot"] = slot
            pinned_config["display_name"] = (
                str(raw.get("name") or "").strip()
                or str(raw.get("model") or "").strip()
                or f"API {slot}"
            )
            pinned_config["parent_provider_id"] = provider_id
            pinned = MultiApiRouterProvider(pinned_config)
            self._pending_router_instances.append(pinned)
            pinned.health_lookup = self._health_results.get
            pinned.health_recorder = self._record_health_success
            # 指定上游模式不自动降级，也不回退主模型。
            pinned.fallback_resolver = None
            pinned.provider_config["modalities"] = _modalities_of(
                MultiApiRouterProvider._capability_flags(dict(raw))
            )
            compatibility.append(pinned)

        # 启动自检：宿主只落 WARNING 级日志，这里把实际写入的 modalities 打出来，
        # 便于排查「图片为什么没发到上游」这类问题。
        logger.warning(
            "[MultiApiRouter] provider.modalities 同步 %d 条：%s",
            len(entries),
            "、".join(
                f"{str(entry.get('id') or '').split(':')[-1]}="
                f"{'/'.join(entry.get('modalities') or [])}"
                for entry in entries
            ),
        )

        # 不覆盖恰好与新版 ID 同名的其他 Provider。
        for inst in (*instances, *compatibility):
            instance_id = inst.meta().id
            active = provider_manager.inst_map.get(instance_id)
            if active is not None and active not in stale_instances:
                raise RuntimeError(f"Provider ID {instance_id} 已被其他类型占用。")

        # 所有实例准备完成后再替换；这段不 await，避免暴露半个注册表。
        for existing in stale_instances:
            while existing in provider_manager.provider_insts:
                provider_manager.provider_insts.remove(existing)
            existing_id = existing.meta().id
            if provider_manager.inst_map.get(existing_id) is existing:
                del provider_manager.inst_map[existing_id]
        for inst, entry in zip(instances, entries, strict=True):
            inst.provider_config["modalities"] = entry["modalities"]
            self.context.register_provider(inst)
            provider_manager.inst_map[inst.meta().id] = inst
        for inst in compatibility:
            provider_manager.inst_map[inst.meta().id] = inst
        if hasattr(provider_manager, "curr_provider_inst") and current in stale_instances:
            provider_manager.curr_provider_inst = provider_manager.inst_map.get(current.meta().id)
        self._router_instances = instances + compatibility
        self.router = router

        # 把条目注入 AstrBot 的 provider 列表，控制台与模型选择器立刻可见。
        # 只改内存列表，不写 cmd_config.json，避免核心启动顺序造成的重复加载。
        desired_ids = {item["id"] for item in entries}
        # 清理已停用上游遗留的条目（仅限本插件类型的条目）。
        seen_ids: set[str] = set()
        for item in list(provider_manager.providers_config):
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "")
            if item.get("type") == PROVIDER_TYPE:
                if item_id not in desired_ids or item_id in seen_ids:
                    provider_manager.providers_config.remove(item)
                seen_ids.add(item_id)
        # 已存在的条目就地更新，保证停用/改名/换模型后控制台显示同步。
        existing_items = {
            str(item.get("id")): item
            for item in provider_manager.providers_config
            if isinstance(item, dict)
        }
        for entry in entries:
            current = existing_items.get(entry["id"])
            if current is None:
                provider_manager.providers_config.append(entry)
            else:
                if current.get("type") != PROVIDER_TYPE:
                    raise RuntimeError(f"Provider ID {entry['id']} 已被其他类型占用。")
                current.clear()
                current.update(entry)
        # AstrBot 4.29 的 Provider/source 双层引用只在内存中同步。
        desired_source_ids = {
            str(entry.get("provider_source_id") or "") for entry in entries
            if entry.get("provider_source_id")
        }
        source_items = provider_manager.provider_sources_config
        previous_source_ids = {
            str(item.get("id") or "") for item in source_items
            if isinstance(item, dict) and item.get("type") == PROVIDER_TYPE
        }
        seen_source_ids: set[str] = set()
        for item in list(source_items):
            if isinstance(item, dict) and item.get("type") == PROVIDER_TYPE:
                source_id = str(item.get("id") or "")
                if source_id not in desired_source_ids or source_id in seen_source_ids:
                    source_items.remove(item)
                seen_source_ids.add(source_id)
        existing_sources = {
            str(item.get("id") or ""): item for item in source_items if isinstance(item, dict)
        }
        for entry in entries:
            source_id = str(entry.get("provider_source_id") or "")
            if not source_id:
                continue
            payload = {
                "id": source_id, "type": PROVIDER_TYPE, "provider_type": "chat_completion",
                "display_name": entry.get("display_name", ""),
                "label": entry.get("label", ""), "name": entry.get("name", ""),
            }
            if entry.get("upstream_slot"):
                payload["upstream_slot"] = entry["upstream_slot"]
                payload["parent_provider_id"] = entry.get("parent_provider_id", "")
            if entry.get("router_mode"):
                payload["router_mode"] = entry["router_mode"]
            if entry.get("group_id"):
                payload["group_id"] = entry["group_id"]
            if entry.get("node_id"):
                payload["node_id"] = entry["node_id"]
            current_source = existing_sources.get(source_id)
            if current_source is None:
                source_items.append(payload)
            else:
                current_source.clear()
                current_source.update(payload)
        default_config = getattr(
            getattr(provider_manager, "acm", None), "confs", {}
        ).get("default")
        if default_config is not None and "provider_sources" not in default_config:
            default_config["provider_sources"] = source_items
        if previous_source_ids != desired_source_ids:
            logger.info(
                "[MultiApiRouter] provider_source ID 已改为上游名称（%d 条）：%s",
                len(desired_source_ids), "、".join(sorted(desired_source_ids)) or "（无）",
            )
        else:
            logger.debug(
                "[MultiApiRouter] provider_source 未变化：%s",
                "、".join(sorted(desired_source_ids)),
            )
        self._public_provider_configs = [
            item
            for item in provider_manager.providers_config
            if isinstance(item, dict)
            and item.get("type") == PROVIDER_TYPE
            and str(item.get("id")) in desired_ids
        ]
        return provider_id

    def _start_auto_health_check(self) -> None:
        """启动每小时一次的自动上游健康检测，异常写 warning 日志。

        启动后会先做一轮初检（短暂延迟，等 router 就绪），之后每 1 小时
        复检一次；两次检查之间健康状态保持在 _health_results 中持续展示。
        """
        if self._auto_check_task is not None and not self._auto_check_task.done():
            return
        self._auto_check_stop = asyncio.Event()
        self._auto_check_task = asyncio.create_task(self._auto_check_all())
        logger.info("[MultiApiRouter] 已启动自动上游健康检测（每 1 小时一次）。")

    async def _auto_check_all(self) -> None:
        assert self._auto_check_stop is not None
        # 初检延迟：给 router 初始化留一点缓冲，避免启动即并发打上游。
        initial_delay = 10
        try:
            await asyncio.wait_for(self._auto_check_stop.wait(), timeout=initial_delay)
            return
        except asyncio.TimeoutError:
            pass
        while not self._auto_check_stop.is_set():
            await self._run_auto_check_once()
            # 每小时复检一次；期间状态持续显示，直到下一次检查更新。
            try:
                await asyncio.wait_for(self._auto_check_stop.wait(), timeout=3600)
                break
            except asyncio.TimeoutError:
                pass

    async def _run_auto_check_once(self) -> None:
        """对已启用且配置完整的槽位做一次零成本探活并更新状态。

        只探活不看模型回答：定时巡检的职责是"接口是否正常"，不产生任何计费。
        未启用路由的槽位不参与巡检，避免为不参与自动分配的槽位白白打请求。
        """
        checked = 0
        for slot in self._render_slots():
            raw = self.config.get(f"upstream_{slot}") or {}
            if not isinstance(raw, dict):
                continue
            if MultiApiRouterProvider._api_type(raw) not in AUTO_HEALTH_CHECK_API_TYPES:
                continue
            if not MultiApiRouterProvider._route_enabled(raw):
                continue
            if not (
                str(raw.get("api_base") or "").strip()
                and str(raw.get("api_key") or "").strip()
                and str(raw.get("model") or "").strip()
            ):
                continue
            if slot in self._health_inflight:
                continue
            try:
                result = await self._check_upstream_slot(slot, liveness=True)
            except Exception:
                continue
            checked += 1
            if not result.get("ok"):
                logger.warning(
                    "[MultiApiRouter] 自动检测异常：上游 #%d（%s）状态「%s」。",
                    slot,
                    str(raw.get("name") or f"Upstream {slot}"),
                    result.get("status"),
                )
        logger.warning(
            "[MultiApiRouter] 免费巡检完成：%d 个已启用槽位（GET /models，零计费）。",
            checked,
        )

    @staticmethod
    def _get_path(config: dict, path: tuple[str, ...]) -> Any:
        value: Any = config
        for key in path:
            if not isinstance(value, dict) or key not in value:
                return None
            value = value[key]
        return value

    @staticmethod
    def _set_path(config: dict, path: tuple[str, ...], value: Any) -> bool:
        target: Any = config
        for key in path[:-1]:
            if not isinstance(target, dict) or key not in target:
                return False
            target = target[key]
        if not isinstance(target, dict):
            return False
        target[path[-1]] = value
        return True

    @staticmethod
    def _is_unset_provider(value: Any) -> bool:
        return value is None or (
            isinstance(value, str)
            and value.strip().lower() in {"", "default"}
        )

    @staticmethod
    def _binding_key(plugin_name: str, path: tuple[str, ...]) -> str:
        return f"{plugin_name}:{'.'.join(path)}"

    def _load_binding_state(self) -> None:
        if not self._state_path.exists():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("bindings"), dict):
                self._binding_state = data
        except Exception as exc:
            logger.warning(
                "[MultiApiRouter] 自动绑定状态文件无效，已忽略：%s",
                type(exc).__name__,
            )

    def _save_binding_state(self) -> None:
        temp_path = self._state_path.with_suffix(".tmp")
        payload = json.dumps(
            self._binding_state,
            ensure_ascii=False,
            indent=2,
        )
        temp_path.write_text(payload, encoding="utf-8")
        os.chmod(temp_path, 0o600)
        temp_path.replace(self._state_path)

    @staticmethod
    async def _persist_plugin_config(config) -> None:
        save_async = getattr(config, "save_config_async", None)
        if callable(save_async):
            if await save_async() is False:
                raise RuntimeError("配置快照未提交")
        else:
            config.save_config()

    def _binding_checkpoint(self):
        if not hasattr(self, "_binding_state"):
            return None
        configs = {}
        for name in AUTO_BIND_TARGETS:
            metadata = self._find_plugin_metadata(name)
            if metadata is not None and metadata.config is not None:
                config = metadata.config
                configs[id(config)] = (config, deepcopy(dict(config)))
        return (
            deepcopy(self._binding_state),
            list(getattr(self, "_binding_messages", [])),
            list(configs.values()),
        )

    async def _rollback_bindings(self, checkpoint) -> None:
        if checkpoint is None:
            return
        state, messages, configs = checkpoint
        failures = []
        for config, original in configs:
            if dict(config) == original:
                continue
            config.clear()
            config.update(original)
            try:
                await self._persist_plugin_config(config)
            except Exception:
                failures.append("下游配置")
        changed = self._binding_state != state
        self._binding_state.clear()
        self._binding_state.update(state)
        self._binding_messages = messages
        if changed:
            try:
                self._save_binding_state()
            except Exception:
                failures.append("绑定记录")
        if failures:
            raise RuntimeError("绑定回滚未完成")

    def _auto_bind_ready(self) -> bool:
        if not self.config.get("enabled", True):
            # 父 Provider 被撤销时不能把下游任务指向不存在的 multi_api_router。
            return False
        if not self.config.get("auto_bind_enabled", True):
            return False
        require_ready = self.config.get("auto_bind_require_ready_upstream", True)
        return not require_ready or bool(self.router and self.router.upstreams)

    def _auto_bind_provider_id(self) -> str:
        group = router_pool.default_group(self._ensure_router_model())
        return router_pool.group_provider_id(group) if group else ""

    @staticmethod
    def _find_plugin_metadata(plugin_name: str) -> StarMetadata | None:
        for metadata in star_map.values():
            if metadata.name == plugin_name and metadata.activated:
                return metadata
        return None

    def _target_enabled(self, plugin_name: str) -> bool:
        target = AUTO_BIND_TARGETS.get(plugin_name)
        return bool(
            target
            and self.config.get(str(target["config_flag"]), True)
        )

    def _preview_metadata(
        self,
        metadata: StarMetadata,
        provider_id: str,
    ) -> list[str]:
        plugin_name = str(metadata.name or "")
        target = AUTO_BIND_TARGETS.get(plugin_name)
        config = metadata.config
        if not target or config is None or not self._target_enabled(plugin_name):
            return []
        only_empty = self.config.get("auto_bind_only_empty", True)
        preview: list[str] = []
        bindings = self._binding_state["bindings"]
        for path in target["paths"]:
            current = self._get_path(config, path)
            key = self._binding_key(plugin_name, path)
            record = bindings.get(key)
            previously_applied = record.get("applied") if isinstance(record, dict) else None
            if current == provider_id:
                preview.append(f"{plugin_name}.{'.'.join(path)}：已绑定")
            elif record and current == previously_applied:
                preview.append(
                    f"{plugin_name}.{'.'.join(path)}：更新绑定 -> {provider_id}"
                )
            elif only_empty and not self._is_unset_provider(current):
                preview.append(
                    f"{plugin_name}.{'.'.join(path)}：保留手动值 {current}"
                )
            else:
                preview.append(
                    f"{plugin_name}.{'.'.join(path)}：{current or '<空>'} -> {provider_id}"
                )
        return preview

    async def _apply_metadata_bindings(
        self,
        metadata: StarMetadata,
        provider_id: str,
    ) -> list[str]:
        plugin_name = str(metadata.name or "")
        target = AUTO_BIND_TARGETS.get(plugin_name)
        config = metadata.config
        if not target or config is None or not self._target_enabled(plugin_name):
            return []
        only_empty = self.config.get("auto_bind_only_empty", True)
        bindings = self._binding_state["bindings"]
        original_config = deepcopy(dict(config))
        original_bindings = deepcopy(bindings)
        changed = False
        messages: list[str] = []
        for path in target["paths"]:
            current = self._get_path(config, path)
            key = self._binding_key(plugin_name, path)
            record = bindings.get(key)
            previously_applied = record.get("applied") if isinstance(record, dict) else None

            if current == provider_id:
                messages.append(
                    f"{plugin_name}.{'.'.join(path)}："
                    + ("已自动绑定" if record else "已手动绑定")
                )
                continue

            if record and current not in {previously_applied, provider_id}:
                del bindings[key]
                changed = True
                messages.append(
                    f"{plugin_name}.{'.'.join(path)}：检测到手动修改，停止管理"
                )
                continue

            if only_empty and not record and not self._is_unset_provider(current):
                messages.append(
                    f"{plugin_name}.{'.'.join(path)}：保留手动值"
                )
                continue

            original = record.get("original") if isinstance(record, dict) else current
            if not self._set_path(config, path, provider_id):
                messages.append(f"{plugin_name}.{'.'.join(path)}：字段不存在")
                continue
            bindings[key] = {
                "plugin": plugin_name,
                "path": list(path),
                "original": original,
                "applied": provider_id,
            }
            changed = True
            messages.append(f"{plugin_name}.{'.'.join(path)}：已自动绑定")

        if changed:
            persisted = False
            try:
                await self._persist_plugin_config(config)
                persisted = True
                self._save_binding_state()
            except (Exception, asyncio.CancelledError):
                config.clear()
                config.update(original_config)
                bindings.clear()
                bindings.update(original_bindings)
                if persisted:
                    try:
                        await self._persist_plugin_config(config)
                    except Exception as rollback_error:
                        raise BindingRollbackError("下游绑定回滚未完成") from rollback_error
                raise
        return messages

    async def _restore_auto_bindings(self) -> list[str]:
        bindings = self._binding_state.get("bindings", {})
        if not bindings:
            return []
        messages: list[str] = []
        changed_configs: dict[int, Any] = {}
        originals = {}
        removed = []
        for key, record in list(bindings.items()):
            if not isinstance(record, dict):
                removed.append(key)
                continue
            plugin_name = str(record.get("plugin") or "")
            metadata = self._find_plugin_metadata(plugin_name)
            if metadata is None or metadata.config is None:
                continue
            path = tuple(str(item) for item in record.get("path", []))
            if not path:
                removed.append(key)
                continue
            current = self._get_path(metadata.config, path)
            if current == record.get("applied"):
                originals.setdefault(
                    id(metadata.config), deepcopy(dict(metadata.config))
                )
                self._set_path(metadata.config, path, record.get("original", ""))
                changed_configs[id(metadata.config)] = metadata.config
                messages.append(f"{plugin_name}.{'.'.join(path)}：已恢复")
            else:
                messages.append(
                    f"{plugin_name}.{'.'.join(path)}：已有手动修改，未覆盖"
                )
            removed.append(key)
        original_bindings = deepcopy(bindings)
        persisted = []
        try:
            for config in changed_configs.values():
                await self._persist_plugin_config(config)
                persisted.append(config)
            # 下游都成功落盘后才移除记录；失败必须仍能再次恢复。
            for key in removed:
                bindings.pop(key, None)
            self._save_binding_state()
        except (Exception, asyncio.CancelledError):
            bindings.clear()
            bindings.update(original_bindings)
            for identity, config in changed_configs.items():
                config.clear()
                config.update(originals[identity])
            failures = []
            for config in persisted:
                try:
                    await self._persist_plugin_config(config)
                except Exception as rollback_error:
                    # 一个目标回滚失败也要继续恢复其余目标，并把失败传给保存事务。
                    failures.append(rollback_error)
            if failures:
                raise BindingRollbackError("下游绑定回滚未完成") from failures[0]
            raise
        return messages

    async def _reconcile_auto_bindings(self) -> None:
        async with self._binding_lock:
            if not self.config.get("enabled", True):
                # 停用 Router 管理的自动绑定时恢复原选择。
                self._binding_messages = await self._restore_auto_bindings()
                return
            if not self.config.get("auto_bind_enabled", True):
                if self.config.get("auto_bind_restore_on_disable", True):
                    self._binding_messages = await self._restore_auto_bindings()
                return
            if not self._auto_bind_ready():
                self._binding_messages = [
                    "自动绑定等待中：至少配置并启用一个完整上游后才会应用。"
                ]
                return
            provider_id = self._auto_bind_provider_id()
            messages: list[str] = []
            for plugin_name in AUTO_BIND_TARGETS:
                metadata = self._find_plugin_metadata(plugin_name)
                if metadata is not None:
                    messages.extend(
                        await self._apply_metadata_bindings(metadata, provider_id)
                    )
            self._binding_messages = messages

    @filter.on_plugin_loaded()
    async def auto_bind_loaded_plugin(self, metadata: StarMetadata):
        if not metadata.name:
            return
        if not self.config.get("enabled", True):
            async with self._binding_lock:
                self._binding_messages = await self._restore_auto_bindings()
            return
        if not self.config.get("auto_bind_enabled", True):
            if self.config.get("auto_bind_restore_on_disable", True):
                async with self._binding_lock:
                    self._binding_messages = await self._restore_auto_bindings()
            return
        if not self._auto_bind_ready():
            return
        if metadata.name not in AUTO_BIND_TARGETS:
            return
        async with self._binding_lock:
            provider_id = self._auto_bind_provider_id()
            self._binding_messages.extend(
                await self._apply_metadata_bindings(metadata, provider_id)
            )

    def _register_web_apis(self) -> None:
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/upstreams",
            self.api_upstreams,
            ["GET"],
            "多 API 路由上游列表",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/upstreams/check",
            self.api_check_upstream,
            ["POST"],
            "检测单个模型 API 上游",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/upstreams/models",
            self.api_list_models,
            ["POST"],
            "使用当前 API Base 和 Key 获取可见模型列表",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/upstreams/config",
            self.api_upstreams_config,
            ["GET"],
            "读取模型 API 上游配置（API Key 默认掩码，仅控制台调用）",
        )
        # 明文 Key 只在用户点击「显示」时按需返回，独立路径便于鉴权与审计。
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/upstreams/config/reveal",
            self.api_reveal_upstream_key,
            ["POST"],
            "按需揭示单个上游的明文 API Key（需登录，写审计日志）",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/upstreams/save",
            self.api_save_upstreams,
            ["POST"],
            "保存模型 API 上游配置",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/pool",
            self.api_pool,
            ["GET"],
            "公共池 API 与路由组模型",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/pool/node/save",
            self.api_pool_node_save,
            ["POST"],
            "保存公共池 API 连接信息",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/pool/node/prompt",
            self.api_pool_node_prompt,
            ["GET"],
            "读取单个公共池 API 的节点提示词（仅控制台调用）",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/pool/node/delete",
            self.api_pool_node_delete,
            ["POST"],
            "删除没有外部引用的公共池 API",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/pool/node/reveal",
            self.api_reveal_upstream_key,
            ["POST"],
            "按需揭示单个公共池 API 的 Key（需登录，写审计日志）",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/pool/health",
            self.api_pool_health,
            ["GET"],
            "查看公共池健康状态，不发起检测",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/pool/node/test",
            self.api_pool_node_test,
            ["POST"],
            "测试单个公共池 API",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/pool/preference",
            self.api_pool_preference,
            ["POST"],
            "保存公共池展示偏好",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/pool/group/save",
            self.api_pool_group_save,
            ["POST"],
            "新建或保存路由组与时段组",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/pool/group/delete",
            self.api_pool_group_delete,
            ["POST"],
            "删除非默认路由组",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/pool/global/save",
            self.api_pool_global_save,
            ["POST"],
            "保存公共池全局开关（散节点硬上限）",
        )

    def _legacy_retired_slots(self) -> list[int]:
        """旧版本的 retired_slots：只用于迁移提示，不再阻止编号复用。

        旧配置没有该字段时视为空列表；非法值直接忽略。
        """
        raw = self.config.get("retired_slots")
        if not isinstance(raw, list):
            return []
        slots: set[int] = set()
        for item in raw:
            try:
                slot = int(item)
            except (TypeError, ValueError):
                continue
            if 1 <= slot <= MAX_UPSTREAMS:
                slots.add(slot)
        return sorted(slots)

    @staticmethod
    def _iter_json_strings(value: Any, path: str = "$"):
        """递归遍历 JSON，产出 ``(路径, 字符串值)``，用于定位外部引用。"""
        if isinstance(value, str):
            yield path, value
        elif isinstance(value, Mapping):
            for key, item in value.items():
                yield from MultiApiRouterPlugin._iter_json_strings(
                    item, f"{path}.{key}"
                )
        elif isinstance(value, list):
            for index, item in enumerate(value):
                yield from MultiApiRouterPlugin._iter_json_strings(
                    item, f"{path}[{index}]"
                )

    def _external_config_dir(self) -> Path:
        """外部引用的扫描目录；测试可注入 ``_config_dir`` 覆盖。"""
        override = getattr(self, "_config_dir", None)
        if override:
            return Path(override)
        return Path(get_astrbot_data_path()) / "config"

    @staticmethod
    def _slot_configured(raw: Any) -> bool:
        # 关闭自动路由的完整 pinned 槽位仍在使用，不能当成空槽。
        return isinstance(raw, Mapping) and all(
            str(raw.get(key) or "").strip()
            for key in ("api_base", "api_key", "model")
        )

    def _scan_slot_references(self) -> dict[int, list[str]] | None:
        """扫描其他插件配置中的旧指定上游与新散 API Provider 引用。

        槽位删除后即释放，但 ``:upstream_N`` 可能被 LivingHello、LivingEmotion、
        AB 档案、BiliBot 等以 pinned ID 保存。复用该编号会让旧引用静默指向新
        模型，因此只把「没有任何外部引用」的编号视为可安全复用。
        返回 ``{槽位号: ["文件名$.字段路径", ...]}``；本插件自身配置不参与扫描。
        核对不完整时返回 None；普通编辑仍可保存，但不得复用编号。
        """
        references: dict[int, list[str]] = {}
        try:
            directory = self._external_config_dir()
            # iterdir 会实际读取目录；glob 对缺失目录返回空列表，不能用来验可读性。
            paths = sorted(
                path for path in directory.iterdir() if path.suffix == ".json"
            )
            main_config = Path(getattr(
                self, "_main_config_path",
                Path(get_astrbot_data_path()) / "cmd_config.json",
            ))
            paths.append(main_config)
        except Exception:
            return None
        for path in paths:
            # 跳过本插件配置及其备份副本，避免自身配置造成误报。
            if path.name.startswith(PLUGIN_NAME):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(data, Mapping):
                    return None
            except Exception:
                # 无法确认该文件是否保存旧引用，禁止把未知状态当成“没有引用”。
                return None
            if path == main_config:
                # Provider 定义本身不是消费者选择，不能把注册 ID 当作外部引用。
                data = {
                    key: value for key, value in data.items()
                    if key not in {"provider", "provider_sources"}
                }
            for location, text in self._iter_json_strings(data):
                for match in SLOT_PROVIDER_REFERENCE.finditer(text):
                    slot = int(match.group(1))
                    if 1 <= slot <= MAX_UPSTREAMS:
                        references.setdefault(slot, []).append(
                            f"{path.name}{location}"
                        )
        return references

    async def _collect_slot_references(self) -> dict[int, list[str]] | None:
        """合并配置与宿主持久化选择；只查询聊天 Provider 对应的键。"""
        references = self._scan_slot_references()
        if references is None:
            return None
        try:
            for scope, scope_id, key in (
                ("umo", None, "provider_perf_chat_completion"),
                ("global", "global", "curr_provider"),
            ):
                preferences = await sp.range_get_async(scope, scope_id, key)
                for preference in preferences:
                    value = preference.value["val"]
                    for _, text in self._iter_json_strings(value):
                        match = SLOT_PROVIDER_REFERENCE.fullmatch(text)
                        if match and 1 <= int(match.group(1)) <= MAX_UPSTREAMS:
                            # 定位到字段即可；不把会话标识或任何正文写到页面/日志。
                            references.setdefault(int(match.group(1)), []).append(
                                f"宿主偏好:{scope}.{key}"
                            )
        except Exception:
            return None
        return references

    async def _slot_reference_data(self) -> dict:
        references = await self._collect_slot_references()
        free_slots = {
            slot for slot in range(1, MAX_UPSTREAMS + 1)
            if not self._slot_configured(self.config.get(f"upstream_{slot}"))
        }
        blocked = sorted(
            free_slots if references is None else free_slots.intersection(references)
        )
        return {
            "reference_check_complete": references is not None,
            "blocked_slots": blocked,
            "blocked_slot_references": {
                str(slot): references[slot] for slot in blocked
            } if references is not None else {},
        }

    def _slot_references(self, slot: int) -> list[str]:
        return (self._scan_slot_references() or {}).get(int(slot), [])

    def _render_slots(self) -> list[int]:
        """要展示给控制台的槽位号：至少 MIN_UPSTREAMS 个基础槽位，
        并纳入配置里已存在的高编号槽位（支持「新增 API」扩展到 MAX_UPSTREAMS）。"""
        existing = {
            slot
            for slot in range(1, MAX_UPSTREAMS + 1)
            if f"upstream_{slot}" in self.config
        }
        highest = max(existing) if existing else 0
        count = max(MIN_UPSTREAMS, highest)
        return list(range(1, count + 1))

    def _upstream_public_data(self, slot: int) -> dict:
        raw = self.config.get(f"upstream_{slot}") or {}
        if not isinstance(raw, dict):
            raw = {}
        api_base = str(raw.get("api_base") or "").strip()
        try:
            host = urlsplit(api_base).netloc
        except ValueError:
            host = ""
        configured = bool(
            api_base
            and str(raw.get("api_key") or "").strip()
            and str(raw.get("model") or "").strip()
        )
        capabilities = MultiApiRouterProvider._capability_flags(raw)
        return {
            "slot": slot,
            "route_enabled": MultiApiRouterProvider._chat_route_enabled(raw),
            # 兼容旧页面/API 客户端，enabled 与 route_enabled 保持同值。
            "enabled": MultiApiRouterProvider._chat_route_enabled(raw),
            "configured": configured,
            "name": str(raw.get("name") or f"Upstream {slot}"),
            "api_base": api_base,
            "host": host,
            "model": str(raw.get("model") or ""),
            "api_type": MultiApiRouterProvider._api_type(raw),
            "api_type_label": API_TYPE_LABELS[
                MultiApiRouterProvider._api_type(raw)
            ],
            "chat_compatible": (
                MultiApiRouterProvider._api_type(raw)
                in CHAT_COMPATIBLE_API_TYPES
            ),
            "priority": self.router._bounded_int(
                raw.get("priority"), slot * 10, -10000, 10000
            ) if self.router else slot * 10,
            "supports_tools": bool(capabilities.get("tool_use")),
            "supports_text": bool(capabilities.get("text")),
            "supports_image": bool(capabilities.get("image")),
            "supports_audio": bool(capabilities.get("audio")),
            "capabilities": capabilities,
            "capability_label": _capability_text(capabilities),
            "modalities": _modalities_of(capabilities),
            "enable_thinking": MultiApiRouterProvider._enable_thinking_value(raw),
            "reasoning_effort": MultiApiRouterProvider._reasoning_effort_value(raw),
            "checking": slot in self._health_inflight,
            "provider_id": self._pinned_provider_id(slot),
            "provider_label": str(raw.get("name") or raw.get("model") or f"上游 {slot}"),
            "health": self._health_results.get(slot),
        }

    @staticmethod
    def _health_check_audio() -> bytes:
        """生成短静音 WAV，避免健康检查依赖外部样本文件。"""
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(16000)
            audio.writeframes(b"\x00\x00" * 1600)
        return buffer.getvalue()

    _HEALTH_IMAGE_URL: str | None = None

    @classmethod
    def _health_check_image_url(cls) -> str:
        """生成 512×512（左半红、右半蓝）的 PNG data URL，供读图检测使用。

        用足够尺寸的纯色块而不是 1×1 单像素：部分中转会把极小图判为无效图，
        测出来的是校验规则而不是模型能力。纯 Python 写 PNG 约 2KB，不引入 Pillow。
        """
        if cls._HEALTH_IMAGE_URL:
            return cls._HEALTH_IMAGE_URL

        width = height = 512
        left = bytes((211, 47, 47))
        right = bytes((25, 118, 210))
        row = b"".join(left if x < width // 2 else right for x in range(width))
        raw = (b"\x00" + row) * height

        def chunk(tag: bytes, data: bytes) -> bytes:
            crc = zlib.crc32(tag + data) & 0xFFFFFFFF
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

        png = (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b"")
        )
        cls._HEALTH_IMAGE_URL = (
            "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        )
        return cls._HEALTH_IMAGE_URL

    async def _execute_typed_probe(
        self,
        client: AsyncOpenAI,
        *,
        api_type: str,
        model: str,
        with_image: bool = False,
    ) -> tuple[bool, str]:
        """按 API 分类调用对应协议，防止把非聊天接口伪装成 Chat Completions。

        `with_image` 只对聊天兼容类型生效：勾了「图像」能力时额外发一张测试图，
        验证模型确实能读图；没勾就只测文字，省掉图像请求的耗时与费用。
        """
        if api_type in {"chat", "image_to_text", "multimodal"}:
            if with_image:
                protocol = f"Chat Completions（读图检测·{API_TYPE_LABELS[api_type]}）"
                response = await client.chat.completions.create(
                    model=model,
                    messages=[
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": IMAGE_PROBE_PROMPT},
                                {
                                    "type": "image_url",
                                    "image_url": {
                                        "url": self._health_check_image_url()
                                    },
                                },
                            ],
                        }
                    ],
                    max_tokens=256,
                    temperature=0,
                )
                text = ""
                if response.choices:
                    text = str(response.choices[0].message.content or "").strip()
                if not text:
                    return False, protocol
                lowered = text.lower()
                seen_red = "红" in text or "red" in lowered
                seen_blue = "蓝" in text or "blue" in lowered
                if not (seen_red and seen_blue):
                    raise HealthProbeMismatch(
                        f"读图检测未通过：模型未读出左红右蓝（回复「{text[:24]}」）"
                    )
                return True, protocol
            protocol = "Chat Completions"
            if api_type in {"image_to_text", "multimodal"}:
                protocol = f"Chat Completions（{API_TYPE_LABELS[api_type]}）"
            response = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "Reply with exactly OK."}],
                # 推理 token 也占输出预算；8 token 会让可用模型在正文前被截断。
                max_tokens=256,
                temperature=0,
            )
            text = ""
            if response.choices:
                text = str(response.choices[0].message.content or "").strip()
            return bool(text), protocol

        if api_type == "image_generation":
            response = await client.images.generate(
                model=model,
                prompt="A plain white square on a white background.",
                n=1,
                # GPT Image 使用兼容的方形尺寸，避免旧检测尺寸被上游拒绝。
                size="1024x1024" if model.lower().startswith("gpt-image") else "256x256",
            )
            return bool(response.data), "Images Generations（手动检测可能计费）"

        if api_type == "embedding":
            response = await client.embeddings.create(
                model=model,
                input="health check",
            )
            valid = bool(response.data and response.data[0].embedding)
            return valid, "Embeddings"

        if api_type == "rerank":
            response = await client.post(
                "/rerank",
                cast_to=dict,
                body={
                    "model": model,
                    "query": "health",
                    "documents": ["health", "other"],
                    "top_n": 1,
                },
            )
            return bool(response), "Rerank"

        if api_type in {"stt", "asr"}:
            await client.audio.transcriptions.create(
                model=model,
                file=("health.wav", self._health_check_audio(), "audio/wav"),
            )
            return True, "Audio Transcriptions"

        if api_type == "tts":
            response = await client.audio.speech.create(
                model=model,
                voice="alloy",
                input="OK",
            )
            return bool(response), "Audio Speech（手动检测可能计费）"

        raise ValueError(f"不支持的 API 类型: {api_type}")

    async def _probe_upstream(self, slot: int) -> dict:
        raw = self.config.get(f"upstream_{slot}") or {}
        if not isinstance(raw, dict):
            raw = {}
        name = str(raw.get("name") or f"Upstream {slot}")
        api_base = str(raw.get("api_base") or "").strip().rstrip("/")
        api_key = str(raw.get("api_key") or "").strip()
        model = str(raw.get("model") or "").strip()
        api_type = MultiApiRouterProvider._api_type(raw)
        if not api_base or not api_key or not model:
            return {
                "ok": False,
                "checked_at": int(time.time()),
                "latency_ms": 0,
                "status": "配置不完整",
                "http_status": None,
                "error_type": "ConfigurationError",
                "category": CATEGORY_CONFIG,
                "disposition": DISPOSITION_FAIL,
                "api_type": api_type,
                "protocol": "",
            }

        timeout = MultiApiRouterProvider._bounded_int(
            self.config.get("health_check_timeout_seconds"), 15, 5, 60
        )
        # 生图响应常超过聊天探针的 15 秒；只延长手动生图检测的等待时间。
        if api_type == "image_generation":
            timeout = max(timeout, 60)
        # 勾了「图像」才做读图检测：没勾就只测文字，省掉图像请求的耗时与费用。
        node = router_pool.find_node(
            getattr(self, "router_model", {}), f"api_upstream_{slot}"
        )
        supports_image = (
            "image" in node.get("capabilities", [])
            if node is not None and node.get("capabilities_customized")
            else MultiApiRouterProvider._capability_flags(raw)["image"]
        )
        with_image = (
            api_type in CHAT_COMPATIBLE_API_TYPES and supports_image
        )
        if with_image:
            # 传图给模型再等回答，实测比纯文本探针慢（最慢约 7s），放宽到 30s。
            timeout = max(timeout, 30)
        started = time.monotonic()
        client = AsyncOpenAI(
            api_key=api_key,
            base_url=api_base,
            timeout=timeout,
            max_retries=0,
        )
        try:
            has_response, protocol = await asyncio.wait_for(
                self._execute_typed_probe(
                    client,
                    api_type=api_type,
                    model=model,
                    with_image=with_image,
                ),
                timeout=timeout + 1,
            )
            latency_ms = int((time.monotonic() - started) * 1000)
            if not has_response:
                # 空响应多见于思考型模型耗尽探针输出预算，不等于配置错误，
                # 因此只展示、不参与自动跳过，避免冻结真实请求。
                return {
                    "ok": False,
                    "checked_at": int(time.time()),
                    "latency_ms": latency_ms,
                    "status": "响应为空",
                    "http_status": 200,
                    "error_type": "EmptyResponse",
                    "category": "empty_response",
                    "disposition": DISPOSITION_IGNORE,
                    "api_type": api_type,
                    "protocol": protocol,
                }
            logger.info(
                "[MultiApiRouter] 上游检测成功：%s，%dms。",
                name,
                latency_ms,
            )
            return {
                "ok": True,
                "checked_at": int(time.time()),
                "latency_ms": latency_ms,
                "status": "正常",
                "http_status": 200,
                "error_type": None,
                "api_type": api_type,
                "protocol": protocol,
            }
        except HealthProbeMismatch as exc:
            # 端点通、模型也回了话，只是没读出图里的颜色：不冻结上游，只提示。
            latency_ms = int((time.monotonic() - started) * 1000)
            logger.warning("[MultiApiRouter] 读图检测未通过：%s，%s", name, exc)
            return {
                "ok": False,
                "checked_at": int(time.time()),
                "latency_ms": latency_ms,
                "status": "读图检测未通过",
                "http_status": 200,
                "error_type": "ProbeMismatch",
                "category": "probe_mismatch",
                "disposition": DISPOSITION_IGNORE,
                "api_type": api_type,
                "protocol": f"Chat Completions（读图检测·{API_TYPE_LABELS[api_type]}）",
            }
        except Exception as exc:
            latency_ms = int((time.monotonic() - started) * 1000)
            category, disposition = classify(exc)
            status_code = _error_status(exc)
            error_type = type(exc).__name__
            # 判定全部来自 classify()，这里只负责把分类翻成页面文案。
            status = HEALTH_STATUS_LABELS.get(category, "连接或请求失败")
            logger.warning(
                "[MultiApiRouter] 上游检测失败：%s，%s%s；分类 %s/%s。",
                name,
                error_type,
                f" HTTP {status_code}" if status_code else "",
                category,
                disposition,
            )
            return {
                "ok": False,
                "checked_at": int(time.time()),
                "latency_ms": latency_ms,
                "status": status,
                "http_status": status_code,
                "error_type": error_type,
                "category": category,
                "disposition": disposition,
                "api_type": api_type,
                "protocol": API_TYPE_LABELS[api_type],
            }
        finally:
            await client.close()

    async def _probe_liveness(self, slot: int) -> dict:
        """零成本探活：只请求 GET /models，不消耗任何 token。

        定时巡检走这里，避免每小时对每个上游真打一次 Chat Completions。
        代价：它只能证明「端点可达、密钥可读、网络通」，无法证明「额度够、
        模型能答」——这两项留给手动检测与人工判断。
        """
        raw = self.config.get(f"upstream_{slot}") or {}
        if not isinstance(raw, dict):
            raw = {}
        name = str(raw.get("name") or f"Upstream {slot}")
        api_base = str(raw.get("api_base") or "").strip().rstrip("/")
        api_key = str(raw.get("api_key") or "").strip()
        model = str(raw.get("model") or "").strip()
        api_type = MultiApiRouterProvider._api_type(raw)
        if not api_base or not api_key or not model:
            return {
                "ok": False,
                "checked_at": int(time.time()),
                "latency_ms": 0,
                "status": "配置不完整",
                "http_status": None,
                "error_type": "ConfigurationError",
                "category": CATEGORY_CONFIG,
                "disposition": DISPOSITION_FAIL,
                "api_type": api_type,
                "protocol": "",
            }

        timeout = MultiApiRouterProvider._bounded_int(
            self.config.get("health_check_timeout_seconds"), 15, 5, 60
        )
        started = time.monotonic()
        client = AsyncOpenAI(
            api_key=api_key,
            base_url=api_base,
            timeout=timeout,
            max_retries=0,
        )
        protocol = "GET /models（不计费）"
        try:
            await asyncio.wait_for(client.models.list(), timeout=timeout + 1)
            latency_ms = int((time.monotonic() - started) * 1000)
            return {
                "ok": True,
                "checked_at": int(time.time()),
                "latency_ms": latency_ms,
                "status": "正常",
                "http_status": 200,
                "error_type": None,
                "category": None,
                "disposition": None,
                "api_type": api_type,
                "protocol": protocol,
            }
        except Exception as exc:
            latency_ms = int((time.monotonic() - started) * 1000)
            category, disposition = classify(exc)
            status_code = _error_status(exc)
            # 部分中转不实现 /models。404/405/501 只说明「无法用免费方式探活」，
            # 不能据此判定上游故障，否则会把可用上游冻结（disposition 置为不拦截）。
            if status_code in {404, 405, 501}:
                return {
                    "ok": False,
                    "checked_at": int(time.time()),
                    "latency_ms": latency_ms,
                    "status": "未提供 /models（未判定）",
                    "http_status": status_code,
                    "error_type": type(exc).__name__,
                    "category": category,
                    "disposition": DISPOSITION_IGNORE,
                    "api_type": api_type,
                    "protocol": protocol,
                }
            logger.warning(
                "[MultiApiRouter] 免费探活失败：%s，%s%s；分类 %s/%s。",
                name,
                type(exc).__name__,
                f" HTTP {status_code}" if status_code else "",
                category,
                disposition,
            )
            return {
                "ok": False,
                "checked_at": int(time.time()),
                "latency_ms": latency_ms,
                "status": HEALTH_STATUS_LABELS.get(category, "连接或请求失败"),
                "http_status": status_code,
                "error_type": type(exc).__name__,
                "category": category,
                "disposition": disposition,
                "api_type": api_type,
                "protocol": protocol,
            }
        finally:
            await client.close()

    def _record_health_success(self, slot: int, result: dict) -> None:
        """真实调用成功时覆盖该槽位健康结果，立即解除自动路由的健康跳过。"""
        if 1 <= slot <= MAX_UPSTREAMS:
            # 与 _check_upstream_slot 保持一致：写入都在事件循环内完成，不另加锁。
            self._health_results[slot] = result

    async def _check_upstream_slot(self, slot: int, *, liveness: bool = False) -> dict:
        if slot < 1 or slot > MAX_UPSTREAMS:
            raise ValueError(f"上游编号必须在 1 到 {MAX_UPSTREAMS} 之间。")
        if slot in self._health_inflight:
            raise RuntimeError("该上游正在检测中。")
        self._health_inflight.add(slot)
        try:
            async with self._health_semaphore:
                # 定时巡检只要"接口是否正常"，用零成本的 GET /models；
                # 手动检测仍走真实请求，能顺带验证模型确实会回答。
                result = await (
                    self._probe_liveness(slot) if liveness else self._probe_upstream(slot)
                )
                self._health_results[slot] = result
                return result
        finally:
            self._health_inflight.discard(slot)

    def _strategy_data(self) -> dict:
        """页面展示用的「当前生效策略」摘要，避免把同一组参数重复摆两遍。"""
        router = self.router
        if router is None:
            return {"mode": "disabled", "summary": "插件未启用"}
        return {
            "mode": "overall",
            "summary": (
                f"整体自动分配：按顺序依次尝试，首个响应即停止，"
                f"单次最多 {router.max_attempts} 个、总时限 {router.route_timeout_seconds}s；"
                f"单次接口超时 {router.request_timeout_seconds}s，"
                f"每个上游临时异常最多重试 {router.upstream_retry_count} 次，"
                f"间隔 {router.retry_interval_seconds:g}s，不按连续失败冻结接口"
            ),
            "overall_provider_id": router.meta().id,
            "pinned_provider_prefix": PINNED_PROVIDER_PREFIX,
            "max_attempts": router.max_attempts,
            "route_timeout_seconds": router.route_timeout_seconds,
            "failure_threshold": router.failure_threshold,
            "cooldown_seconds": router.cooldown_seconds,
            "circuit_breaker_enabled": False,
            "request_timeout_seconds": router.request_timeout_seconds,
            "upstream_retry_count": router.upstream_retry_count,
            "retry_interval_seconds": router.retry_interval_seconds,
            "upstream_max_attempts": router.upstream_retry_count + 1,
            "skip_unhealthy_upstreams": router.skip_unhealthy,
            "fallback_to_main_model": router.fallback_to_main,
            "upstream_count": len(router.upstreams),
        }

    async def api_upstreams(self):
        reference_data = await self._slot_reference_data()
        return json_response(
            {
                "provider_id": (
                    self.router.meta().id if self.router else "multi_api_router"
                ),
                "runtime_upstream_count": (
                    len(self.router.upstreams) if self.router else 0
                ),
                "strategy": self._strategy_data(),
                # 删除即释放的编号若仍被其他插件引用，暂不参与复用。
                **reference_data,
                "upstreams": [
                    self._upstream_public_data(slot) for slot in self._render_slots()
                ],
            }
        )

    def _pool_node_view(self, node: Mapping) -> dict:
        node_id = str(node.get("id") or "")
        key = self._key_resolver().resolve(node)
        slot = int(node.get("legacy_slot") or 0)
        health = (
            getattr(self, "_health_results", {}).get(slot) if slot else None
        )
        return {
            "id": node_id,
            "name": str(node.get("name") or ""),
            "provider_id": router_pool.node_provider_id(node),
            "api_type": str(node.get("api_type") or "chat"),
            "api_type_label": API_TYPE_LABELS.get(
                str(node.get("api_type") or "chat"), "聊天"
            ),
            "base_url": str(node.get("base_url") or ""),
            "model": str(node.get("model") or ""),
            "enabled": bool(node.get("enabled", False)),
            "enable_thinking": bool(node.get("enable_thinking", False)),
            "reasoning_effort": MultiApiRouterProvider._reasoning_effort_value(node),
            "system_prompt_enabled": node.get("system_prompt_enabled") is True,
            "health": health,
            "capabilities": list(node.get("capabilities") or []),
            "capability_label": _capability_text(
                {key: key in set(node.get("capabilities") or []) for key in CAPABILITY_KEYS}
            ),
            "api_key_present": bool(key),
            "api_key_masked": self._mask_api_key(key),
            "groups": router_pool.groups_for_node(self.router_model, node_id),
        }

    def _pool_group_view(self, group: Mapping) -> dict:
        node_names = {
            str(node.get("id")): str(node.get("name") or node.get("id"))
            for node in self.router_model.get("nodes") or []
            if isinstance(node, Mapping)
        }
        members = []
        for member in group.get("members") or []:
            api_id = str(member.get("api_id") or "")
            members.append({
                "api_id": api_id,
                "name": node_names.get(api_id, api_id),
                "order": int(member.get("order") or 0),
                "enabled": bool(member.get("enabled", True)),
            })
        schedule = []
        for item in group.get("schedule") or []:
            api_id = str(item.get("api_id") or "")
            schedule.append({
                "id": str(item.get("id") or ""),
                "api_id": api_id,
                "name": node_names.get(api_id, api_id),
                "start": str(item.get("start") or ""),
                "end": str(item.get("end") or ""),
                "enabled": bool(item.get("enabled", True)),
            })
        group_type = str(group.get("type") or router_pool.GROUP_STANDARD)
        default_api_id = str(group.get("default_api_id") or "")
        timezone_mode = str(
            group.get("timezone_mode") or router_pool.TIMEZONE_MODE_LOCAL
        )
        timezone_offset = int(group.get("timezone_offset_minutes") or 0)
        server_tz = router_pool.server_timezone_info()
        group_now = datetime.now(
            router_pool.timezone_for(timezone_mode, timezone_offset)
        )
        schedule_items = [
            item for item in group.get("schedule") or []
            if isinstance(item, Mapping)
        ]
        def slot_pending(item: Mapping) -> bool:
            start = router_pool.parse_hhmm(item.get("start"))
            end = router_pool.parse_hhmm(
                item.get("end"), allow_end_of_day=True
            )
            return start is None or end is None or start == end

        schedule_pending = bool(
            group_type == router_pool.GROUP_TIME_SLOT
            and (
                not default_api_id
                or any(
                    slot_pending(item)
                    for item in schedule_items
                    if bool(item.get("enabled", True))
                )
            )
        )
        return {
            "id": str(group.get("id") or ""),
            "number": int(group.get("number") or 0),
            "name": str(group.get("name") or ""),
            "type": group_type,
            "type_label": "时段组" if group_type == router_pool.GROUP_TIME_SLOT else "标准路由组",
            "default": bool(group.get("default")),
            "provider_id": router_pool.group_provider_id(group),
            "members": members,
            "policy": group.get("policy") or {},
            "schedule": schedule,
            "active_weekdays": (
                router_pool.time_slot_weekdays(group) if group_type == router_pool.GROUP_TIME_SLOT else []
            ),
            "default_api_id": default_api_id,
            "default_api_name": node_names.get(default_api_id, default_api_id),
            "timezone_mode": timezone_mode,
            "timezone_offset_minutes": timezone_offset,
            "timezone_label": router_pool.timezone_label(
                timezone_mode, timezone_offset
            ),
            "server_timezone": server_tz,
            "now_label": group_now.strftime("%Y-%m-%d %H:%M"),
            "schedule_pending": schedule_pending,
            "deletable": not bool(group.get("default")),
        }

    def _pool_view(self) -> dict:
        self._ensure_router_model()
        model = self.router_model
        groups = [
            self._pool_group_view(group)
            for group in model.get("groups") or []
            if isinstance(group, Mapping)
        ]
        assigned_ids = {
            str(member.get("api_id"))
            for group in model.get("groups") or []
            if isinstance(group, Mapping)
            for member in group.get("members") or []
            if isinstance(member, Mapping)
        } | {
            str(item.get("api_id"))
            for group in model.get("groups") or []
            if isinstance(group, Mapping)
            for item in group.get("schedule") or []
            if isinstance(item, Mapping)
        }
        return {
            "plugin_version": getattr(star_map.get(__name__), "version", "") or "",
            "schema_version": model.get("schema_version"),
            "migration_version": model.get("migration_version"),
            "default_group_id": model.get("default_group_id"),
            "key_storage_version": model.get(
                "key_storage_version", router_pool.KEY_STORAGE_VERSION
            ),
            "server_timezone": router_pool.server_timezone_info(),
            "hard_cap": {
                "enabled": bool(
                    self.config.get("standalone_hard_timeout_enabled", False)
                ),
                "seconds": self.router._bounded_int(
                    self.config.get("standalone_hard_timeout_seconds"), 600, 1, 3600
                ) if self.router else int(
                    self.config.get("standalone_hard_timeout_seconds", 600)
                ),
            },
            "migration": {
                "created_nodes": list(self._migration_report.get("created_nodes") or []),
                "created_default_group": bool(
                    self._migration_report.get("created_default_group")
                ),
                "member_count": int(self._migration_report.get("member_count") or 0),
                "warnings": list(self._migration_report.get("warnings") or []),
                "error": self._migration_report.get("error", ""),
            },
            "preferences": self._ui_preferences(),
            "nodes": [
                self._pool_node_view(node)
                for node in model.get("nodes") or []
                if isinstance(node, Mapping)
            ],
            "groups": groups,
            "stats": {
                "node_count": len(model.get("nodes") or []),
                "group_count": len(groups),
                "assigned_count": len(assigned_ids),
                "public_only_count": max(
                    0, len(model.get("nodes") or []) - len(assigned_ids)
                ),
            },
        }

    async def api_pool(self):
        return json_response(self._pool_view())

    @staticmethod
    def _prompt_dashboard_error(endpoint: str):
        # Both host dispatchers assign username. The v1 bridge also admits API
        # keys, identified by the host's reserved username prefix.
        try:
            username = getattr(request, "username", None)
            path = getattr(request, "path", None)
        except RuntimeError:
            username, path = None, None
        if not isinstance(username, str) or not username.strip():
            return error_response("请先登录 AstrBot 控制台", status_code=401)
        suffix = f"/{PLUGIN_NAME}/pool/node/{endpoint}"
        if username.startswith(API_KEY_USERNAME_PREFIX) or path not in (
            f"/api/plug{suffix}", f"/api/v1/plugins/extensions{suffix}",
        ):
            return error_response("仅 AstrBot 控制台可以管理节点提示词", status_code=403)
        return None

    async def api_pool_node_prompt(self):
        if (error := self._prompt_dashboard_error("prompt")) is not None:
            return error
        node_id = str(request.query.get("id") or "").strip()
        if not node_id:
            return error_response("请提供 API ID", status_code=400)
        async with self._config_write_lock():
            node = router_pool.find_node(self._ensure_router_model(), node_id)
            if node is None:
                return error_response("公共池中不存在此 API", status_code=404)
            return json_response(
                router_pool.node_system_prompt(node), headers={"Cache-Control": "no-store"},
            )

    async def api_pool_health(self):
        model = self._ensure_router_model()
        return json_response({
            "health": {
                node["id"]: self._health_results.get(node.get("legacy_slot"))
                for node in model["nodes"]
            }
        })

    def _config_write_lock(self) -> asyncio.Lock:
        if not hasattr(self, "_save_lock"):
            self._save_lock = asyncio.Lock()
        return self._save_lock

    def _migration_write_error(self):
        if getattr(self, "_migration_report", {}).get("error"):
            return error_response(
                "路由模型尚未完成迁移落盘。请检查插件数据目录权限并重载后再保存。",
                status_code=503,
            )
        return None

    async def _first_free_slot(self) -> int:
        available = [
            slot for slot in range(1, MAX_UPSTREAMS + 1)
            if not router_pool.legacy_slot_has_data(self.config.get(f"upstream_{slot}"))
            and router_pool.find_node(self.router_model, f"api_upstream_{slot}") is None
        ]
        if not available:
            raise ValueError(f"公共池已满：最多 {MAX_UPSTREAMS} 个 API")
        references = await self._collect_slot_references()
        if references is None:
            raise ValueError("外部引用核对不完整，无法安全分配 API 编号。")
        for slot in available:
            if not references.get(slot):
                return slot
        raise ValueError("剩余 API 编号均被外部引用，请先在宿主或其他插件中解除引用。")

    async def api_pool_node_save(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        allowed = {
            "id", "name", "api_type", "api_base", "api_key", "model",
            "supports_tools", "supports_text", "supports_image", "supports_audio",
            "enable_thinking", "reasoning_effort", "extra_body",
        } | router_pool.SYSTEM_PROMPT_FIELDS
        if router_pool.SYSTEM_PROMPT_FIELDS.intersection(payload):
            if (error := self._prompt_dashboard_error("save")) is not None:
                return error
        unknown = set(payload) - allowed
        if unknown:
            return error_response(f"包含不支持的字段: {sorted(unknown)}", status_code=400)
        async with self._config_write_lock():
            if (error := self._migration_write_error()) is not None:
                return error
            return await self._save_pool_node(payload)

    async def _save_pool_node(self, payload: dict):
        self._ensure_router_model()
        node_id = str(payload.get("id") or "").strip()
        try:
            node = None
            if node_id:
                node = router_pool.find_node(self.router_model, node_id)
                if node is None:
                    raise ValueError(f"公共池中不存在 API: {node_id}")
                slot = int(node.get("legacy_slot") or 0)
                if not 1 <= slot <= MAX_UPSTREAMS:
                    raise ValueError("该 API 没有可编辑的旧槽位来源")
            else:
                slot = await self._first_free_slot()
            existing = self.config.get(f"upstream_{slot}")
            existing = existing if isinstance(existing, Mapping) else {}
            # 公共池编辑只改连接信息，不改变旧“启用路由”勾选；新 API 默认不勾选。
            route_flag = MultiApiRouterProvider._route_enabled(existing) if node else False
            raw = {
                key: payload[key]
                for key in (
                    "name", "api_type", "api_base", "api_key", "model",
                    "supports_tools", "supports_text", "supports_image",
                    "supports_audio", "enable_thinking", "reasoning_effort",
                    "extra_body",
                )
                if key in payload
            }
            raw["enabled"] = route_flag
            raw["route_enabled"] = route_flag
            if node is not None:
                raw["priority"] = existing.get("priority")
            node_update = {}
            if any(field in raw for field in CAPABILITY_CONFIG_FIELDS.values()):
                api_type = str(raw.get("api_type") or "chat").strip().lower()
                if node is not None and node.get("api_type") == api_type:
                    previous_caps = self._node_capabilities(node)
                else:
                    previous_caps = router_pool.legacy_capability_flags({"api_type": api_type})
                flags = {
                    key: bool(raw.get(field, previous_caps[key]))
                    for key, field in CAPABILITY_CONFIG_FIELDS.items()
                }
                if api_type in CHAT_COMPATIBLE_API_TYPES and not any(
                    flags[key] for key in ("text", "image", "audio")
                ):
                    raise ValueError("聊天兼容 API 至少需要勾选文字、图像或音频之一")
                raw.update({field: flags[key] for key, field in CAPABILITY_CONFIG_FIELDS.items()})
                node_update.update(
                    capabilities=[key for key in CAPABILITY_KEYS if flags[key]],
                    capabilities_customized=True,
                )
            candidate = deepcopy(dict(self.config))
            candidate[f"upstream_{slot}"] = self._coerce_upstream_payload(
                slot, raw, config=candidate
            )
            settings = router_pool.validate_node_system_prompt(
                payload, node or {}, candidate[f"upstream_{slot}"],
            )
            if router_pool.SYSTEM_PROMPT_FIELDS.intersection(payload):
                node_update.update(settings)
            if not self._slot_configured(candidate[f"upstream_{slot}"]):
                raise ValueError("请填写完整的 API Base、API Key 和模型 ID。")
            if node is not None and not self._slot_configured(existing):
                references = await self._collect_slot_references()
                if references is None or references.get(slot):
                    raise ValueError("该编号可能仍被外部引用，暂不能保存为可用 API。")
            if not node_update:
                await self._commit_upstream_config(candidate, set())
            else:
                await self._commit_upstream_config(candidate, set(), node_update=(slot, node_update))
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        except Exception as exc:
            logger.error("[MultiApiRouter] 保存公共池 API 失败：%s", type(exc).__name__)
            return error_response("保存或生效失败，请查看日志中的回滚结果。", status_code=500)
        return json_response(self._pool_view())

    async def api_pool_node_delete(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict) or set(payload) != {"id"}:
            return error_response("请提供要删除的 API ID", status_code=400)
        async with self._config_write_lock():
            if (error := self._migration_write_error()) is not None:
                return error
            model = self._ensure_router_model()
            node = router_pool.find_node(model, str(payload.get("id") or "").strip())
            if node is None:
                return error_response("公共池中不存在此 API", status_code=404)
            slot = int(node.get("legacy_slot") or 0)
            if not 1 <= slot <= MAX_UPSTREAMS:
                return error_response("该 API 没有关联的配置槽位", status_code=400)
            try:
                router_pool.validate_legacy_node_removal(model, {slot})
                references = await self._collect_slot_references()
                if references is None:
                    return error_response("无法核对外部引用，暂不能删除此 API。", status_code=409)
                if references.get(slot):
                    return error_response(
                        "此 API 仍被 AstrBot 或其他插件使用。请先更换对应的 Provider，再删除。",
                        status_code=409,
                    )
                if slot in getattr(self, "_health_inflight", set()):
                    return error_response("此 API 正在检测，请稍后删除。", status_code=409)
                candidate = deepcopy(dict(self.config))
                candidate.pop(f"upstream_{slot}", None)
                await self._commit_upstream_config(candidate, {slot})
            except ValueError as exc:
                return error_response(str(exc), status_code=400)
            except Exception:
                logger.exception("[MultiApiRouter] 删除公共池 API 失败")
                return error_response("删除或生效失败，请查看日志中的回滚结果。", status_code=500)
            return json_response(self._pool_view())

    async def _apply_router_model(self, candidate: dict):
        old_model = deepcopy(self.router_model)
        persist = bool(getattr(self, "_model_persist_enabled", False))
        try:
            self.router_model = candidate
            if persist:
                router_pool.save_model(candidate, self._router_model_dir())
            await self._install_router_providers()
        except (Exception, asyncio.CancelledError):
            self.router_model = old_model
            if persist:
                try:
                    router_pool.save_model(old_model, self._router_model_dir(), backup=False)
                except Exception:
                    pass
            raise

    async def api_pool_group_save(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        allowed = {
            "group_id", "name", "type", "members", "policy", "schedule",
            "default_api_id", "timezone_mode", "timezone_offset_minutes", "active_weekdays",
        }
        unknown = set(payload) - allowed
        if unknown:
            return error_response(f"包含不支持的字段: {sorted(unknown)}", status_code=400)
        async with self._config_write_lock():
            if (error := self._migration_write_error()) is not None:
                return error
            return await self._save_pool_group(payload)

    async def _save_pool_group(self, payload: dict):
        self._ensure_router_model()
        try:
            candidate = deepcopy(self.router_model)
            group_id = str(payload.get("group_id") or "").strip()
            if group_id:
                router_pool.update_group(candidate, group_id, payload)
            else:
                created = router_pool.create_group(
                    candidate, payload.get("name"), payload.get("type")
                )
                # 新建时把同一份成员/策略/时段一并落盘，避免 UI 需要两次请求。
                router_pool.update_group(candidate, created["id"], payload)
            await self._apply_router_model(candidate)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        except Exception:
            logger.exception("[MultiApiRouter] 保存路由组失败")
            return error_response("保存或生效失败，请查看日志中的回滚结果。", status_code=500)
        return json_response(self._pool_view())

    async def api_pool_group_delete(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        if set(payload) - {"group_id"}:
            return error_response("只支持 group_id 字段", status_code=400)
        async with self._config_write_lock():
            if (error := self._migration_write_error()) is not None:
                return error
            return await self._delete_pool_group(payload)

    async def _delete_pool_group(self, payload: dict):
        self._ensure_router_model()
        try:
            candidate = deepcopy(self.router_model)
            group_id = str(payload.get("group_id") or "").strip()
            if not group_id:
                raise ValueError("group_id 不能为空")
            router_pool.delete_group(candidate, group_id)
            await self._apply_router_model(candidate)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        except Exception:
            logger.exception("[MultiApiRouter] 删除路由组失败")
            return error_response("删除或生效失败，请查看日志中的回滚结果。", status_code=500)
        return json_response(self._pool_view())

    async def api_pool_global_save(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        allowed = {"standalone_hard_timeout_enabled", "standalone_hard_timeout_seconds"}
        unknown = set(payload) - allowed
        if unknown:
            return error_response(f"包含不支持的字段: {sorted(unknown)}", status_code=400)
        async with self._config_write_lock():
            if (error := self._migration_write_error()) is not None:
                return error
            return await self._save_pool_global(payload)

    async def _save_pool_global(self, payload: dict):
        try:
            candidate = deepcopy(dict(self.config))
            if "standalone_hard_timeout_enabled" in payload:
                candidate["standalone_hard_timeout_enabled"] = bool(
                    payload["standalone_hard_timeout_enabled"]
                )
            if "standalone_hard_timeout_seconds" in payload:
                candidate["standalone_hard_timeout_seconds"] = self._coerce_global_int(
                    "standalone_hard_timeout_seconds",
                    payload["standalone_hard_timeout_seconds"],
                )
            await self._commit_upstream_config(candidate, set())
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        except Exception:
            logger.exception("[MultiApiRouter] 保存公共池全局设置失败")
            return error_response("保存或生效失败，请查看日志中的回滚结果。", status_code=500)
        return json_response(self._pool_view())

    async def api_check_upstream(self):
        payload = await request.json(default={})
        try:
            slot = int(payload.get("slot", 0))
            result = await self._check_upstream_slot(slot)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        except RuntimeError as exc:
            return error_response(str(exc), status_code=409)
        return json_response(
            {
                "slot": slot,
                "result": result,
                "upstream": self._upstream_public_data(slot),
            }
        )

    async def api_pool_node_test(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        if set(payload) - {"id"}:
            return error_response("只支持 id 字段", status_code=400)
        node_id = str(payload.get("id") or "").strip()
        if not node_id:
            return error_response("id 不能为空", status_code=400)
        self._ensure_router_model()
        node = router_pool.find_node(self.router_model, node_id)
        if node is None:
            return error_response(f"公共池中不存在 API: {node_id}", status_code=404)
        slot = int(node.get("legacy_slot") or 0)
        if not 1 <= slot <= MAX_UPSTREAMS:
            return error_response("该 API 没有可测试的旧槽位来源", status_code=400)
        try:
            result = await self._check_upstream_slot(slot)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        except RuntimeError as exc:
            return error_response(str(exc), status_code=409)
        return json_response(
            {
                "node_id": node_id,
                "result": result,
                "node": self._pool_node_view(node),
            }
        )

    async def api_pool_preference(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        if set(payload) - {"public_view"}:
            return error_response("只支持 public_view 字段", status_code=400)
        public_view = str(payload.get("public_view") or "").strip()
        if public_view not in {"cards", "list"}:
            return error_response("public_view 只能是 cards 或 list", status_code=400)
        try:
            preferences = self._save_ui_preferences({"public_view": public_view})
        except Exception:
            logger.exception("[MultiApiRouter] 保存页面展示偏好失败")
            return error_response("保存展示偏好失败，请查看日志", status_code=500)
        return json_response({"preferences": preferences})

    @staticmethod
    def _normalize_model_api_base(value: Any) -> str:
        raw = str(value or "").strip()[:2048]
        try:
            parsed = urlsplit(raw)
        except ValueError as exc:
            raise ValueError("API Base 不是合法 URL") from exc
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("API Base 必须是完整的 http:// 或 https:// 地址")
        if parsed.username or parsed.password:
            raise ValueError("API Base 不允许包含用户名或密码")
        if parsed.query or parsed.fragment:
            raise ValueError("API Base 不允许包含查询参数或片段")
        path = parsed.path.rstrip("/")
        if path.endswith("/models"):
            path = path[: -len("/models")]
        return urlunsplit((parsed.scheme, parsed.netloc, path, "", "")).rstrip("/")

    async def _fetch_visible_models(
        self,
        api_base: str,
        api_key: str,
    ) -> tuple[list[str], bool]:
        timeout = MultiApiRouterProvider._bounded_int(
            self.config.get("health_check_timeout_seconds"), 15, 5, 60
        )
        client = AsyncOpenAI(
            api_key=api_key,
            base_url=api_base,
            timeout=timeout,
            max_retries=0,
        )
        try:
            response = await asyncio.wait_for(
                client.models.list(),
                timeout=timeout + 1,
            )
            data = getattr(response, "data", response)
            model_ids = sorted(
                {
                    str(getattr(item, "id", "") or "").strip()
                    for item in data
                    if str(getattr(item, "id", "") or "").strip()
                },
                key=str.casefold,
            )
            return model_ids[:MAX_MODEL_OPTIONS], len(model_ids) > MAX_MODEL_OPTIONS
        finally:
            await client.close()

    async def api_list_models(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        unknown = set(payload) - {"api_base", "api_key", "slot", "node_id"}
        if unknown:
            return error_response(
                f"包含不支持的字段: {sorted(unknown)}",
                status_code=400,
            )
        try:
            node = None
            node_id = str(payload.get("node_id") or "").strip()
            if node_id:
                self._ensure_router_model()
                node = router_pool.find_node(self.router_model, node_id)
                if node is None:
                    raise ValueError(f"公共池中不存在 API: {node_id}")
            raw_base = str(payload.get("api_base") or "").strip()
            if not raw_base and node is not None:
                raw_base = str(node.get("base_url") or "").strip()
            api_base = self._normalize_model_api_base(raw_base)
            api_key = str(payload.get("api_key") or "").strip()[:2048]
            # 页面默认展示掩码；未编辑时用 slot / node_id 读取已保存密钥，
            # 避免要求用户重新输入，也不会把明文写进页面或日志。
            if not api_key or self._is_masked_api_key(api_key):
                if payload.get("slot") is not None:
                    try:
                        slot = int(payload.get("slot"))
                    except (TypeError, ValueError):
                        raise ValueError(
                            f"slot 必须是 1 到 {MAX_UPSTREAMS} 之间的整数"
                        )
                    if slot < 1 or slot > MAX_UPSTREAMS:
                        raise ValueError(f"slot 必须在 1 到 {MAX_UPSTREAMS} 之间")
                    saved = self.config.get(f"upstream_{slot}")
                    saved_key = (
                        str(saved.get("api_key") or "").strip()
                        if isinstance(saved, dict) else ""
                    )
                    if saved_key:
                        api_key = saved_key
                elif node is not None:
                    api_key = self._key_resolver().resolve(node)
            if not api_key or self._is_masked_api_key(api_key):
                raise ValueError("请先填写 API Key")
            async with self._model_list_semaphore:
                models, truncated = await self._fetch_visible_models(
                    api_base,
                    api_key,
                )
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        except Exception as exc:
            # 判定全部来自 classify()，这里只负责把分类翻成页面文案与 HTTP 码。
            category, disposition = classify(exc)
            status_code = _error_status(exc)
            message = MODEL_LIST_ERROR_MESSAGES.get(category, DEFAULT_MODEL_LIST_ERROR)
            logger.warning(
                "[MultiApiRouter] 获取模型列表失败：%s%s；分类 %s/%s。",
                type(exc).__name__,
                f" HTTP {status_code}" if status_code else "",
                category,
                disposition,
            )
            return error_response(
                message,
                status_code=504 if category == CATEGORY_TIMEOUT else 502,
            )
        return json_response(
            {
                "models": models,
                "count": len(models),
                "truncated": truncated,
            }
        )

    @staticmethod
    def _mask_api_key(api_key: str) -> str:
        """把 API Key 转成可安全展示的掩码（保留前缀与末 4 位）。

        Args:
            api_key: 原始密钥文本。

        Returns:
            形如 ``sk-a1b2****cdef`` 的掩码；空值返回空串，过短的密钥整体遮蔽。
        """
        key = str(api_key or "").strip()
        if not key:
            return ""
        # 长度不足时无法安全保留前后缀，整体遮蔽避免泄露过多字符。
        if len(key) <= 8:
            return API_KEY_MASK
        return f"{key[: min(7, len(key) - 5)]}{API_KEY_MASK}{key[-4:]}"

    @staticmethod
    def _is_masked_api_key(value: Any) -> bool:
        """判断表单提交的 API Key 是否仍是掩码形态（即用户未真正编辑）。"""
        return API_KEY_MASK in str(value or "")

    # 上游完整配置，供控制台编辑表单回填。
    # 默认只返回掩码（保留前缀与末 4 位）；兼容开关打开时才回退为明文。
    # 明文需走 /upstreams/config/reveal（带登录态校验与审计）。
    def _upstream_full_data(self, slot: int, *, expose_plain_key: bool = False) -> dict:
        raw = self.config.get(f"upstream_{slot}") or {}
        if not isinstance(raw, dict):
            raw = {}
        api_base = str(raw.get("api_base") or "").strip()
        api_key = str(raw.get("api_key") or "").strip()
        model = str(raw.get("model") or "").strip()
        api_key_masked = self._mask_api_key(api_key)
        capabilities = MultiApiRouterProvider._capability_flags(raw)
        return {
            "slot": slot,
            "route_enabled": MultiApiRouterProvider._chat_route_enabled(raw),
            "enabled": MultiApiRouterProvider._chat_route_enabled(raw),
            # 页面需要这两个字段来判断状态与展示健康结果；
            # 之前只返回配置值，导致加载后全部显示「配置不完整 / 未检测」。
            "configured": bool(api_base and api_key and model),
            "name": str(raw.get("name") or "").strip(),
            "api_base": api_base,
            # api_key 是表单回填值（默认掩码）；api_key_present 供页面判断是否显示「显示」按钮。
            "api_key": api_key if expose_plain_key else api_key_masked,
            "api_key_masked": api_key_masked,
            "api_key_present": bool(api_key),
            "model": model,
            "api_type": MultiApiRouterProvider._api_type(raw),
            "api_type_label": API_TYPE_LABELS[
                MultiApiRouterProvider._api_type(raw)
            ],
            "chat_compatible": (
                MultiApiRouterProvider._api_type(raw)
                in CHAT_COMPATIBLE_API_TYPES
            ),
            "priority": int(raw.get("priority", slot * 10)),
            "supports_tools": bool(capabilities.get("tool_use")),
            "supports_text": bool(capabilities.get("text")),
            "supports_image": bool(capabilities.get("image")),
            "supports_audio": bool(capabilities.get("audio")),
            "capabilities": capabilities,
            "capability_label": _capability_text(capabilities),
            "modalities": _modalities_of(capabilities),
            "enable_thinking": MultiApiRouterProvider._enable_thinking_value(raw),
            "reasoning_effort": MultiApiRouterProvider._reasoning_effort_value(raw),
            "provider_id": self._pinned_provider_id(slot),
            "provider_label": str(raw.get("name") or model or f"上游 {slot}"),
            "health": self._health_results.get(slot),
        }

    async def api_upstreams_config(self):
        try:
            global_fields = {
                "enabled": bool(self.config.get("enabled", True)),
                "provider_id": str(self.config.get("provider_id") or "multi_api_router").strip(),
                "request_timeout_seconds": self.router._bounded_int(
                    self.config.get("request_timeout_seconds"), 45, 5, 600
                ) if self.router else int(self.config.get("request_timeout_seconds", 45)),
                "route_timeout_seconds": self.router._bounded_int(
                    self.config.get("route_timeout_seconds"), 90, 5, 600
                ) if self.router else int(self.config.get("route_timeout_seconds", 90)),
                "max_attempts": self.router._bounded_int(
                    self.config.get("max_attempts"), 3, 1, 5
                ) if self.router else int(self.config.get("max_attempts", 3)),
                "upstream_retry_count": MultiApiRouterProvider._bounded_int(
                    self.config.get("upstream_retry_count"), 1, 0, 5
                ),
                "retry_interval_seconds": MultiApiRouterProvider._bounded_float(
                    self.config.get("retry_interval_seconds"), 1.0, 0, 3600
                ),
                "failure_threshold": 0,
                "cooldown_seconds": 0,
                "max_concurrency": self.router._bounded_int(
                    self.config.get("max_concurrency"), 4, 1, 128
                ) if self.router else int(self.config.get("max_concurrency", 4)),
                "max_input_chars": self.router._bounded_int(
                    self.config.get("max_input_chars"),
                    DEFAULT_MAX_INPUT_CHARS,
                    1000,
                    2000000,
                ) if self.router else int(
                    self.config.get("max_input_chars", DEFAULT_MAX_INPUT_CHARS)
                ),
                "max_output_tokens": self.router._bounded_int(
                    self.config.get("max_output_tokens"), 2048, 1, 131072
                ) if self.router else int(self.config.get("max_output_tokens", 2048)),
                **{key: self._coerce_global_int(key, self.config.get(key, default))
                   for key, (default, _, _) in self.GLOBAL_INT_FIELDS.items()
                   if key in ("max_image_bytes", "max_total_image_bytes", "max_image_count")},
                "history_image_compaction_enabled": bool(
                    self.config.get("history_image_compaction_enabled", True)
                ),
                "health_check_timeout_seconds": self.router._bounded_int(
                    self.config.get("health_check_timeout_seconds"), 15, 5, 60
                ) if self.router else int(self.config.get("health_check_timeout_seconds", 15)),
                # 新增策略项：健康检查跳过与主模型回退。
                "skip_unhealthy_upstreams": bool(
                    self.config.get("skip_unhealthy_upstreams", True)
                ),
                "health_skip_ttl_seconds": self.router._bounded_int(
                    self.config.get("health_skip_ttl_seconds"), 21600, 60, 604800
                ) if self.router else int(self.config.get("health_skip_ttl_seconds", 21600)),
                "fallback_to_main_model": bool(
                    self.config.get("fallback_to_main_model", True)
                ),
                "fallback_provider_id": str(
                    self.config.get("fallback_provider_id") or ""
                ).strip(),
                "standalone_hard_timeout_enabled": bool(
                    self.config.get("standalone_hard_timeout_enabled", False)
                ),
                "standalone_hard_timeout_seconds": self.router._bounded_int(
                    self.config.get("standalone_hard_timeout_seconds"), 600, 1, 3600
                ) if self.router else int(
                    self.config.get("standalone_hard_timeout_seconds", 600)
                ),
            }
        except Exception:
            global_fields = {key: self.config.get(key) for key in (
                "enabled", "provider_id", "request_timeout_seconds", "max_attempts",
                "route_timeout_seconds",
                "upstream_retry_count", "retry_interval_seconds",
                "failure_threshold", "cooldown_seconds", "max_concurrency",
                "max_input_chars", "max_output_tokens", "health_check_timeout_seconds",
                "max_image_bytes", "max_total_image_bytes", "max_image_count",
                "history_image_compaction_enabled",
                "skip_unhealthy_upstreams", "health_skip_ttl_seconds",
                "fallback_to_main_model", "fallback_provider_id",
                "standalone_hard_timeout_enabled", "standalone_hard_timeout_seconds",
            )}
            global_fields.update(failure_threshold=0, cooldown_seconds=0)
            global_fields.update(
                upstream_retry_count=MultiApiRouterProvider._bounded_int(
                    self.config.get("upstream_retry_count"), 1, 0, 5
                ),
                retry_interval_seconds=MultiApiRouterProvider._bounded_float(
                    self.config.get("retry_interval_seconds"), 1.0, 0, 3600
                ),
            )
        # 整体 ID 恒定，配置里即使残留旧值也不影响展示与运行时。
        global_fields["provider_id"] = PROVIDER_TYPE
        reference_data = await self._slot_reference_data()
        return json_response(
            {
                "provider_id": (
                    self.router.meta().id if self.router else "multi_api_router"
                ),
                "runtime_upstream_count": (
                    len(self.router.upstreams) if self.router else 0
                ),
                "strategy": self._strategy_data(),
                "global": global_fields,
                # 已释放但仍被外部引用的编号：页面新增时应跳过并给出提示。
                **reference_data,
                "upstreams": [
                    self._upstream_full_data(
                        slot,
                        expose_plain_key=bool(
                            self.config.get("expose_plain_api_keys", False)
                        ),
                    )
                    for slot in self._render_slots()
                ],
            }
        )

    def _reveal_audit_path(self) -> Path:
        """审计日志与 auto_bindings.json 同目录，便于随插件数据一起备份。"""
        return self._state_path.parent / API_KEY_REVEAL_AUDIT

    def _write_reveal_audit(self, record: dict) -> bool:
        """追加一条明文 Key 揭示审计记录；写入失败返回 False（调用方应拒绝返回密钥）。"""
        try:
            path = self._reveal_audit_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            logger.exception("[MultiApiRouter] 写入 API Key 揭示审计日志失败")
            return False
        return True

    async def api_reveal_upstream_key(self):
        """按需揭示单个上游的明文 API Key。

        安全约束：
        - 必须带控制台登录态（request.username 由 Dashboard JWT 注入）；
        - 每次调用都先写审计日志（谁、何时、哪个上游、来源 IP/UA），日志不记 Key；
        - 审计写入失败时拒绝返回密钥，避免出现无记录的明文外泄。
        """
        username = str(getattr(request, "username", "") or "").strip()
        if not username:
            return error_response(
                "需要登录 AstrBot 控制台后才能查看 API Key",
                status_code=401,
            )
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        if set(payload) == {"id"}:
            model = self._ensure_router_model()
            node = router_pool.find_node(model, str(payload.get("id") or "").strip())
            if node is None:
                return error_response("公共池中不存在此 API", status_code=404)
            raw_slot = node.get("legacy_slot")
        elif set(payload) == {"slot"}:
            raw_slot = payload["slot"]
        else:
            return error_response("请提供一个 API ID 或上游编号", status_code=400)
        try:
            slot = int(raw_slot)
        except (TypeError, ValueError):
            return error_response(
                f"slot 必须是 1 到 {MAX_UPSTREAMS} 之间的整数",
                status_code=400,
            )
        if slot < 1 or slot > MAX_UPSTREAMS:
            return error_response(
                f"slot 必须在 1 到 {MAX_UPSTREAMS} 之间",
                status_code=400,
            )
        raw = self.config.get(f"upstream_{slot}")
        raw = raw if isinstance(raw, dict) else {}
        api_key = str(raw.get("api_key") or "").strip()
        if not api_key:
            return error_response("该上游尚未配置 API Key", status_code=404)

        headers = getattr(request, "headers", {}) or {}
        record = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "timestamp": int(time.time()),
            "username": username,
            "slot": slot,
            "upstream_name": str(raw.get("name") or "").strip()[:80],
            "client_host": str(getattr(request, "client_host", "") or ""),
            "user_agent": str(headers.get("user-agent", "") or "")[:512],
        }
        if not self._write_reveal_audit(record):
            return error_response(
                "审计日志写入失败，已拒绝返回 API Key",
                status_code=500,
            )
        logger.info(
            "[MultiApiRouter] 用户 %s 查看了上游 %s 的明文 API Key（来源 %s）。",
            username,
            slot,
            record["client_host"] or "unknown",
        )
        return json_response(
            {
                "slot": slot,
                "api_key": api_key,
                "revealed_by": username,
            }
        )

    @staticmethod
    def _bounded_priority(value, default: int) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
        return max(-10000, min(10000, parsed))

    # 全局数字字段范围：key -> (default, min, max)
    GLOBAL_INT_FIELDS = {
        "request_timeout_seconds": (45, 5, 600),
        "route_timeout_seconds": (90, 5, 600),
        "max_attempts": (3, 1, 5),
        "upstream_retry_count": (1, 0, 5),
        # 旧客户端仍可提交这些字段，但保存时归零，不再激活固定冻结。
        "failure_threshold": (0, 0, 0),
        "cooldown_seconds": (0, 0, 0),
        "max_concurrency": (4, 1, 128),
        "max_input_chars": (DEFAULT_MAX_INPUT_CHARS, 1000, 2000000),
        "max_image_bytes": (8 * 1024 * 1024, 1024, 64 * 1024 * 1024),
        "max_total_image_bytes": (32 * 1024 * 1024, 1024, 128 * 1024 * 1024),
        "max_image_count": (32, 1, 128),
        "max_output_tokens": (2048, 1, 131072),
        "health_check_timeout_seconds": (15, 5, 60),
        "health_skip_ttl_seconds": (21600, 60, 604800),
        "standalone_hard_timeout_seconds": (600, 1, 3600),
    }

    GLOBAL_FLOAT_FIELDS = {"retry_interval_seconds": (1.0, 0, 3600)}

    def _validate_timing_value(self, key: str, value) -> int | float:
        """页面数字必须合法；先校验再写入，避免非法重试配置污染内存。"""
        bounds = self.GLOBAL_FLOAT_FIELDS if key in self.GLOBAL_FLOAT_FIELDS else self.GLOBAL_INT_FIELDS
        _, low, high = bounds[key]
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{key} 必须是 {low} 到 {high} 之间的数字")
        if isinstance(value, bool) or not math.isfinite(parsed) or not low <= parsed <= high:
            raise ValueError(f"{key} 必须是 {low} 到 {high} 之间的数字")
        if key in self.GLOBAL_INT_FIELDS:
            if not parsed.is_integer():
                raise ValueError(f"{key} 必须是整数")
            return int(parsed)
        return parsed

    def _coerce_global_int(self, key: str, value) -> int:
        default, low, high = self.GLOBAL_INT_FIELDS[key]
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = int(self.config.get(key, default) or default)
        return max(low, min(high, parsed))

    def _coerce_upstream_payload(
        self, slot: int, raw: Any, *, config: Mapping | None = None,
    ) -> dict:
        existing_config = self.config if config is None else config
        if raw is None:
            return {"enabled": False}
        if not isinstance(raw, dict):
            raise ValueError(f"上游 {slot} 必须是对象")
        allowed = {
            "route_enabled", "enabled", "api_type",
            "name", "api_base", "api_key", "model",
            "priority", "supports_tools", "enable_thinking", "reasoning_effort",
            "extra_body",
            # 「能力勾选」新增三项；工具调用沿用既有的 supports_tools。
            "supports_text", "supports_image", "supports_audio",
        }
        unknown = set(raw) - allowed
        if unknown:
            raise ValueError(f"上游 {slot} 包含不支持的字段: {sorted(unknown)}")
        name = str(raw.get("name") or "").strip()[:80]
        api_base = str(raw.get("api_base") or "").strip()[:2048]
        # 页面默认回显掩码。用户未编辑就直接保存时沿用已存密钥，
        # 否则会把真 Key 覆盖成 "****"；掩码形态或与当前掩码一致都算未编辑。
        existing_raw = existing_config.get(f"upstream_{slot}")
        existing_raw = existing_raw if isinstance(existing_raw, dict) else {}
        existing_key = str(existing_raw.get("api_key") or "").strip()
        submitted_key = raw.get("api_key")
        if submitted_key is None:
            api_key = existing_key
        else:
            candidate = str(submitted_key or "").strip()[:2048]
            if self._is_masked_api_key(candidate) or (
                existing_key and candidate == self._mask_api_key(existing_key)
            ):
                api_key = existing_key
            else:
                api_key = candidate
        model = str(raw.get("model") or "").strip()[:256]
        api_type = str(raw.get("api_type") or "chat").strip().lower()
        if api_type not in API_TYPE_LABELS:
            raise ValueError(
                f"上游 {slot} 的 API 类型无效，可选值: {sorted(API_TYPE_LABELS)}"
            )
        # 新字段优先，旧 enabled 继续兼容；无显式开关时完整配置默认参与路由。
        route_enabled = (
            bool(raw.get("route_enabled"))
            if "route_enabled" in raw
            else bool(raw.get("enabled"))
            if "enabled" in raw
            else bool(api_base and api_key and model)
        )
        # 当前宿主没有生图 Provider，且非聊天协议不能伪装成 Chat Provider。
        # 分类仍会保存并按真实协议检测，但自动路由只开放聊天兼容类型。
        if api_type not in CHAT_COMPATIBLE_API_TYPES:
            route_enabled = False
        priority = self._bounded_priority(raw.get("priority"), slot * 10)
        # 「能力勾选」：多模态按勾选项落盘；其余类型按协议归一化，
        # 避免旧页面或旧客户端写入与类型矛盾的能力组合。
        capabilities = MultiApiRouterProvider._capability_flags(raw)
        if api_type in CAPABILITY_EDITABLE_API_TYPES and not (
            capabilities["text"] or capabilities["image"] or capabilities["audio"]
        ):
            raise ValueError(
                f"上游 {slot} 的多模态至少需要勾选 文字 / 图像 / 音频 之一"
            )
        # 工具调用来自能力归一化结果；聊天兼容类型默认开启。
        supports_tools = bool(capabilities.get("tool_use"))
        if "enable_thinking" in raw:
            enable_thinking = bool(raw.get("enable_thinking", False))
        else:
            existing = existing_config.get(f"upstream_{slot}")
            enable_thinking = MultiApiRouterProvider._enable_thinking_value(
                existing if isinstance(existing, dict) else {}
            )
        if "reasoning_effort" in raw:
            submitted = raw.get("reasoning_effort")
            reasoning_effort = str(submitted or "").strip().lower()
            if reasoning_effort and reasoning_effort not in router_pool.REASONING_EFFORT_VALUES:
                raise ValueError(
                    f"上游 {slot} 的思考强度无效，可选值: 空、low、medium、high"
                )
        else:
            existing = existing_config.get(f"upstream_{slot}")
            reasoning_effort = MultiApiRouterProvider._reasoning_effort_value(
                existing if isinstance(existing, Mapping) else {}
            )
        if route_enabled and (not api_base or not api_key or not model):
            raise ValueError(
                f"上游 {slot} 已启用路由但缺少 API Base / API Key / 模型 ID"
            )
        # 保留 extra_body：前端表单不展示该字段，这里若前端未提交则沿用已有配置，
        # 避免热重载/保存时把上游自定义请求体（如 {"enable_thinking": false}）静默清空。
        extra_body = raw.get("extra_body")
        if extra_body is None:
            existing = existing_config.get(f"upstream_{slot}")
            if isinstance(existing, dict):
                extra_body = existing.get("extra_body")
        result = {
            # 配置落盘继续使用 enabled，避免旧配置迁移和旧版本回滚歧义；
            # Web API 与运行态统一暴露 route_enabled 语义。
            "enabled": route_enabled,
            "api_type": api_type,
            "name": name,
            "api_base": api_base,
            "api_key": api_key,
            "model": model,
            "priority": priority,
            "supports_tools": supports_tools,
            "supports_text": bool(capabilities.get("text")),
            "supports_image": bool(capabilities.get("image")),
            "supports_audio": bool(capabilities.get("audio")),
            "enable_thinking": enable_thinking,
            "reasoning_effort": reasoning_effort,
        }
        if extra_body is not None:
            result["extra_body"] = extra_body
        return result

    async def _reload_router(self) -> None:
        """配置变更后热重载：与冷启动一致，按总开关决定父节点是否注册。

        关闭总开关时撤掉旧默认入口，并恢复 Router 管理的自动绑定。
        """
        self._refresh_router_model(
            persist=bool(getattr(self, "_model_persist_enabled", False))
        )
        await self._install_router_providers()
        # 绑定恢复也是生效条件；失败交给保存事务回滚，不能虚报全部成功。
        await self._reconcile_auto_bindings()
        logger.info(
            "[MultiApiRouter] 配置已保存并热重载：父 Provider %s，当前默认组 %d 个成员，"
            "公共池 %d 个 API，路由组 %d 个，%d 个 Provider。",
            "已注册" if self.config.get("enabled", True) else "已关闭",
            len(self.router.upstreams) if self.router else 0,
            len(self.router_model.get("nodes") or []),
            len(self.router_model.get("groups") or []),
            len(self._router_instances),
        )

    async def api_save_upstreams(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        unknown = set(payload) - (
            {"global", "delete_slots"}
            | {f"upstream_{slot}" for slot in range(1, MAX_UPSTREAMS + 1)}
        )
        if unknown:
            return error_response(f"包含不支持的配置项: {sorted(unknown)}", status_code=400)

        # 同一个事务完成前，不允许第二次保存交叉清理 Provider 或写回配置。
        async with self._config_write_lock():
            if (error := self._migration_write_error()) is not None:
                return error
            return await self._save_upstreams(payload)

    async def _save_upstreams(self, payload: dict):
        try:
            candidate = deepcopy(dict(self.config))
            global_update = payload.get("global", {})
            if not isinstance(global_update, dict):
                raise ValueError("global 必须是对象")
            # 四个页面策略项先完整校验，再执行任何配置变更。
            global_update = dict(global_update)
            for key in (
                "request_timeout_seconds", "max_attempts",
                "upstream_retry_count", "retry_interval_seconds",
            ):
                if key in global_update:
                    global_update[key] = self._validate_timing_value(key, global_update[key])
            # 0. 先完整校验删除清单与「复用编号」的外部引用，再改任何配置。
            delete_slots: set[int] = set()
            if "delete_slots" in payload:
                raw_slots = payload["delete_slots"]
                if not isinstance(raw_slots, list):
                    raise ValueError("delete_slots 必须是数组")
                for raw_slot in raw_slots:
                    try:
                        slot = int(raw_slot)
                    except (TypeError, ValueError):
                        raise ValueError(f"delete_slots 含非法编号: {raw_slot}")
                    if slot < 1 or slot > MAX_UPSTREAMS:
                        raise ValueError(
                            f"上游编号必须在 1 到 {MAX_UPSTREAMS} 之间。"
                        )
                    delete_slots.add(slot)

            if delete_slots and isinstance(getattr(self, "router_model", None), dict):
                router_pool.validate_legacy_node_removal(self.router_model, delete_slots)

            # 删除即释放，新增优先复用最小空闲编号。复用前必须确认该编号没有被
            # 其他插件以 multi_api_router:upstream_N（pinned ID）保存，否则旧
            # 引用会静默指向新模型。默认安全：有引用就拒绝，不提供强制复用。
            requested_slots = [
                slot for slot in range(1, MAX_UPSTREAMS + 1)
                if f"upstream_{slot}" in payload
            ]
            # 先在副本上删除、校验全部上游；沿用密钥时也只能读这个副本，
            # 不能把“删除再新增”的条目误当作原条目的密钥继续沿用。
            for slot in delete_slots:
                candidate.pop(f"upstream_{slot}", None)
            for slot in requested_slots:
                key = f"upstream_{slot}"
                candidate[key] = self._coerce_upstream_payload(
                    slot, payload[key], config=candidate,
                )
                if slot not in delete_slots:
                    node = router_pool.find_node(
                        self._ensure_router_model(), f"api_upstream_{slot}"
                    )
                    if node is not None:
                        router_pool.validate_node_system_prompt({}, node, candidate[key])
            reused_slots = sorted(
                slot for slot in requested_slots
                if (slot in delete_slots or not self._slot_configured(
                    self.config.get(f"upstream_{slot}")
                )) and self._slot_configured(candidate[f"upstream_{slot}"])
            )
            references = await self._collect_slot_references() if reused_slots else {}
            if reused_slots and references is None:
                raise ValueError(
                    "外部引用核对不完整（配置目录、宿主配置或会话偏好不可读），"
                    "已拒绝复用编号；请检查数据完整性与权限后重试。"
                )
            references = references or {}
            conflicts = {
                slot: references[slot]
                for slot in reused_slots
                if references.get(slot)
            }
            if conflicts:
                logger.warning(
                    "[MultiApiRouter] 拒绝复用仍被外部引用的槽位 %s；"
                    "引用位置（最多列 3 条）：%s",
                    sorted(conflicts),
                    {
                        slot: locations[:3]
                        for slot, locations in conflicts.items()
                    },
                )
                details = "；".join(
                    f"#{slot}（{', '.join(locations[:3])}"
                    + (" 等" if len(locations) > 3 else "")
                    + "）"
                    for slot, locations in conflicts.items()
                )
                raise ValueError(
                    f"以下编号仍被其他插件引用，已拒绝复用：{details}。"
                    "请先在这些插件里改用其他上游或解除引用；本次保存未生效。"
                )

            # 全部校验完成前只修改副本；错误请求不能污染下一次合法保存。
            if "global" in payload:
                allowed_global = {
                    "enabled", "provider_id", "request_timeout_seconds",
                    "route_timeout_seconds",
                    "max_attempts", "failure_threshold", "cooldown_seconds",
                    "upstream_retry_count", "retry_interval_seconds",
                    "max_concurrency", "max_input_chars", "max_output_tokens",
                    "max_image_bytes", "max_total_image_bytes", "max_image_count",
                    "history_image_compaction_enabled",
                    "health_check_timeout_seconds", "skip_unhealthy_upstreams",
                    "health_skip_ttl_seconds", "fallback_to_main_model",
                    "fallback_provider_id", "standalone_hard_timeout_enabled",
                    "standalone_hard_timeout_seconds",
                }
                unknown_global = set(global_update) - allowed_global
                if unknown_global:
                    raise ValueError(f"global 包含不支持的字段: {sorted(unknown_global)}")
                for key, value in global_update.items():
                    if key == "provider_id":
                        # 整体 ID 已固定：为兼容旧页面缓存保留该字段，但忽略提交值。
                        submitted = str(value or "").strip()
                        if submitted and submitted != PROVIDER_TYPE:
                            logger.warning(
                                "[MultiApiRouter] provider_id 已固定为 %s，忽略提交值 %s",
                                PROVIDER_TYPE,
                                submitted,
                            )
                        candidate["provider_id"] = PROVIDER_TYPE
                    elif key == "enabled":
                        candidate["enabled"] = bool(value)
                    elif key == "history_image_compaction_enabled":
                        candidate[key] = bool(value)
                    elif key == "standalone_hard_timeout_enabled":
                        candidate[key] = bool(value)
                    elif key in self.GLOBAL_INT_FIELDS:
                        candidate[key] = self._coerce_global_int(key, value)
                    elif key in self.GLOBAL_FLOAT_FIELDS:
                        candidate[key] = value
                    # 新增策略项：布尔开关与回退 Provider ID（空字符串表示用默认主模型）。
                    elif key == "skip_unhealthy_upstreams":
                        candidate[key] = bool(value)
                    elif key == "fallback_to_main_model":
                        candidate[key] = bool(value)
                    elif key == "fallback_provider_id":
                        candidate[key] = str(value or "").strip()[:128]
                    else:
                        raise ValueError(f"不支持的全局字段: {key}")
            # 旧 retired_slots 迁移：编号改为删除即释放，不再永久退役。
            # 这里只移除旧字段；仍被外部引用的编号由 _scan_slot_references
            # 动态阻断复用，不会因为字段移除而变得不安全。
            candidate.pop("retired_slots", None)

            await self._commit_upstream_config(candidate, delete_slots)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        except Exception as exc:
            logger.error("[MultiApiRouter] 保存上游配置失败：%s", type(exc).__name__)
            return error_response("保存或生效失败，请查看日志中的回滚结果。", status_code=500)

        return json_response(
            {
                "ok": True,
                "provider_id": self.router.meta().id if self.router else "multi_api_router",
                "runtime_upstream_count": len(self.router.upstreams) if self.router else 0,
            }
        )

    async def _commit_upstream_config(
        self, candidate: dict, delete_slots: set[int],
        *, node_update: tuple[int, dict] | None = None,
    ):
        original = deepcopy(dict(self.config))
        health = deepcopy(self._health_results)
        old_model = deepcopy(self.router_model) if isinstance(
            getattr(self, "router_model", None), dict
        ) else None
        old_migration = deepcopy(getattr(self, "_migration_report", {}))
        old_router = self.router
        binding_checkpoint = self._binding_checkpoint()
        persisted = False
        reloading = False
        try:
            self.config.clear()
            self.config.update(candidate)
            self.config.save_config()
            persisted = True
            for slot in delete_slots:
                self._health_results.pop(slot, None)
            if old_model is not None and delete_slots:
                router_pool.remove_legacy_nodes(self.router_model, delete_slots)
            if node_update is not None:
                slot, updates = node_update
                node = router_pool.find_node(self.router_model, f"api_upstream_{slot}")
                if node is None:
                    node = router_pool.legacy_node(slot, candidate[f"upstream_{slot}"])
                    self.router_model["nodes"].append(node)
                node.update(updates)
            reloading = True
            await self._reload_router()
        except (Exception, asyncio.CancelledError) as exc:
            self.config.clear()
            self.config.update(original)
            self._health_results.clear()
            self._health_results.update(health)
            failures = ["下游绑定"] if isinstance(exc, BindingRollbackError) else []
            if old_model is not None:
                self.router_model = old_model
                self._migration_report = old_migration
                if reloading and bool(getattr(self, "_model_persist_enabled", False)):
                    try:
                        router_pool.save_model(old_model, self._router_model_dir(), backup=False)
                    except Exception:
                        failures.append("路由模型落盘")
            if persisted:
                try:
                    self.config.save_config()
                except Exception:
                    failures.append("配置落盘")
            try:
                await self._rollback_bindings(binding_checkpoint)
            except Exception:
                failures.append("下游绑定")
            if reloading:
                manager = getattr(getattr(self, "context", None), "provider_manager", None)
                try:
                    if manager is not None:
                        # 只恢复 Provider，不重新触发任何自动绑定动作。
                        await self._install_router_providers()
                    else:
                        self.router = old_router
                except Exception:
                    failures.append("Provider")
            logger.warning(
                "[MultiApiRouter] 保存失败，回滚%s。",
                "未完成：" + "、".join(failures) if failures else "完成",
            )
            if isinstance(exc, asyncio.CancelledError):
                raise
            # 生效阶段的 ValueError 也是服务错误，不得伪装成校验阶段的 400。
            raise RuntimeError("上游配置提交失败") from exc

    @filter.command("模型路由状态")
    async def router_status(self, event: AstrMessageEvent):
        if self.router is None:
            yield event.plain_result("多 API 路由 Provider 当前未启用。")
            return
        lines = self.router.status_lines()
        if not self.config.get("enabled", True):
            lines.insert(
                0,
                "父 Provider（整体自动路由）已关闭；"
                "其他插件仍可直接选择 multi_api_router:upstream_N。",
            )
        lines.append("自动绑定：")
        lines.extend(self._binding_messages or ["尚无绑定记录。"])
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("模型路由检测")
    async def check_upstreams_command(self, event: AstrMessageEvent):
        configured_slots = [
            slot
            for slot in self._render_slots()
            if self._upstream_public_data(slot)["configured"]
        ]
        if not configured_slots:
            yield event.plain_result("没有配置完整的模型 API 上游。")
            return
        lines = ["模型 API 上游检测："]
        for slot in configured_slots:
            result = await self._check_upstream_slot(slot)
            upstream = self._upstream_public_data(slot)
            lines.append(
                f"- {upstream['name']} / {upstream['model']}："
                f"{result['status']}，{result['latency_ms']}ms"
                + (
                    f"，HTTP {result['http_status']}"
                    if result.get("http_status")
                    else ""
                )
            )
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("模型路由绑定预览")
    async def binding_preview(self, event: AstrMessageEvent):
        if self.router is None:
            yield event.plain_result("多 API 路由 Provider 当前未启用。")
            return
        if not self.config.get("enabled", True):
            yield event.plain_result(
                "父 Provider（整体自动路由）已关闭，自动绑定已回退；"
                "重新开启后才能再次绑定。"
            )
            return
        if not self.router.upstreams and self.config.get(
            "auto_bind_require_ready_upstream", True
        ):
            yield event.plain_result(
                "尚未配置完整上游；自动绑定会等待，不会影响现有任务。"
            )
            return
        lines = ["自动绑定预览（不会修改配置）："]
        for plugin_name in AUTO_BIND_TARGETS:
            metadata = self._find_plugin_metadata(plugin_name)
            if metadata is not None:
                lines.extend(
                    self._preview_metadata(metadata, self._auto_bind_provider_id())
                )
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("模型路由恢复绑定")
    async def restore_bindings(self, event: AstrMessageEvent):
        async with self._binding_lock:
            messages = await self._restore_auto_bindings()
            self._binding_messages = messages
        yield event.plain_result(
            "\n".join(messages or ["没有需要恢复的自动绑定。"])
        )

    async def terminate(self):
        if self._auto_check_stop is not None:
            self._auto_check_stop.set()
        if self._auto_check_task is not None and not self._auto_check_task.done():
            self._auto_check_task.cancel()
        self._auto_check_task = None
        self._auto_check_stop = None
        if self.router is None:
            return
        provider_manager = self.context.provider_manager
        provider_insts = provider_manager.provider_insts
        # 清理新版 Provider 和兼容实例。总开关关闭时，仅 self.router 持有旧默认入口。
        instances = list(self._router_instances)
        if self.router not in instances:
            instances.append(self.router)
        for inst in instances:
            if inst in provider_insts:
                provider_insts.remove(inst)
            inst_id = inst.meta().id
            if provider_manager.inst_map.get(inst_id) is inst:
                del provider_manager.inst_map[inst_id]
            if getattr(provider_manager, "curr_provider_inst", None) is inst:
                provider_manager.curr_provider_inst = None
            await self._close_router_instance(inst)
        self._router_instances = []
        # 按 id 清理注入的 Provider 条目，避免重载后控制台残留幽灵项。
        public_ids = {str(entry.get("id") or "") for entry in self._public_provider_configs}
        source_ids = {entry.get("provider_source_id") for entry in self._public_provider_configs}
        for item in list(provider_manager.providers_config):
            if not isinstance(item, dict):
                continue
            if (
                item.get("type") == PROVIDER_TYPE
                and str(item.get("id") or "") in public_ids
            ):
                provider_manager.providers_config.remove(item)
        provider_manager.provider_sources_config[:] = [
            item for item in provider_manager.provider_sources_config
            if not isinstance(item, dict) or item.get("type") != PROVIDER_TYPE
            or item.get("id") not in source_ids
        ]
        self._public_provider_configs = []
        self.router = None
