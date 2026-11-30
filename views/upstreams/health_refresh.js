// 健康状态展示与可见性轮询。
// 单独成模块，便于在 Node 里直接测试，不依赖整页 DOM。

export const HEALTH_REFRESH_INTERVAL_MS = 30_000;

function titleWithLabel(label, detail) {
  if (!detail) return label;
  return detail.includes(label) ? detail : `${label} · ${detail}`;
}

export function healthView(health) {
  if (!health) {
    return { state: "unknown", label: "未检测", title: "未检测" };
  }
  const detail = [health.status, health.http_status ? `HTTP ${health.http_status}` : ""]
    .filter(Boolean)
    .join(" · ");
  if (health.ok) {
    return { state: "healthy", label: "正常", title: titleWithLabel("正常", detail) };
  }
  if (health.disposition === "not_an_error") {
    return { state: "unknown", label: "未判定", title: titleWithLabel("未判定", detail) };
  }
  return { state: "failed", label: "失败", title: titleWithLabel("失败", detail) };
}

export function mergeHealthResults(upstreams, incoming) {
  const incomingBySlot = new Map(
    (incoming || []).map((item) => [Number(item.slot), item]),
  );
  upstreams.forEach((item) => {
    const next = incomingBySlot.get(Number(item.slot));
    if (!next) return;
    if (!next.health) {
      // 服务端已经没有该槽位的检测结果（例如重启/重载），页面同步回灰色。
      item.health = null;
      return;
    }
    const current = item.health;
    // checked_at 旧的响应不能把手动检测刚写入的新结果顶掉。
    if (!current || (next.health.checked_at || 0) >= (current.checked_at || 0)) {
      item.health = next.health;
    }
  });
  return upstreams;
}

export function createVisibilityPoller({
  documentRef = globalThis.document,
  refresh,
  intervalMs = HEALTH_REFRESH_INTERVAL_MS,
  setIntervalFn = globalThis.setInterval,
  clearIntervalFn = globalThis.clearInterval,
  onError = null,
} = {}) {
  if (!documentRef) throw new Error("documentRef is required");
  if (typeof refresh !== "function") throw new Error("refresh must be a function");

  let timer = null;
  let inFlight = false;

  const isVisible = () => documentRef.visibilityState === "visible";

  function stop() {
    if (timer !== null) {
      clearIntervalFn(timer);
      timer = null;
    }
  }

  async function tick() {
    if (!isVisible() || inFlight) return;
    inFlight = true;
    try {
      await refresh();
    } catch (error) {
      if (typeof onError === "function") onError(error);
    } finally {
      inFlight = false;
    }
  }

  function start() {
    stop();
    if (!isVisible()) return;
    timer = setIntervalFn(tick, intervalMs);
  }

  function onVisibilityChange() {
    if (isVisible()) {
      start();
      return tick();
    }
    stop();
  }

  return {
    start,
    stop,
    tick,
    onVisibilityChange,
    isVisible,
    get timer() {
      return timer;
    },
    get inFlight() {
      return inFlight;
    },
  };
}
