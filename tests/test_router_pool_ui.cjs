// Run with node --test tests/test_router_pool_ui.cjs; no browser or network.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(
  path.join(__dirname, "../views/router_pool/app.js"),
  "utf8",
);
const boot = source.match(
  /function readLocalViewPreference\(\)[\s\S]*?let membershipSaving = false;/,
);
assert.ok(boot, "router pool boot snippet must exist");

function bootState(localStorage) {
  const context = vm.createContext({ localStorage });
  vm.runInContext(
    `${boot[0]}\nresult = { publicView, viewPreferenceReady };`,
    context,
  );
  return context.result;
}

test("sandboxed iframe without localStorage still boots in card view", () => {
  const blocked = {
    getItem() {
      throw new Error("SecurityError: sandboxed");
    },
    setItem() {
      throw new Error("SecurityError: sandboxed");
    },
  };
  const result = bootState(blocked);
  assert.equal(result.publicView, "cards");
  assert.equal(result.viewPreferenceReady, false);
});

test("local preference is applied when storage is available", () => {
  const result = bootState({
    getItem() {
      return "list";
    },
    setItem() {},
  });
  assert.equal(result.publicView, "list");
  assert.equal(result.viewPreferenceReady, true);
});

const healthSource = source.match(
  /function healthInfo\(node\)[\s\S]*?(?=\nfunction healthBadgeHtml)/,
);
assert.ok(healthSource, "router pool health helper must exist");

function healthState(health) {
  const context = vm.createContext({});
  vm.runInContext(`${healthSource[0]}\nresult = healthInfo(${JSON.stringify({ health })});`, context);
  return context.result;
}

test("shared health helper renders unknown, green and red states", () => {
  assert.equal(healthState(null).state, "unknown");
  assert.equal(healthState({ ok: true, latency_ms: 12 }).state, "ok");
  const httpError = healthState({ ok: false, status: "服务端异常", http_status: 503 });
  assert.equal(httpError.state, "error");
  assert.equal(httpError.detail, "HTTP 503");
  const timeout = healthState({ ok: false, status: "请求超时", http_status: null });
  assert.equal(timeout.detail, "请求超时");
  const empty = healthState({ ok: false, status: "响应为空", http_status: 200 });
  assert.equal(empty.detail, "响应为空");
  assert.equal(healthState({ ok: false, disposition: "not_an_error" }).label, "未判定");
});

test("API cards use alias/model/base URL hierarchy", () => {
  const card = source.match(/function nodeCardHtml\(node\)[\s\S]*?\n}\n\nfunction nodeRowHtml/);
  assert.ok(card, "node card renderer must exist");
  assert.match(card[0], /card-model/);
  assert.match(card[0], /card-base-url/);
  assert.doesNotMatch(card[0], /provider-line/);
});

const html = fs.readFileSync(
  path.join(__dirname, "../views/router_pool/index.html"),
  "utf8",
);

test("node reasoning effort selector defaults to empty with Chinese low/medium/high options", () => {
  const select = html.match(/<select id="node-reasoning"[\s\S]*?<\/select>/);
  assert.ok(select, "node reasoning select must exist");
  assert.match(select[0], /<option value="">[^<]*<\/option>/);
  assert.match(select[0], /<option value="low">低<\/option>/);
  assert.match(select[0], /<option value="medium">中<\/option>/);
  assert.match(select[0], /<option value="high">高<\/option>/);
});

test("node form echoes and submits reasoning_effort only for chat-compatible APIs", () => {
  const reset = source.match(/function resetNodeForm\(node = null\)[\s\S]*?\n}/);
  assert.ok(reset, "node reset helper must exist");
  assert.match(reset[0], /\$\("#node-reasoning"\)\.value = node \? node\.reasoning_effort \|\| "" : ""/);
  const save = source.match(/async function saveNode\(event\)[\s\S]*?\n}/);
  assert.ok(save, "node save helper must exist");
  assert.match(save[0], /if \(CHAT_COMPATIBLE_TYPES\.has\(apiType\)\) \{[\s\S]*payload\.reasoning_effort = \$\("#node-reasoning"\)\.value/);
});
