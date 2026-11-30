import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const root = path.dirname(fileURLToPath(import.meta.url));
const source = await readFile(
  path.join(root, "..", "views", "upstreams", "health_refresh.js"),
  "utf8",
);
// 用 data URL 导入浏览器 ES 模块，避免 Node 对 .js 扩展名的 CommonJS 判定。
const moduleUrl = `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
const {
  HEALTH_REFRESH_INTERVAL_MS,
  createVisibilityPoller,
  healthView,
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

test("healthView 映射绿/红/灰三态", () => {
  assert.deepEqual(healthView(null), {
    state: "unknown",
    label: "未检测",
    title: "未检测",
  });

  const healthy = healthView({ ok: true, status: "正常", http_status: 200 });
  assert.equal(healthy.state, "healthy");
  assert.equal(healthy.label, "正常");
  assert.match(healthy.title, /HTTP 200/);
  assert.equal((healthy.title.match(/正常/g) || []).length, 1);

  const unknown = healthView({
    ok: false,
    status: "未提供 /models（未判定）",
    http_status: 404,
    disposition: "not_an_error",
  });
  assert.equal(unknown.state, "unknown");
  assert.equal(unknown.label, "未判定");
  assert.match(unknown.title, /HTTP 404/);

  const failed = healthView({
    ok: false,
    status: "请求超时",
    disposition: "rotate_now_report",
  });
  assert.equal(failed.state, "failed");
  assert.equal(failed.label, "失败");
  assert.equal(failed.title, "失败 · 请求超时");
});

test("mergeHealthResults 只更新健康状态，旧 checked_at 不覆盖新结果", () => {
  const upstreams = [
    { slot: 1, name: "keep-a", health: null },
    { slot: 2, name: "keep-b", health: { ok: true, status: "正常", checked_at: 100 } },
    { slot: 3, name: "keep-c", health: { ok: false, status: "旧", checked_at: 50 } },
  ];

  mergeHealthResults(upstreams, [
    { slot: 1, health: { ok: true, status: "正常", checked_at: 10 } },
    { slot: 2, health: { ok: false, status: "过期响应", checked_at: 90 } },
    { slot: 3, health: { ok: true, status: "新", checked_at: 60 } },
  ]);

  assert.equal(upstreams[0].health.status, "正常");
  assert.equal(upstreams[0].name, "keep-a");
  assert.equal(upstreams[1].health.ok, true);
  assert.equal(upstreams[1].health.status, "正常");
  assert.equal(upstreams[2].health.status, "新");

  // 服务端返回空健康时同步回灰色，避免重启后页面保留旧颜色。
  mergeHealthResults(upstreams, [{ slot: 1, health: null }]);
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
