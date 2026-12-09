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
