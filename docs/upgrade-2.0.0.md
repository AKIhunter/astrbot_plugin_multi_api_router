# 从 1.3.11 升级到 2.0.0

验证起点：`v1.3.11`，[提交 `48e98c2`][baseline]。

验证环境：AstrBot `4.30.2`，独立数据目录，使用测试配置。

[baseline]: https://github.com/AKIhunter/astrbot_plugin_multi_api_router/commit/48e98c239bea7d8dd69640b7a5040568588e1be9

## 升级前

1. 备份 `data/config/astrbot_plugin_multi_api_router_config.json` 和整个 `data/plugin_data/astrbot_plugin_multi_api_router/`。这两处需要一起备份，配置中含 Key，请限制访问权限。
2. 记录任务正在使用的 `multi_api_router` 或 `multi_api_router:upstream_N`。如果依赖旧版「回退主模型」，先为对应任务准备调用方回退，或确认该聊天 API 可以加入默认组的末尾。
3. 更新插件后重载或重启 AstrBot。首次加载会自动迁移，不必在新页面重新输入连接信息。

如果手动更新到 `2.0.1`，请替换插件程序目录。宿主会扫描 `views/`，覆盖安装留下的 `views/upstreams/` 仍可能被识别成旧页。配置和插件数据目录应保留。

## 升级后核对

| 旧版本配置 | 升级后的结果 |
| --- | --- |
| 已经填写 Key 或模型的槽位 | 进入公共池；连接不完整会保留，补齐前不会进入默认路由 |
| Base 或名称为系统预填、Key 和模型为空 | 当作可用空槽，不会生成公共池 API |
| 已启用路由、配置完整的聊天兼容上游 | 按原优先级加入默认组，优先级相同时按槽位号排列 |
| 未启用路由或使用非聊天协议的上游 | 保留在公共池；非聊天协议不注册聊天 Provider |
| `multi_api_router` | 保留 ID，改为执行默认组策略；旧「回退主模型」开关不再生效 |
| `multi_api_router:upstream_N` | 保留 ID 和旧用法，只走同一个槽位，继续使用旧超时、重试及预算；即使该 API 未加入默认组仍可直连 |
| `multi_api_router:group_N` 与 `multi_api_router:api_upstream_N` | 2.0.0 的组入口与散 API 入口。散 API 的输入、输出限制由调用方和上游决定 |
| 路由超时、重试和预算 | 迁入默认组；旧字符上限按 `字符数 × 0.3` 换算为估算 token 上限。原输出上限保留 |

到 **插件页面 → 多 API 模型路由** 核对公共池 API 数量和默认组顺序，再用原先的 Provider 选择做一次文本调用。有工具或多模态任务的话，也各做一次对应场景的调用。组内所有候选失败时，`multi_api_router` 不会调用宿主主模型。

旧指定上游与散 API 仍要求 API Base、Key 和模型 ID 完整，并属于聊天、图转文或多模态类型。旧整体开关如果已关闭，`multi_api_router` 不注册；直接选择默认组 `multi_api_router:group_1` 或单个 API 仍可用。

第一次迁移会在插件数据目录生成 `router_model.json` 和 `backups/legacy_config_backup_*.json`。模型文件只保存 Key 引用，旧配置备份含 Key；两个文件的权限均为 `0600`。

重启会保留默认组顺序，不再生成首次迁移备份。若日志提示只使用内存模型，配置会暂时只读。请检查数据目录权限，重载插件并确认模型已保存。

## 回退到 1.3.11

1. 停止 AstrBot 或停用插件，另外保留一份升级后的插件配置和数据目录。
2. 安装原来的 `1.3.11` 并恢复升级前备份，再重启。旧版本会按旧槽位配置运行。
3. 确认调用方不再使用 `multi_api_router:group_N` 或 `multi_api_router:api_upstream_N`。`1.3.11` 不识别这些 ID，回退后改用原整体入口或旧的指定上游。

恢复旧备份会撤销升级后的连接和策略修改。以后如果需要按旧配置重新迁移，要使用升级前那份数据目录；保留的新版 `router_model.json` 会继续沿用其中已经保存的组。
