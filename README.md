<div align="center">

![多 API 模型路由](.github/img/Banner.png)

# 多 API 模型路由

[![AstrBot](https://img.shields.io/badge/AstrBot-4.29%2B-50bda3)](https://github.com/AstrBotDevs/AstrBot)
![Version](https://img.shields.io/badge/Version-1.4.0-e9b949)
[![Stars](https://img.shields.io/github/stars/AKIhunter/astrbot_plugin_multi_api_router?style=flat&color=e9b949)](https://github.com/AKIhunter/astrbot_plugin_multi_api_router/stargazers)

</div>

在一个页面管理多个 OpenAI 兼容 API。想按优先级切换模型、按时段选模型，或让其他插件直接调用某一条 API，都可以用 AstrBot 原生的 Provider 选择器完成。

## 🖼️ 新界面

![公共池与路由组：API 卡片展示连接、接口状态、能力图标和所属路由组](.github/img/router-pool.png)

公共池可在卡片和列表间切换，支持按别名、ID 或模型搜索。能力图标依次是文字、图像、音频和工具调用：绿色表示已声明，灰色表示未声明。接口能否正常调用，请另看检测结果。

## ✨ 能做什么

| 你想做的事 | 用哪个入口 | 调用规则 |
| --- | --- | --- |
| 给群聊、摘要等任务准备主备线路 | **标准组** | 按成员顺序尝试，遇到可重试错误先重试，必要时切到组内下一条 API |
| 白天和夜间用不同模型 | **时段组** | 整组共用一份生效星期。命中时段时尝试指定 API，失败或未命中时用组内默认 API |
| 让其他插件直接用某条 API | **公共池散 API** | 只请求这条 API。Router 不限制输入或输出，由调用方和服务商决定 |

同一个 API 可以加入多个组，连接和 Key 只维护一份。每个组独立设置超时、重试和预算。新建组的输入上限默认 **300,000 tokens**（估算），输出上限默认 **100,000 tokens**，都可修改。

## 🚀 第一次使用

1. 安装插件，再打开 **插件页面 → 多 API 模型路由 → 公共池与路由组**。
2. 点 **新建 API**，填写名称、API Base、API Key 和模型 ID。模型可以手填，也可用当前连接获取列表后点选。按实际支持情况勾选能力，再保存。
3. 如果要自动路由，打开 **组池**，把 API 加入「默认路由」或新建标准组、时段组。新增 API 默认只进公共池。
4. 在 AstrBot 或其他插件里选择对应的 Provider。组配置页会显示 Provider ID；可直接调用的散 API 在连接编辑页也会显示 ID。

| Provider ID | 对应入口 |
| --- | --- |
| `multi_api_router:group_N` | 一个路由组，默认路由通常是 `multi_api_router:group_1` |
| `multi_api_router:api_upstream_N` | 一个公共池散 API，可用于直接聊天调用 |
| `multi_api_router` | 旧整体入口，升级后指向「默认路由」 |
| `multi_api_router:upstream_N` | 旧版指定上游，已有绑定可继续使用 |

## 🔄 兼容性与升级

从 `main` 的 **1.3.11** 升级会自动迁移。已有 Key、模型和 Provider ID 保留；原先启用路由且配置完整的聊天兼容 API 按原优先级进入默认组。未启用的 API 或非聊天协议留在公共池。

**升级前需要确认一项行为变化：** `multi_api_router` 现在按默认组配置运行；组内 API 都失败时，Router 不再自动调用 AstrBot 主模型。依赖主模型兜底的任务，可以在自己的调用链里配置回退，或把对应的聊天 API 加进组。

插件声明支持 AstrBot **4.29.0 及以上**；本次从 1.3.11 升级及重启验证使用的是 AstrBot **4.30.2**。备份、核对与回退步骤见 [升级指南](docs/upgrade-1.4.0.md)。

## ❓ 常见问题

- **API 已保存，为什么默认路由没用它？** 新增 API 不会自动进组。请在组池选中要使用的 API，保存组配置。
- **为什么生图或 Embedding API 不在聊天 Provider 选择器里？** 公共池可以保存并测试这些接口；只有聊天、图转文和多模态类型可注册为聊天 Provider。
- **为什么图标是绿色，接口仍然报错？** 图标展示配置里声明的能力。可点 **测试 API** 查看接口结果，再检查模型、Key 和上游限制。
- **时段跨午夜时，星期怎么算？** 按组时区里的当前日期算。例如仅勾选周五，周五 `22:00–08:00` 会命中到午夜，周六凌晨走默认 API。

更多配置示例见 [使用手册](docs/router-guide.md)；输入、输出和图片规则见 [预算说明](INPUT_BUDGET.md)。

## 💬 使用指令

| 指令 | 用途 |
| --- | --- |
| `/模型路由状态` | 查看默认路由与自动绑定状态 |
| `/模型路由检测` | 检测已配置的上游（管理员） |
| `/模型路由绑定预览` | 查看自动绑定将影响哪些配置（管理员） |
| `/模型路由恢复绑定` | 恢复插件此前写入的自动绑定（管理员） |

## 📝 更新日志

**1.4.0** 增加公共池、标准组和时段组，更新管理界面，并保留旧版 Provider 入口。[查看完整更新日志](CHANGELOG.md)。
