"""Exercise Router feedback inside the AstrBot dashboard's real sandboxed iframe."""

import argparse
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import expect, sync_playwright


PLUGIN = "astrbot_plugin_multi_api_router"


class ModelsFixture(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/ok/v1/models":
            self.send_json(200, {
                "object": "list",
                "data": [{"id": model, "object": "model"} for model in ("fixture-a", "fixture-b")],
            })
        else:
            self.send_json(401, {"error": {"message": "Invalid fixture key"}})

    def send_json(self, status, data):
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


def modal_feedback(dialog, message, *, error=False):
    feedback = dialog.locator(".dialog-toast")
    expect(feedback).to_have_text(message)
    expect(feedback).to_be_visible()
    assert ("error" in (feedback.get_attribute("class") or "").split()) == error
    geometry = feedback.evaluate("""toast => {
        const modal = toast.closest('dialog');
        const area = toast.getBoundingClientRect();
        const footer = modal.querySelector('.dialog-actions');
        const actions = footer.getBoundingClientRect();
        const text = document.createRange();
        text.selectNodeContents(toast);
        const textArea = text.getBoundingClientRect();
        const aboveBackdrop = [0.2, 0.5, 0.8].every(x =>
            toast.contains(document.elementFromPoint(area.x + area.width * x,
                                                     area.y + area.height / 2)));
        return {
            width: innerWidth,
            modal: modal.matches(':modal'),
            hit: aboveBackdrop,
            uncut: area.left >= 0 && area.right <= innerWidth && area.top >= 0
                && area.bottom <= innerHeight && textArea.left >= area.left
                && textArea.right <= area.right && textArea.top >= area.top
                && textArea.bottom <= area.bottom,
            outsideScrollBody: !toast.closest('.dialog-body'),
            clearOfButtons: area.bottom <= actions.top + 1
                && actions.bottom <= innerHeight
                && [...footer.querySelectorAll('button:not([hidden])')].every(button => {
                    const r = button.getBoundingClientRect();
                    return button.contains(document.elementFromPoint(r.x + r.width / 2,
                                                                      r.y + r.height / 2));
                }),
        };
    }""")
    assert all(value for key, value in geometry.items() if key != "width"), geometry
    return geometry


def send_error(route, message):
    route.fulfill(status=400, json={"status": "error", "message": message})


def check_actions(page, frame, open_node):
    dialog = open_node()
    expect(dialog.locator(".dialog-toast")).to_have_text("")
    frame.locator("#node-base-url").fill("http://127.0.0.1:1/v1")
    frame.locator("#node-api-key").fill("fixture-key")
    frame.locator("#node-model").fill("fixture-a")

    page.route("**/pool/node/save", lambda route: send_error(route, "测试：API 保存失败"))
    frame.locator("#node-save").click()
    modal_feedback(dialog, "测试：API 保存失败", error=True)
    page.unroute("**/pool/node/save")
    page.route("**/pool/node/save", lambda route: route.fulfill(json={"status": "ok", "data": {}}))
    frame.locator("#node-save").click()
    expect(dialog).to_be_hidden()
    expect(frame.locator("#toast")).to_have_text("API 已加入公共池；未自动加入任何组")
    expect(frame.locator("#save-bar")).to_be_visible()

    frame.locator("#public-list [data-node-id=api_upstream_2] [data-action=edit]").click()
    key = frame.locator("#node-api-key")
    masked = key.input_value()
    assert "****" in masked
    key_toggle = frame.locator("#node-key-toggle")
    page.route("**/pool/node/reveal", lambda route: route.fulfill(json={"api_key": "fixture-revealed-key"}))
    key_toggle.click()
    expect(key).to_have_attribute("type", "text")
    expect(key).to_have_value("fixture-revealed-key")
    key_toggle.click()
    expect(key).to_have_attribute("type", "password")
    expect(key).to_have_value(masked)
    key_toggle.click()
    expect(key).to_have_value("fixture-revealed-key")
    frame.locator("#node-thinking").check()
    with page.expect_request("**/pool/node/save") as saved:
        frame.locator("#node-save").click()
    assert saved.value.post_data_json["api_key"] == masked
    assert saved.value.post_data_json["enable_thinking"] is True
    expect(dialog).to_be_hidden()
    expect(key).to_have_value("")

    frame.locator("#public-list [data-node-id=api_upstream_2] [data-action=edit]").click()
    key.fill("fixture-new-key")
    with page.expect_request("**/pool/node/save") as replaced:
        frame.locator("#node-save").click()
    assert replaced.value.post_data_json["api_key"] == "fixture-new-key"
    expect(dialog).to_be_hidden()

    frame.locator("#public-list [data-node-id=api_upstream_2] [data-action=edit]").click()
    frame.locator("#node-delete").click()
    confirm = frame.locator("#confirm-dialog")
    expect(confirm.locator("#confirm-message")).to_contain_text("从公共池")
    confirm.get_by_role("button", name="取消", exact=True).click()
    expect(confirm).to_be_hidden()
    expect(dialog).to_be_visible()
    page.route("**/pool/node/delete", lambda route: send_error(route, "此 API 仍被其他插件使用"))
    frame.locator("#node-delete").click()
    with page.expect_request("**/pool/node/delete") as deleted:
        confirm.get_by_role("button", name="确认删除").click()
    assert deleted.value.post_data_json == {"id": "api_upstream_2"}
    modal_feedback(dialog, "此 API 仍被其他插件使用", error=True)
    page.unroute("**/pool/node/delete")
    # Mock the server response after deletion to ensure the editor closes and the list updates.
    verdict = page.request.get(page.url.split("#", 1)[0] + f"api/plug/{PLUGIN}/pool").json()
    verdict["nodes"] = [node for node in verdict["nodes"] if node["id"] != "api_upstream_2"]
    page.route("**/pool/node/delete", lambda route: route.fulfill(json=verdict))
    frame.locator("#node-delete").click()
    confirm.get_by_role("button", name="确认删除").click()
    expect(dialog).to_be_hidden()
    expect(frame.locator("#public-list > [data-node-id=api_upstream_2]")).to_have_count(0)
    expect(frame.locator("#toast")).to_have_text("API 已删除")
    frame.locator("#refresh-button").click()
    expect(frame.locator("#public-list > [data-node-id=api_upstream_2]")).to_have_count(1)

    pending = []
    page.route("**/pool/node/test", lambda route: pending.append(route))

    def start_test():
        with page.expect_request("**/pool/node/test"):
            frame.locator("#public-list [data-action=test]").first.click()
        expect(frame.locator("#toast")).to_contain_text("正在测试")

    start_test()
    dialog = open_node()
    pending.pop().fulfill(json={"status": "ok", "data": {"result": {"ok": True, "latency_ms": 7}}})
    modal_feedback(dialog, re.compile("^测试通过："))
    frame.locator("#node-cancel").click()
    expect(dialog).to_be_hidden()
    start_test()
    send_error(pending.pop(), "测试：单 API 请求失败")
    expect(frame.locator("#toast")).to_have_text("测试：单 API 请求失败")

    start_test()
    frame.locator("#tab-groups").click()
    frame.locator("#group-list [data-group-id=group_2] [data-action=edit]").click()
    group = frame.locator("#group-dialog")
    page.route("**/pool/group/save", lambda route: send_error(route, "测试：路由组保存失败"))
    frame.locator("#group-save").click()
    modal_feedback(group, "测试：路由组保存失败", error=True)
    page.route("**/pool/group/delete", lambda route: send_error(route, "测试：删除失败"))
    frame.locator("#group-delete").click()
    confirm = frame.locator("#confirm-dialog")
    expect(confirm).to_be_visible()
    send_error(pending.pop(), "测试：确认删除期间收到 API 测试结果")
    modal_feedback(confirm, "测试：确认删除期间收到 API 测试结果", error=True)
    confirm.get_by_role("button", name="取消", exact=True).click()
    expect(confirm).to_be_hidden()
    expect(group).to_be_visible()
    frame.locator("#group-delete").click()
    confirm.get_by_role("button", name="确认删除").click()
    expect(confirm).to_be_hidden()
    modal_feedback(group, "测试：删除失败", error=True)
    frame.locator("#group-cancel").click()
    expect(group).to_be_hidden()
    print("Save, API test, confirmation and failure feedback verified without mutating preview data")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:16385/")
    parser.add_argument("--login-file", type=Path, required=True)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    login = dict(
        line.split(": ", 1) for line in args.login_file.read_text().splitlines()
        if line.startswith(("Username: ", "Password: "))
    )
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelsFixture) as server, sync_playwright() as pw:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            root = args.url.rstrip("/") + "/"
            browser = pw.chromium.launch(channel="chrome", headless=True)
            page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
            page.set_default_timeout(7000)
            page.clock.install()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(root, wait_until="domcontentloaded")
            page.locator("input[type=text]").fill(login["Username"])
            page.locator("input[type=password]").fill(login["Password"])
            page.get_by_role("button", name="登录", exact=True).click()
            page.wait_for_url(lambda url: "#/auth/login" not in url)
            plugin_page = root + f"#/plugin-view/{PLUGIN}/router_pool"
            page.goto(plugin_page, wait_until="domcontentloaded")
            notice = page.get_by_role("dialog").filter(has_text="首次提示")
            iframe = page.locator("iframe.plugin-view-frame")
            frame = iframe.content_frame
            expect(frame.locator("#subtitle")).to_contain_text("个 API")
            try:
                notice.wait_for(state="visible", timeout=4500)
            except PlaywrightTimeoutError:
                pass
            else:
                notice.get_by_role("button", name="关闭", exact=True).click()
                expect(notice).to_be_hidden()
            sandbox = iframe.get_attribute("sandbox")
            assert sandbox is not None and "allow-same-origin" not in sandbox.split(), sandbox
            nav = page.locator(f'a[href="#/plugin-view/{PLUGIN}/router_pool"]')
            expect(nav).to_contain_text("多 API 模型路由")
            expect(page.locator(f'a[href="#/plugin-view/{PLUGIN}/upstreams"]')).to_have_count(0)
            expect(frame.get_by_role("heading", name="多 API 模型路由")).to_be_visible()
            expect(frame.get_by_role("button", name="旧版上游配置")).to_have_count(0)
            plugins = page.request.get(root + f"api/v1/plugins?name={PLUGIN}").json()["data"]
            detail, = plugins
            assert detail["pages"] == ["router_pool"], detail.get("pages")
            assert detail["views"][0]["title"] == detail["display_name"] == "多 API 模型路由"
            old_view = page.request.get(root + f"api/v1/plugins/{PLUGIN}/views/upstreams").json()
            assert old_view.get("status") == "error", old_view.get("status")
            if args.screenshots:
                page.screenshot(path=args.screenshots / "unified-sidebar.png")

            def capture(name):
                if args.screenshots:
                    iframe.screenshot(path=args.screenshots / f"{name}.png")

            capture("unified-console")
            page.route("**/pool/health", lambda route: route.fulfill(json={
                "health": {"api_upstream_2": {"ok": True, "latency_ms": 7, "checked_at": 4_000_000_000}},
            }))
            page.clock.fast_forward(30_000)
            expect(frame.locator("#public-list > [data-node-id=api_upstream_2] .health-line")).to_contain_text("正常 · 7ms")
            page.unroute("**/pool/health")

            def open_node():
                frame.locator("#new-node-button").click()
                return frame.locator("#node-dialog")

            def model_lookup(ok):
                path = "ok" if ok else "unauthorized"
                frame.locator("#node-base-url").fill(f"http://127.0.0.1:{server.server_port}/{path}/v1")
                frame.locator("#node-api-key").fill("fixture-key")
                frame.locator("#node-fetch-models").click()
                model_options = frame.locator("#node-model-options")
                if ok:
                    expect(model_options).to_be_visible()
                    expect(model_options.locator("option")).to_have_count(3)
                    return "已获取 2 个模型"
                message = "认证失败，请检查 API Key 或模型列表权限"
                expect(frame.locator("#node-model-hint")).to_have_text(message)
                expect(model_options).to_be_hidden()
                return message

            desktop = page
            for width, height in ((1440, 900), (390, 740), (320, 640)):
                if width <= 390:
                    # A separate tab gives the sandboxed frame a fresh viewport.
                    page = desktop.context.new_page()
                    page.set_default_timeout(7000)
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.set_viewport_size({"width": 1440, "height": height})
                    page.goto(plugin_page, wait_until="domcontentloaded")
                    iframe = page.locator("iframe.plugin-view-frame")
                    frame = iframe.content_frame
                    iframe.evaluate("(e, width) => { e.style.width = `${width}px`; }", width)
                    expect(frame.locator("#subtitle")).to_contain_text("个 API")
                dialog = open_node()
                for ok in (True, False):
                    message = model_lookup(ok)
                    if width <= 390:
                        selector = "#node-model-options" if ok else "#node-model-hint"
                        frame.locator(selector).scroll_into_view_if_needed()
                    result = modal_feedback(dialog, message, error=not ok)
                    if width <= 390:
                        assert result["width"] == width, result
                        bounds = iframe.bounding_box()
                        assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= page.viewport_size["width"], bounds
                    expect(frame.locator("#toast")).to_be_hidden()
                    capture(f"{width}-model-{'success' if ok else 'failure'}")
                cancel = frame.locator("#node-cancel")
                if width <= 390:
                    cancel.press("Enter")
                else:
                    cancel.click()
                expect(dialog).to_be_hidden()
                print(f"{width}px: visible model success and failure above the backdrop and buttons")
                if width <= 390:
                    page.close()
                else:
                    check_actions(page, frame, open_node)

            assert not errors, errors
        finally:
            server.shutdown()


if __name__ == "__main__":
    main()
