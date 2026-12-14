# 上下文与缓存观测

**astrbot_plugin_context_usage** · v1.0.0

实时查看每个会话的**上下文长度**、**整体缓存命中率**和**每一轮的缓存命中率**，
并带一个可视化面板。

AstrBot 的上下文压缩、prompt cache、会话隔离都在悄悄影响成本，但界面上通常
只看得到「今日 token 总量」。这个插件把每次模型调用真实返回的
`input / cached / output` 拆开记录，于是能回答：

* 哪个会话的上下文快撑爆窗口了？
* 缓存到底有没有命中，命中率是多少？
* 刚才这一轮聊天的缓存表现，和上一轮比是好是坏？
* 是不是某个网关压根没回 usage，导致所有统计都只是估算？

## 功能

| 维度 | 看到什么 |
| - | - |
| 单会话 | 当前上下文 token、窗口占用率、历史峰值、会话级命中率 |
| 全局 | 累计缓存命中率、累计调用 / 轮次 / 会话数、总 token 与输出 token |
| 滚动窗口 | 最近 20 次调用的命中率，反映「当前这一波」的表现 |
| 每一轮 | 一条用户消息触发的全部模型调用聚合成一轮，单独算命中率 |
| 明细 | 时间、会话、模型、输入 / 缓存 / 输出、命中率、上下文变化 |

* **真实值优先**：provider 回传 usage 就用真实值
* **估算有标记**：没有 usage 时降级为本地估算，并在明细里打上「估算」标签
* **持久化**：统计默认写到插件数据目录，重启继续累计，可关

## 安装

**方式一：WebUI**

AstrBot WebUI → 插件 → 安装插件 → 填入本仓库地址：

```
https://github.com/sanxiusn/astrbot_plugin_context_usage
```

**方式二：手动**

把整个 `astrbot_plugin_context_usage` 目录放进：

```
<AstrBot 数据目录>/plugins/astrbot_plugin_context_usage
```

然后在 WebUI 里重载插件。无第三方依赖，纯标准库。

## 使用

### 可视化面板

WebUI → 插件 → **上下文与缓存观测** → 「观测面板」。

* **五张概览卡**：全局命中率、最近 20 次命中率、最长上下文会话、累计调用 / 轮次、总 token
* **命中率趋势图**：实线为命中率，虚线为上下文长度，另有低命中阈值线；
悬停查看单点明细。粒度可在**按轮次**（默认）与**按调用**之间切换：
按轮次时一轮一个点，命中率按该轮全部调用的 token 加权；按调用时一次请求
一个点，能看清单次构成
* **会话上下文排行**：占用率进度条，点击一行可只看该会话
* **筛选区（会话 + 模型）**：可只选会话、只选模型，也可同时选（取交集）。
选定后概览卡、趋势图、会话排行、调用明细与导出全部按该范围重新聚合
* **逐次调用明细**：每行一次模型请求，含会话、模型、步号、输入 / 缓存 / 输出、
命中率、变化、上下文。可勾选「只看估算」，每页 10 条

**关于「未标记会话」**：表示 provider 没上报会话标识的那批调用。它是一个真实
分组（有调用、有 token），可以正常筛选。

**关于筛选记忆**：刷新间隔、自动刷新开关、当前筛选的会话与模型都会记住，
下次打开面板自动恢复。切到后台标签页会自动暂停拉取。

### 上下文与占用率

**「上下文」列** = `输入 + 缓存`，即这一次请求送进模型的输入总量，也就是
这个对话到此刻累积的上下文长度。协议每轮都会把完整历史重发一遍，所以它
天然随对话变长而增大。

**占用率** = `上下文 ÷ 模型窗口`。窗口解析不出来时显示 `—`，不会假装一个百分比。

很多模型的别名在 AstrBot 内置元数据和 provider 配置里都没填窗口，这时在插件
配置的 **模型上下文窗口**（`model_context_limits`）里手填，每行一条，如：

```
deepseek-flash:1048576
glm-5.3-flash:1048576
glm-4.6v-flash:65536
```

模型名支持子串匹配、大小写无关。进度条出现斜纹表示实测上下文已超过所填窗口，
悬停会提示实际峰值。

一个会话用过多个模型时，占用率按「最近一次调用的模型」的窗口算——窗口是模型
的属性，不是会话的。

### 「变化」列

显示上下文相对同一会话上一条记录的增减，并标出缓存中断的原因：

| 标记 | 含义 |
| - | - |
| 已压缩 | 上下文大幅回落，缓存前缀被重写 |
| 缓存过期 | 上下文基本没变，却读不到缓存 |
| 换模型 | 换了模型，缓存不通用 |
| 尾部截断 | 回落了但缓存仍命中，属正常抖动 |

命中率从 99% 掉到 5% 时，这一列能分辨是「压缩造成」还是「过期造成」。

### 不做缓存的模型

有些模型结构上不支持 prompt cache，命中率恒为 0%，属设计如此。把它们填进
**不做缓存的模型**（`no_cache_models`）即可：

* 不计入命中率分母，不会拉低整体命中率
* 明细里显示「不计缓存」而不是标红的 `0.0%`
* 趋势图在这些点处断开折线
* token 用量照常计入合计

片段匹配、大小写无关，如填 `glm-4.6v-flash` 或 `4.6v` 都能命中。

### 回填

面板顶栏的 **回填** 按钮（指令 `/ctx backfill`）会从 AstrBot 自己的请求账本
`chat_request_stats` 重新拉取最近的调用记录并重建统计，每个会话各保留最近
30 条（配置项 `backfill_per_session`）。

适合这些情况：升级后想按新口径修正历史、数据看着不对劲想用权威账本覆盖一次。

> 点「清空」达不到这个目的——它只清统计、不动账本游标，历史记录补不回来。

### 导出

点「导出」下载 CSV（UTF-8 BOM，Excel 直接打开不乱码）。导出跟随当前筛选。

### 指令

| 指令 | 说明 |
| - | - |
| `/ctx` | 当前会话 + 全局摘要 |
| `/ctx top [N]` | 按上下文长度排行的会话，默认 10 |
| `/ctx turn` | 最近几轮的缓存命中率 |
| `/ctx backfill` | 从账本重新拉取最近记录 |
| `/ctx panel` | 面板地址提示 |
| `/ctx reset` | 清空统计 |
| `/ctx help` | 帮助 |

`/ctx` 输出示例：

```
【上下文观测】
本会话上下文：24,180 / 128,000 ██░░░░░░░░ 18.9%
本会话峰值：31,402，调用 42 次
本会话缓存命中：76.4%
――――
全局缓存命中：71.2%（缓存 1,204,900 / 输入 1,692,300）
最近 20 次命中：82.1%
累计：318 次调用 / 96 轮 / 7 个会话
更多：/ctx top、/ctx turn、/ctx panel
```

## 配置项

| 键 | 默认 | 说明 |
| - | - | - |
| `enabled` | `true` | 关闭后不再记录 |
| `persist` | `true` | 重启后保留统计 |
| `save_interval_seconds` | `120` | 定时落盘间隔 |
| `max_records` | `2000` | 保留的调用记录条数 |
| `max_turns` | `500` | 保留的轮次聚合条数 |
| `max_sessions` | `500` | 保留的会话数 |
| `series_points` | `240` | 折线图点数 |
| `low_hit_rate` | `0.3` | 低于该命中率标红 |
| `high_usage` | `0.85` | 高于该占用率标红 |
| `no_cache_models` | `[]` | 结构上不做缓存的模型 |
| `model_context_limits` | `""` | 模型名 → 窗口大小 |
| `backfill_per_session` | `30` | 回填时每个会话保留的条数 |
| `ledger_sync_seconds` | `20` | 账本同步间隔 |
| `fallback_max_context_tokens` | `0` | 兜底窗口；0 = 不推算 |

## 统计口径

**命中率** = `input_cached ÷ (input_other + input_cached)`

只看输入侧，输出 token 不参与缓存命中计算。

**上下文长度** = `input_other + input_cached`，即这次请求真正送进模型的输入
token 数（含命中缓存的部分）。

**轮次** = 同一条用户消息触发的所有模型调用。Agent 的 tool loop 里一轮可能
调模型好几次，这些调用合并成一条轮次记录，命中率按 token 加权。

### 数据来源

钩子 `on_llm_response` 只在最终回复时触发，agent tool loop 的中间步骤不会
触发。因此插件除钩子外还会读取 AstrBot 自己的请求账本 `chat_request_stats`，
把漏掉的请求补齐：

* 以**只读**方式打开数据库，不写、不加锁、不改 schema
* 账本数值比钩子更权威，同一次请求以账本覆盖
* 用 `(umo, 账本时间戳)` 作幂等键，重复同步不会翻倍
* 没有会话标识的请求、以及其它插件发起的请求都会被跳过

### 上下文窗口来源

按优先级：

1. provider 配置里的 `max_context_tokens`
2. AstrBot 内置模型元数据（models.dev）里的 `limit.context`
3. 插件配置的 `fallback_max_context_tokens`

三者都拿不到时，面板只显示上下文绝对值，占用率显示 `—`。

## 数据文件

```
<AstrBot 数据目录>/plugin_data/astrbot_plugin_context_usage/state.json
```

内容只有聚合数字和最近 N 条记录，不含消息正文和提示词内容。
删除该文件等同于清空统计。

## 兼容性

* AstrBot `>= 4.5.7`（`on_llm_request` / `on_llm_response` 钩子、插件视图）
* Python 3.10+
* 无第三方依赖

## 接口文档

面板后端接口的完整契约见 [`docs/API.md`](docs/API.md)。如果你想自己做一个面板
或接外部工具，读它即可。

## 项目结构

```
astrbot_plugin_context_usage/
├── __init__.py
├── main.py              # 插件本体：两个钩子、/ctx 指令
├── monitor.py           # 统计核心（纯标准库）
├── payloads.py          # 响应体构造
├── api.py               # 面板后端 HTTP 层
├── ledger.py            # AstrBot 请求账本（只读）
├── metadata.yaml
├── _conf_schema.json
├── views/context-usage/ # 面板视图：index.html / app.js / style.css
├── docs/API.md          # 接口契约
├── dev/                 # 本地联调：mock 服务、假数据、前端检查
└── tests/               # 自动化测试
```

运行时只需要前 9 项。`dev/` 与 `tests/` 是开发资产，插件不会加载它们，
可以安全删除。

## 开发

一条命令跑完全部测试：

```bash
python tests/run_all.py
```

会自动挑一个能 import astrbot 的解释器和 node，找不到时只跑能跑的部分并
如实报告跳过项。

单独运行：

```bash
# 纯逻辑单测（不需要 AstrBot）
python tests/test_monitor.py
python tests/test_payloads.py
python tests/test_ledger.py
python tests/test_cache_break.py
python tests/test_filters.py

# 钩子层 / 接口层集成测试（需要能 import astrbot）
python tests/test_hooks.py
python tests/test_api.py

# 插件包结构 + AstrBot 加载器校验
python tests/test_package.py

# 前端检查（需要 node）
node dev/check_frontend.mjs        # DOM 接线、契约字段、禁用项
node dev/check_theme_layout.mjs    # 暗色 / 响应式 / 无障碍
node dev/test_frontend.mjs         # 在 Node DOM harness 里真实执行 app.js
```

本地联调（假数据 + 真接口 + 视图托管，不需要启动 AstrBot）：

```bash
python dev/mock_server.py
# 打开 http://127.0.0.1:8765/views/context-usage/index.html
```

`monitor.py` 与 `payloads.py` 不 import astrbot，因此统计与序列化逻辑可以脱离
运行环境测试；`dev/mock_server.py` 也因此能直接复用真接口逻辑。

## License

MIT

