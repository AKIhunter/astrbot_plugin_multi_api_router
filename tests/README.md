# 离线回归测试

## 前端表单

在插件根目录运行，需 Node.js 18 或更新版本，无需安装 npm 依赖：

```sh
node --check views/upstreams/app.js
node --test tests/test_upstream_form.cjs
```

测试使用 Node 内置 VM 执行实际页面脚本，以 DOM 替身检查提交内容，不联网。
覆盖新增 Key、替换 Key、多次编辑快照、取消路由、恢复草稿、掩码沿用、
按需揭示值沿用与替换、显式清空，以及获取模型共用的密钥沿用判定。
这些用例不等同于真实浏览器与真实服务商的端到端验证。

## 弹窗提示的 Chrome 回归

启动 AstrBot 测试预览，预置至少一个公共池 API 和可删除的 `group_2`。需安装
Google Chrome 和 Python 包 `playwright`。登录文件使用预览的 `Username: ` 与
`Password: ` 两行，不要提交。

```sh
python tests/router_pool_feedback_browser.py \
  --url http://127.0.0.1:16385/ --login-file /path/to/test-login.txt
```

测试会在宿主的沙盒 iframe 中点击表单，通过本地模拟模型接口触发成功和失败。
它检查桌面及 390px、320px 下的提示是否命中浏览器最上层、完整显示且不盖住按钮。
保存、测试和删除请求由测试本身拦截，不修改预览数据。可追加 `--screenshots` 指定截图目录。

## Python 回归

使用已安装 AstrBot 及其依赖的 Python 环境，把插件根目录、`tests/` 和
AstrBot 源码目录加入 `PYTHONPATH`，然后运行：

```sh
PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -p 'test_*.py'
```

当前包含错误分类、输入与图片预算、路由功能和保存事务回滚测试。
用例通过替身与临时文件验证逻辑，不调用真实模型；保存失败、文件权限等异常
属于预期模拟，是否通过以 unittest 最终结果为准。

如需与旧版本比较，应使用同一 Python/AstrBot 环境、相同测试入口分别运行，
按失败名称比较新增回归，保留基线已有失败的独立说明。
