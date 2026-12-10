// 公共池健康结果与可见性轮询。
// 单独成模块，便于在 Node 里直接测试，不依赖整页 DOM。

export const HEALTH_REFRESH_INTERVAL_MS = 30_000;

export function mergeHealthResults(nodes, incoming = {}) {
  const changed = new Map();
  for (const node of nodes) {
    if (!Object.hasOwn(incoming, node.id)) continue;
    const next = incoming[node.id];
    if (!node.health && !next) continue;
    if (node.health && next) {
      if ((next.checked_at || 0) < (node.health.checked_at || 0)) continue;
      if (JSON.stringify(next) === JSON.stringify(node.health)) continue;
    }
    node.health = next;
    changed.set(node.id, node);
  }
  return changed;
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
