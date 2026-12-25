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

async function nodeFormHarness(nodes = [], saveResult = () => Promise.resolve()) {
  const elements = new Map();
  const reads = [];
  const saves = [];
  function element(selector) {
    if (!elements.has(selector)) {
      const listeners = {};
      const attributes = {};
      elements.set(selector, {
        value: "",
        checked: false,
        classList: { toggle() {}, remove() {} },
        setAttribute(name, value) { attributes[name] = value; },
        getAttribute(name) { return attributes[name]; },
        addEventListener(type, cb) { (listeners[type] ||= []).push(cb); },
        dispatch(type, event = {}) { return Promise.all((listeners[type] || []).map((cb) => cb(event))); },
        querySelector(child) { return element(`${selector} ${child}`); },
        contains(child) { return child === this.querySelector(".dialog-toast"); },
        showModal() { this.open = true; },
        close() { this.open = false; this.dispatch("close"); },
        focus() { this.focused = true; },
      });
    }
    return elements.get(selector);
  }
  const bridge = {
    apiGet(endpoint, params) {
      if (endpoint === "pool") return Promise.resolve({ nodes, groups: [], stats: {}, hard_cap: {} });
      assert.equal(endpoint, "pool/node/prompt");
      return new Promise((resolve, reject) => {
        reads.push({ id: params.id, resolve, reject });
      });
    },
    apiPost(endpoint, payload) {
      assert.equal(endpoint, "pool/node/save");
      saves.push(payload);
      return saveResult();
    },
  };
  await vm.runInNewContext(source.replace(/^import [^\n]+\n/, ""), {
    window: { AstrBotPluginView: bridge },
    document: { querySelector: element, querySelectorAll: () => [], addEventListener() {} },
    createVisibilityPoller: () => ({ start() {} }),
    setTimeout() {},
    clearTimeout() {},
  });
  return {
    element,
    reads,
    saves,
    create: () => element("#new-node-button").dispatch("click"),
    edit: (id) => element("#public-list").dispatch("click", {
      target: { closest: (selector) => ({
        dataset: selector === "[data-action]" ? { action: "edit" } : { nodeId: id },
      }) },
    }),
    close: () => element("#node-cancel").dispatch("click"),
    submit: () => element("#node-form").dispatch("submit", { preventDefault() {} }),
    changeType: (type) => {
      const select = element("#node-api-type");
      select.value = type;
      return select.dispatch("change");
    },
    input: (text) => {
      const prompt = element("#node-prompt");
      prompt.value = text;
      return prompt.dispatch("input");
    },
  };
}

const settled = () => new Promise(setImmediate);
const savedPrompt = (system_prompt, system_prompt_enabled = true) => ({
  system_prompt,
  system_prompt_enabled,
});
const chatNode = (id) => ({ id, api_type: "chat", capabilities: ["text"] });

test("new prompt editor has native labels and saves a multiline draft while off", async () => {
  assert.match(html, /<input type="checkbox" id="node-prompt-enabled" disabled\s*\/>/);
  assert.match(html, /<label for="node-prompt">[^<]+<\/label>/);
  assert.match(html, /<textarea id="node-prompt"[^>]+aria-describedby="node-prompt-hint node-prompt-count node-prompt-status">/);
  assert.doesNotMatch(html.match(/<textarea id="node-prompt"[^>]+>/)[0], /\bmaxlength\b/);

  const ui = await nodeFormHarness();
  await ui.create();
  assert.equal(ui.element("#node-prompt-field").hidden, false);
  assert.equal(ui.element("#node-prompt-enabled").checked, false);
  assert.equal(ui.element("#node-prompt").disabled, false);
  assert.equal(ui.reads.length, 0);
  await ui.input("first line\nsecond line");
  await ui.submit();
  assert.equal(ui.saves[0].system_prompt_enabled, false);
  assert.equal(ui.saves[0].system_prompt, "first line\nsecond line");
});

test("prompt length counts astral code points and rejects only over the limit", async () => {
  const ui = await nodeFormHarness();
  const text = "\u{1F600}".repeat(20_000);
  await ui.create();
  ui.element("#node-prompt-enabled").checked = true;
  await ui.input(`${text}x`);
  assert.match(ui.element("#node-prompt-count").textContent, /20,001 \/ 20,000/);
  await ui.submit();
  assert.equal(ui.saves.length, 0);
  assert.equal(ui.element("#node-prompt").focused, true);
  assert.equal(ui.element("#node-prompt").getAttribute("aria-invalid"), "true");

  await ui.input(text);
  assert.equal(ui.element("#node-prompt").getAttribute("aria-invalid"), "false");
  await ui.submit();
  assert.equal(ui.saves[0].system_prompt, text);
  assert.equal(ui.saves[0].system_prompt_enabled, true);
});

test("existing enabled prompt loads as literal text and saving blank disables injection", async () => {
  const id = "node +&/%";
  const text = "<img src=x onerror=alert(1)>\nsecond line";
  const ui = await nodeFormHarness([{ ...chatNode(id), system_prompt_enabled: true }]);
  await ui.edit(id);
  assert.equal(ui.reads[0].id, id);
  ui.reads[0].resolve(savedPrompt(text));
  await settled();
  assert.equal(ui.element("#node-prompt").value, text);
  assert.equal(ui.element("#node-prompt").innerHTML, undefined);
  assert.equal(ui.element("#node-prompt-enabled").checked, true);
  await ui.input(" \n\t");
  await ui.submit();
  assert.equal(ui.saves[0].id, id);
  assert.equal(ui.saves[0].system_prompt_enabled, false);
  assert.equal(ui.saves[0].system_prompt, " \n\t");
  assert.equal(ui.element("#node-prompt").value, "");
});

test("type changes during a read or after editing keep the draft and turn injection off", async () => {
  const ui = await nodeFormHarness([chatNode("a"), { id: "b", api_type: "rerank" }]);
  await ui.edit("a");
  await ui.changeType("embedding");
  assert.equal(ui.element("#node-prompt-field").hidden, true);
  assert.equal(ui.element("#node-prompt").disabled, true);
  await ui.changeType("image_to_text");
  assert.equal(ui.reads.length, 1);
  ui.reads[0].resolve(savedPrompt("draft from a"));
  await settled();
  assert.equal(ui.element("#node-prompt").value, "draft from a");
  assert.equal(ui.element("#node-prompt-enabled").checked, false);

  ui.element("#node-prompt-enabled").checked = true;
  await ui.input("updated draft");
  await ui.changeType("tts");
  await ui.submit();
  assert.equal(ui.saves[0].api_type, "tts");
  assert.equal(ui.saves[0].system_prompt_enabled, false);
  assert.equal(ui.saves[0].system_prompt, "updated draft");

  await ui.edit("b");
  assert.equal(ui.element("#node-prompt-field").hidden, true);
  assert.equal(ui.reads.length, 1);
  await ui.changeType("multimodal");
  ui.reads[1].resolve(savedPrompt("draft from b", false));
  await settled();
  assert.equal(ui.element("#node-prompt").value, "draft from b");
  assert.equal(ui.element("#node-prompt-enabled").checked, false);
});

test("out-of-order reads cannot write into another editor or a new draft", async () => {
  const ui = await nodeFormHarness([chatNode("a"), chatNode("b")]);
  await ui.edit("a");
  await ui.close();
  await ui.edit("b");
  assert.equal(ui.element("#node-prompt").value, "");
  assert.equal(ui.element("#node-prompt").disabled, true);
  ui.reads[1].resolve(savedPrompt("saved b"));
  ui.reads[0].resolve(savedPrompt("stale a"));
  await settled();
  assert.equal(ui.element("#node-prompt").value, "saved b");

  await ui.close();
  await ui.edit("a");
  await ui.close();
  await ui.create();
  await ui.input("new draft");
  ui.reads[2].reject(new Error("late failure from a"));
  await settled();
  assert.equal(ui.element("#node-prompt").value, "new draft");
  assert.equal(ui.element("#node-prompt").disabled, false);
  assert.equal(ui.element("#node-prompt-status").textContent, "");
});

test("pending, failed and malformed reads omit both fields when saving other settings", async () => {
  const ui = await nodeFormHarness([chatNode("a")]);
  await ui.edit("a");
  assert.match(ui.element("#node-prompt-status").textContent, /正在读取/);
  await ui.submit();
  ui.reads[0].resolve(savedPrompt("late read after save"));
  await settled();
  assert.equal(ui.element("#node-prompt").value, "");

  for (const fail of [
    (read) => read.reject(new Error("request failed")),
    (read) => read.resolve({ system_prompt_enabled: false }),
  ]) {
    await ui.edit("a");
    fail(ui.reads.at(-1));
    await settled();
    assert.equal(ui.element("#node-prompt-enabled").disabled, true);
    assert.equal(ui.element("#node-prompt").disabled, true);
    assert.match(ui.element("#node-prompt-status").textContent, /不会覆盖提示词/);
    await ui.submit();
  }
  assert.equal(ui.saves.length, 3);
  for (const payload of ui.saves) {
    assert.equal(payload.id, "a");
    assert.equal(Object.hasOwn(payload, "system_prompt"), false);
    assert.equal(Object.hasOwn(payload, "system_prompt_enabled"), false);
  }
});

test("a read finishing during a save cannot unlock the prompt until the save fails", async () => {
  let rejectSave;
  const ui = await nodeFormHarness([chatNode("a")], () => new Promise((resolve, reject) => {
    rejectSave = reject;
  }));
  await ui.edit("a");
  const submitted = ui.submit();
  ui.reads[0].resolve(savedPrompt("saved draft", false));
  await settled();
  assert.equal(ui.element("#node-prompt").value, "saved draft");
  assert.equal(ui.element("#node-prompt").disabled, true);
  assert.equal(Object.hasOwn(ui.saves[0], "system_prompt"), false);
  await ui.submit();
  assert.equal(ui.saves.length, 1);

  rejectSave(new Error("save failed"));
  await submitted;
  assert.equal(ui.element("#node-prompt").disabled, false);
  assert.equal(ui.element("#node-prompt").value, "saved draft");
});
