import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const root = path.dirname(fileURLToPath(import.meta.url));
const source = await readFile(
  path.join(root, "..", "views", "router_pool", "health_refresh.js"),
  "utf8",
);
// 用 data URL 导入浏览器 ES 模块，避免 Node 对 .js 扩展名的 CommonJS 判定。
const moduleUrl = `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
const {
  HEALTH_REFRESH_INTERVAL_MS,
  createVisibilityPoller,
  mergeHealthResults,
} = await import(moduleUrl);

function fakeTimers() {
  let nextId = 1;
  const intervals = new Map();
  const cleared = [];
  return {
    intervals,
    cleared,
    setIntervalFn(fn, ms) {
      const id = nextId++;
      intervals.set(id, { fn, ms });
      return id;
    },
    clearIntervalFn(id) {
      cleared.push(id);
      intervals.delete(id);
    },
  };
}

test("默认轮询间隔为 30 秒", () => {
  assert.equal(HEALTH_REFRESH_INTERVAL_MS, 30_000);
});

test("mergeHealthResults 只更新健康状态，旧 checked_at 不覆盖新结果", () => {
  const upstreams = [
    { id: "api_upstream_1", name: "keep-a", health: null },
    { id: "api_upstream_2", name: "keep-b", health: { ok: true, status: "正常", checked_at: 100 } },
    { id: "api_upstream_3", name: "keep-c", health: { ok: false, status: "旧", checked_at: 50 } },
  ];

  const changed = mergeHealthResults(upstreams, {
    api_upstream_1: { ok: true, status: "正常", checked_at: 10 },
    api_upstream_2: { ok: false, status: "过期响应", checked_at: 90 },
    api_upstream_3: { ok: true, status: "新", checked_at: 60 },
  });
  assert.deepEqual([...changed.keys()], ["api_upstream_1", "api_upstream_3"]);

  assert.equal(upstreams[0].health.status, "正常");
  assert.equal(upstreams[0].name, "keep-a");
  assert.equal(upstreams[1].health.ok, true);
  assert.equal(upstreams[1].health.status, "正常");
  assert.equal(upstreams[2].health.status, "新");

  // 后端时间戳精度为秒；同一秒内的另一条结果也要生效。
  const sameSecond = mergeHealthResults(upstreams, {
    api_upstream_3: { ok: false, status: "同秒新结果", checked_at: 60 },
  });
  assert.equal(sameSecond.get("api_upstream_3").health.status, "同秒新结果");

  // 服务端返回空健康时同步回灰色，避免重启后页面保留旧颜色。
  mergeHealthResults(upstreams, { api_upstream_1: null });
  assert.equal(upstreams[0].health, null);
});

test("隐藏时 start 不建立定时器，可见时立即刷新并启动", async () => {
  const timers = fakeTimers();
  const documentRef = { visibilityState: "hidden" };
  let calls = 0;
  const poller = createVisibilityPoller({
    documentRef,
    refresh: async () => {
      calls += 1;
    },
    ...timers,
  });

  poller.start();
  assert.equal(timers.intervals.size, 0);
  assert.equal(calls, 0);

  documentRef.visibilityState = "visible";
  await poller.onVisibilityChange();
  assert.equal(calls, 1);
  assert.equal(timers.intervals.size, 1);
  const timer = [...timers.intervals.values()][0];
  assert.equal(timer.ms, HEALTH_REFRESH_INTERVAL_MS);

  await timer.fn();
  assert.equal(calls, 2);
});

test("切到后台会停表，且 tick 不再刷新", async () => {
  const timers = fakeTimers();
  const documentRef = { visibilityState: "visible" };
  let calls = 0;
  const poller = createVisibilityPoller({
    documentRef,
    refresh: async () => {
      calls += 1;
    },
    ...timers,
  });

  poller.start();
  assert.equal(timers.intervals.size, 1);

  documentRef.visibilityState = "hidden";
  poller.onVisibilityChange();
  assert.equal(timers.intervals.size, 0);
  assert.equal(timers.cleared.length, 1);

  await poller.tick();
  assert.equal(calls, 0);
});

test("刷新未完成时不会并发叠加", async () => {
  let release;
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  let calls = 0;
  const poller = createVisibilityPoller({
    documentRef: { visibilityState: "visible" },
    refresh: async () => {
      calls += 1;
      await gate;
    },
    ...fakeTimers(),
  });

  const first = poller.tick();
  const second = poller.tick();
  assert.equal(calls, 1);
  assert.equal(poller.inFlight, true);

  release();
  await Promise.all([first, second]);
  assert.equal(calls, 1);
  assert.equal(poller.inFlight, false);
});

test("刷新失败会回调 onError 且释放 inFlight", async () => {
  const error = new Error("network down");
  let received = null;
  const poller = createVisibilityPoller({
    documentRef: { visibilityState: "visible" },
    refresh: async () => {
      throw error;
    },
    onError: (value) => {
      received = value;
    },
    ...fakeTimers(),
  });

  await poller.tick();
  assert.equal(received, error);
  assert.equal(poller.inFlight, false);
});
