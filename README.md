<div align="center">

![多 API 模型路由](.github/img/Banner.png)

# 多 API 模型路由

[![AstrBot](https://img.shields.io/badge/AstrBot-4.29--4.31-50bda3)](https://github.com/AstrBotDevs/AstrBot)
![Version](https://img.shields.io/badge/Version-2.0.3-e9b949)
[![Stars](https://img.shields.io/github/stars/AKIhunter/astrbot_plugin_multi_api_router?style=flat&color=e9b949)](https://github.com/AKIhunter/astrbot_plugin_multi_api_router/stargazers)

</div>

在一个页面管理多个 OpenAI 兼容 API。想按优先级切换模型、按时段选模型，或让其他插件直接调用某一条 API，都可以用 AstrBot 原生的 Provider 选择器完成。
LivingEmotion & LivingHello 插件鱼群（QQ 群 991350637），验证：实现AGI  <img width="150" height="150" alt="image" src="https://github.com/AKIhunter/astrbot_plugin_livingemotion/blob/main/assets/qq-group-991350637.png" />


## 🎯 能做什么

| 你想做的事 | 用哪个入口 | 调用规则 |
| --- | --- | --- |
| 给群聊、摘要等任务准备主备线路 | **标准组** | 按成员顺序尝试，遇到可重试错误先重试，必要时切到组内下一条 API |
| 白天和夜间用不同模型 | **时段组** | 按星期与时段选 API。命中时尝试一次，失败或未命中时用组内默认 API |
| 让其他插件直接用某条 API | **公共池散 API** | 只请求这条 API。Router 不限制输入或输出，由调用方和服务商决定 |

同一个 API 可以加入多个组，连接和 Key 只维护一份。每个组独立设置超时、重试和预算。新建组的输入上限默认 **300,000 tokens**（估算），输出上限默认 **100,000 tokens**，都可修改。

## 🚀 第一次使用

> 从 1.x 升级？`multi_api_router` 改为使用默认组，组内失败后不会再自动回退 AstrBot 主模型。请先看[升级指南](docs/upgrade-2.0.0.md)。

1. 安装插件，再打开 **插件页面 → 多 API 模型路由**。公共池和组池都在这个页面。
2. 点 **新建 API**，填写名称、API Base、API Key 和模型 ID。模型可以手填，也可用当前连接获取列表后点选。按实际支持情况勾选能力，再保存。
3. 如果要自动路由，打开 **组池**，把 API 加入「默认路由」或新建标准组、时段组。新增 API 默认只进公共池。
4. 在 AstrBot 或其他插件里选择对应的 Provider。组和 API 编辑页都能查看各自的 ID。

## 📖 目录

- [配置与界面](#-配置与界面) · [调用与失败回退](#-调用与失败回退) · [Provider ID 与接入](#-provider-id-与接入)
- [常见问题](#-常见问题) · [兼容性与升级](#-兼容性与升级) · [使用指令](#-使用指令)

## 🧰 配置与界面

![公共池与路由组：API 卡片展示连接、接口状态、能力图标和所属路由组](.github/img/router-pool.png)

| 在哪里配置 | 配什么 |
| --- | --- |
| 公共池 | 新建、编辑、测试和删除 API，设置模型、能力与思考强度。可切换卡片或列表，按别名、ID 或模型搜索 |
| 标准组 | 选择和排序成员，按组设置超时、重试与预算 |
| 时段组 | 选择时区、生效星期、时段和默认 API。新建时默认勾选七天 |

文字、图像、音频、工具调用的图标为绿色时，表示该能力已声明。接口能否正常调用，请另看 **测试 API** 的结果。更多配置示例见[使用手册](docs/router-guide.md)。

## 🔀 调用与失败回退

- 标准组在预算内按顺序尝试，在同一成员重试或切到下一条 API。组内没有可用线路时，把错误交给调用方。
- 时段组命中时先尝试一次时段 API，失败或未命中则走组内默认 API。两个组类型都不会跨组或自动回退 AstrBot 主模型。
- 散 API 只调用指定接口，Router 不加输入、输出限制，也不自动重试。可选的防挂死超时只约束散 API。各入口的预算见[预算说明](INPUT_BUDGET.md)。

## 🔌 Provider ID 与接入

| 配置中的 Provider ID | 调用方式 |
| --- | --- |
| `multi_api_router:group_N` | 指定一个路由组，例如群聊任务绑定 `multi_api_router:group_2` |
| `multi_api_router:api_upstream_N` | 直接调用公共池里的聊天兼容 API，让调用方控制预算 |
| `multi_api_router` | 兼容旧整体 ID，实际运行「默认路由」组。当旧整体开关关闭时，这个别名不注册 |
| `multi_api_router:upstream_N` | 兼容旧指定上游 ID，只走原槽位，沿用旧超时、重试和输入输出预算；不会自动切换或回退 |

模型选择器只列新版组和散 API；同一条 API 不重复展示。已经保存的 `multi_api_router` 和 `:upstream_N` 仍可调用。重新选择时，请选新版组 `:group_N` 或散 API `:api_upstream_N`。

## ❓ 常见问题

- **API 已保存，为什么默认路由没用它？** 新增 API 不会自动进组。请在组池选中要使用的 API，保存组配置。
- **为什么生图或 Embedding API 不在聊天 Provider 选择器里？** 公共池可以保存并测试这些接口；只有聊天、图转文和多模态类型可注册为聊天 Provider。
- **为什么图标是绿色，接口仍然报错？** 图标展示配置里声明的能力。可点 **测试 API** 查看接口结果，再检查模型、Key 和上游限制。
- **时段跨午夜时，星期怎么算？** 按组时区里的当前日期算。例如仅勾选周五，周五 `22:00–08:00` 会命中到午夜，周六凌晨走默认 API。

## 🧩 兼容性与升级

从 `2.0.0` 更新到 `2.0.1` 后，侧栏只保留「多 API 模型路由」。已配置的 API、分组和 Provider ID 无需重建。请在 AstrBot 插件管理中更新；如果手动安装，请替换插件程序目录并保留配置和数据。

从 `1.3.11` 升级时，原先启用路由且配置完整的聊天兼容 API 会按旧优先级加入默认组。未启用的 API、配置不全的记录和非聊天协议留在公共池；系统预填空槽不迁移。Key 仍存原配置，组模型只保存引用。

> **升级前先备份。** 如果依赖旧版的主模型兜底，请在调用方显式配置回退，或把对应的聊天 API 加到默认组末尾。详细步骤见[升级、核对与回退指南](docs/upgrade-2.0.0.md)。

插件声明支持 AstrBot **4.29.0 至 4.31.x**（`>=4.29.0,<4.32`），4.32 及以上暂不支持。本次从 1.3.11 升级、重启和回退使用的是 AstrBot **4.30.2**。

## 💬 使用指令

| 指令 | 用途 |
| --- | --- |
| `/模型路由状态` | 查看默认路由与自动绑定状态 |
| `/模型路由检测` | 检测已配置的上游（管理员） |
| `/模型路由绑定预览` | 查看自动绑定将影响哪些配置（管理员） |
| `/模型路由恢复绑定` | 恢复插件此前写入的自动绑定（管理员） |

## 📜 更新日志

**2.0.3** 公共池散节点新增思考强度设置，默认留空时不改变请求。[查看完整更新日志](CHANGELOG.md)。
