# 上下文与缓存观测 —— 后端接口契约

本文是前端（视图）与后端之间**唯一**的约定。后端已全部实现并通过测试，
按本文写前端即可，不需要读 Python 代码。

- 插件名（同时也是路由前缀）：`astrbot_plugin_context_usage`
- 视图目录：`views/context-usage/`，入口 `index.html`
- 全部接口都需要 Dashboard 登录态，由宿主自动注入，前端不用管

---

## 1. 怎么调用

视图里**不要**直接 `fetch`。AstrBot 用受限 iframe 加载视图，页面通过 bridge
与 Dashboard 通信，Dashboard 再转发到插件后端。

```js
// 兼容写法：新版是 AstrBotPluginView，旧版是 AstrBotPluginPage
const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;

const data = await bridge.apiGet("overview", { sessions: 60, records: 60 });
await bridge.apiPost("reset", {});
```

**规则**

| 项 | 说明 |
| --- | --- |
| endpoint 写法 | 只写插件名之后的部分，**不带**前导斜杠。`"overview"` ✅ `"/overview"` ❌ |
| 后端实际路由 | `/astrbot_plugin_context_usage/overview`（已含插件名前缀） |
| 方法 | 只有 `apiGet` / `apiPost`。没有 PUT / DELETE，改删一律走 POST |
| 参数 | 走 query（apiGet 第二参）或 body（apiPost 第二参），不要塞进路径 |
| 返回值 | 已解析好的 JS 对象，不需要再 `.json()` |
| 失败 | bridge 直接 `throw`，`error.message` 是给人看的文案 |

**不要用 localStorage。** 宿主用
`<iframe sandbox="allow-scripts allow-forms allow-downloads">` 加载视图，
没有 `allow-same-origin`，origin 是 opaque —— `localStorage` 一访问就抛
`SecurityError`。要持久化就存后端（见 4.10 / 4.11 `prefs`）。

可用的 bridge 能力（当前视图用不到，列出来备查）：

```js
bridge.ready()                 // Promise，等宿主上下文就绪
bridge.getContext()            // { locale, isDark, themeColors, ... }
bridge.t()                     // 取插件 i18n 文案
bridge.subscribeSSE(endpoint, handlers, params)  // 后端没做 SSE，暂无
```

---

## 2. 错误约定

校验失败返回 4xx，结构固定：

```json
{ "status": "error", "message": "缺少参数 umo", "data": null }
```

`status` 为 `"error"` 时前端应原样展示 `message`。
5xx 表示后端内部异常（已记日志），前端展示通用文案即可。

**所有数值字段都不会是 `null`**：拿不到就是 `0`。前端只需处理「0 要显示成 —」这类展示逻辑。

---

## 3. 数据结构

### 3.1 `totals`（全局累计）

```json
{
  "calls": 318,
  "turns": 96,
  "sessions": 7,
  "input_total": 1692300,
  "input_other": 487400,
  "input_cached": 1204900,
  "output_tokens": 88210,
  "total_tokens": 1780510,
  "hit_rate": 0.7119,
  "estimated_calls": 4,
  "started_at": 1765360000.123
}
```

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `calls` | int | 累计模型调用次数（tool loop 里每次请求算一次） |
| `turns` | int | 累计轮次数（一条用户消息 = 一轮） |
| `sessions` | int | 参与统计的会话数 |
| `input_total` | int | 输入 token 合计 = `input_other + input_cached` |
| `input_other` | int | 未命中缓存的输入 token |
| `input_cached` | int | 命中缓存的输入 token |
| `output_tokens` | int | 输出 token 合计 |
| `total_tokens` | int | `input_total + output_tokens` |
| `hit_rate` | float | 0~1，`input_cached / input_total`，**分母不含「不计缓存」的调用** |
| `estimated_calls` | int | 其中多少次用的是本地估算而非真实 usage |
| `no_cache_calls` | int | 其中多少次来自结构上不做缓存的模型（见 5.1） |
| `no_cache_input` | int | 这些调用的输入 token 合计（仍计入 `input_total`） |
| `started_at` | float | 统计起点，Unix 秒（浮点） |

### 3.2 `session`（单个会话）

```json
{
  "umo": "aiocqhttp:FriendMessage:123456",
  "provider_id": "deepseek-chat",
  "model": "deepseek-chat",
  "context_tokens": 24180,
  "context_limit": 128000,
  "peak_context_tokens": 31402,
  "input_cached": 184000,
  "input_total": 241000,
  "calls": 42,
  "turns": 14,
  "output_tokens": 5120,
  "last_ts": 1765361234.5,
  "last_estimated": false,
  "hit_rate": 0.7635,
  "usage_ratio": 0.1889
}
```

| 字段 | 含义 |
| --- | --- |
| `umo` | 会话标识，`平台:消息类型:会话ID` |
| `context_tokens` | **最近一次**调用的上下文长度（输入 token 数，含缓存部分） |
| `context_limit` | 模型上下文窗口；`0` 表示未知 → 占用率显示 `—` |
| `peak_context_tokens` | 该会话历史峰值 |
| `hit_rate` | 会话级命中率，按 token 加权 |
| `usage_ratio` | `context_tokens / context_limit`，**已 clamp 到 0~1** |
| `usage_ratio_raw` | 同上但不裁剪；**大于 1 说明窗口配小了** |
| `last_estimated` | 最近一次是否为估算值 |

`usage_ratio_raw > 1` 是重要的诊断信号：`context_tokens` 已经超过声明的
`context_limit`，说明配置的窗口比真实值小，此时 `usage_ratio` 会一直显示
100%、进度条永远满。前端应把这种情况和「真的快满了」区分开。

### 3.3 `turn`（一轮对话）

```json
{
  "turn_id": "aiocqhttp:FriendMessage:123456#mid-88",
  "umo": "aiocqhttp:FriendMessage:123456",
  "calls": 3,
  "input_cached": 5400,
  "input_total": 6000,
  "output_tokens": 420,
  "context_tokens": 12000,
  "context_limit": 128000,
  "started_at": 1765361200.0,
  "updated_at": 1765361205.4,
  "hit_rate": 0.9
}
```

`calls` 是这一轮里模型被调用的次数（tool loop 每调一次工具就多一次）。

### 3.4 `record`（单次调用明细）

```json
{
  "ts": 1765361234.5,
  "umo": "aiocqhttp:FriendMessage:123456",
  "turn_id": "aiocqhttp:FriendMessage:123456#mid-88",
  "provider_id": "deepseek-chat",
  "model": "deepseek-chat",
  "input_other": 200,
  "input_cached": 1800,
  "output": 64,
  "context_tokens": 2000,
  "context_limit": 128000,
  "estimated": false,
  "step": 1,
  "input_total": 2000,
  "hit_rate": 0.9,
  "usage_ratio": 0.0156
}
```

| 字段 | 含义 |
| --- | --- |
| `ts` | Unix 秒 |
| `step` | 本轮里的第几次调用，从 1 开始 |
| `estimated` | `true` = provider 没回 usage，数字是本地估算，**必须在 UI 上标出来** |
| `no_cache` | `true` = 该模型结构上不做 prompt cache（见 5.1），**不要把它渲染成标红的 0%** |
| `input_total` / `hit_rate` / `usage_ratio` | 后端算好的派生值，前端直接展示 |

**缓存中断归因字段**（见 3.8）也会出现在每条记录上：`context_delta` /
`prev_context_tokens` / `gap_seconds` / `context_dropped` / `cache_break`。

**关于 `context_tokens`（上下文长度）**：它**等于本行的 `input_total`**，
含义是「这一次请求送进模型的输入总量（含命中缓存的部分）」。它不是另一个
独立累加的统计量。

- OpenAI / DeepSeek 这类协议每轮都会把**完整历史重新发一遍**，所以这个数
  天然随对话变长而增大，可以当作「这个对话到此刻累积到多少」来看
- 但同一轮里 tool loop 的多次调用会各自不同（加了工具结果就又长了）
- 明细表**不再单列「输入合计」**：那个数是同一个值，两列并排会让人怀疑
  重复计量。现在只保留「上下文」一列，显示 `绝对值 / 窗口`

## 3.8 缓存中断归因 `cache_break`

命中率突然掉下去时，用户最先问的是「为什么」。账本能区分出三种原因，
而它们的**处理方式相反**，所以必须分开报：

| `cache_break` | 含义 | 该怎么办 |
| --- | --- | --- |
| `compressed` | 上下文大幅回落、缓存前缀被重写 | **保活无效**，别花这个钱 |
| `cold` | 上下文基本没变却读不到缓存（过期 / 前缀变动） | 只有这种能靠定时保活避免 |
| `model_switch` | 换了模型，缓存不通用 | 换回来才有用 |
| `null` | 没有发生缓存中断 | — |

配套字段：

```json
{
  "prev_context_tokens": 188496,
  "context_delta": -44655,
  "gap_seconds": 5400.0,
  "context_dropped": true,
  "cache_break": "compressed"
}
```

**`compressed` 的判定是双阈值**：回落绝对值 ≥ `COMPRESS_DROP_TOKENS`
（4000）**且**相对上一条 ≥ `COMPRESS_DROP_RATIO`（5%），两者都满足才算。

为什么必须双阈值：

- 只用绝对值 → 10 万 token 的会话掉 1300（1.3%）会被误判成压缩
  （实测账本里这类噪声有 12 条）
- 只用比例 → 3 万 token 的会话掉 1200（4%）又不够格

实测数据里「小幅抖动」集中在 0.7%~3.3%，真正的压缩集中在 24%~74%，
中间是空的，阈值落在空档里。

**还有一个必须挡住的假象：尾部截断。** tool loop 里上一轮的临时工具结果被
裁掉，会造成几千 token 的回落，但**前缀完好、缓存照样命中**（实测有一例
回落 6804 token 却仍有 95.2% 命中）。所以归因还要求命中率低于
`low_hit_rate`；命中率够高的回落只标 `context_dropped`，不给 `cache_break`。

**标注必须在完整序列上做，截取窗口之后再标注会漏判**：窗口里第一条找不到
同会话上一条，就测不出回落，压缩被漏掉。`recent_records` / `series` /
`session_detail` 都是先标注再切片。

**只在同一会话内比较**：不同会话各有各的上下文，跨会话比大小没有意义。

**不会混入的请求**：连续两条记录上下文从 210K 掉到 8K 往往不是上下文被清空，
而是**别的插件自己发的 LLM 请求**（记忆插件、摘要插件）或 AstrBot 的系统调用
（会话标题生成）混了进来。账本的 `plugin_id` / `conversation_id` 能把它们区分
出来，本插件在并入统计时已经过滤掉，明细与曲线只保留用户对话。

### 3.5 `series`（折线点）

```json
{
  "ts": 1765361234.5,
  "umo": "aiocqhttp:FriendMessage:123456",
  "model": "deepseek-chat",
  "estimated": false,
  "no_cache": false,
  "hit_rate": 0.9,
  "context_tokens": 2000,
  "context_limit": 128000,
  "usage_ratio": 0.0156,
  "output": 64
}
```

按时间正序。默认取最近 `series_points`（默认 240）个点。

**`no_cache=true` 的点不要连进命中率折线** —— 它们恒为 0%，连起来会让曲线
反复往 0 扎针。建议断开折线另作小标记（本插件的做法见 5.1）。

**`usage_ratio` 是「上下文」纵轴的正确量纲**：每个点按**自己那次请求的窗口**
算（跨模型 / 跨会话时窗口会变）。多会话视图里各会话窗口不同（1M 的群聊和
64K 的视觉模型会话混在一起），把绝对 `context_tokens` 画在同一根轴上只反映
「谁的窗口大」，没有可比性 —— 前端应改用 `usage_ratio`。

### 3.7 `turn_point`（轮次聚合点）

按**轮次**聚合的折线点（一轮一个点），结构与 3.5 对齐并多几个字段：

```json
{
  "ts": 1765361234.5,
  "umo": "aiocqhttp:FriendMessage:123456",
  "model": "deepseek-chat",
  "turn_id": "aiocqhttp:FriendMessage:123456#mid-88",
  "calls": 3,
  "estimated": false,
  "no_cache": false,
  "first_step": false,
  "hit_rate": 0.8421,
  "context_tokens": 4800,
  "context_limit": 128000,
  "usage_ratio": 0.0375,
  "usage_ratio_raw": 0.0375,
  "output": 420
}
```

| 字段 | 含义 |
| --- | --- |
| `calls` | 这一轮里有几次调用（tool loop 的步数） |
| `hit_rate` | 该轮加权命中率 = `Σ命中 ÷ Σ输入`，**不是**对各次命中率求平均 |
| `ts` | 取该轮最后一次调用的时间，曲线才落在轮末 |
| `first_step` | `hit_rate < low_hit_rate`，表示这一轮以**新上下文**为主 |
| `usage_ratio` | 该轮上下文占其窗口的比例，多会话视图的纵轴用它 |

**关于「距离压缩还剩多少」**：本插件**不提供**这个推算，也不提供
`headroom_tokens` / `compress_ratio` 之类的字段。原因是压缩阈值可以被别的
插件接管（例如某个插件在 60% 就提前压缩，而 AstrBot 内核默认 0.82），按任何
固定阈值算出来的余量在别人的环境里都是错的数字，而用户会真的拿它判断还能
聊多久。面板只给客观值：本次输入 token、模型窗口、占比。

**`first_step` 的用途**：prompt cache 第一次读某段前缀必然未命中，所以每轮
开头低命中是固有特性、不是故障。前端应把它画得淡一些，别和「缓存真的失效」
用同一个告警样式，否则图上会满是假的告警点。

### 3.6 `model`（模型维度聚合）

```json
{
  "key": "deepseek-flash",
  "model": "deepseek-flash",
  "provider_id": "deepseek",
  "calls": 274,
  "turns": 61,
  "sessions": 5,
  "input_total": 37789581,
  "input_other": 3233114,
  "input_cached": 34476416,
  "output_tokens": 81430,
  "total_tokens": 37871011,
  "hit_rate": 0.9153,
  "context_limit": 1048576,
  "last_ts": 1765361234.5,
  "last_estimated": false
}
```

| 字段 | 含义 |
| --- | --- |
| `key` | 筛选用的标识，`model` 缺失时退回 `provider_id`。**把这个值回传给 `model` 参数** |
| `calls` | 该模型的调用次数 |
| `turns` / `sessions` | 该模型参与了多少轮、多少个会话 |
| `hit_rate` | 该模型的加权命中率 = `input_cached / input_total` |

按 `total_tokens` 降序。

---

## 4. 接口清单

全部返回 JSON（`export` 除外）。

### 4.0 通用筛选参数

除 `meta` / `models` / `prefs` / `reset` 外，**所有读取接口**都接受两个可选筛选参数：

| 参数 | 说明 |
| --- | --- |
| `umo` | 只统计该会话。不传 = 不筛 |
| `model` | 只统计该模型。不传 = 不筛 |

两个都不传等于看全部；**两个同时传取交集**（既是这个会话、又是这个模型）。
筛选是**后端做的**：返回的 `totals`、`sessions`、`records`、`series`、`turns`
全部已经是筛选范围内的聚合结果，前端不要再自己过滤一遍。

`model` 的取值用「模型名优先、缺失时退回 provider id」，与 `models` 接口
返回的 `key` 字段完全一致 —— 直接把 `key` 回传给 `model` 即可。

### 3.0.1 空 umo：「未标记会话」

provider 有可能不上报会话标识，这时 `umo` 是**空字符串**。那是一个**真实存在
的会话分组**（有调用、有 token），用户应该能筛它。

但空串在 query 里没法与「不传该参数」区分。所以：

- **不传** `umo`（或传空）= 不筛
- **传 `__unmarked__`** = 只筛「未标记会话」（后端换回空串再匹配）

```js
bridge.apiGet("overview", { umo: "__unmarked__" });   // 只看未标记会话
bridge.apiGet("overview", {});                        // 看全部
```

`overview` 的 `session_options` 里，未标记会话那项的 `umo` 是空串，
value 需要前端自己换成哨兵值，否则会和「全部会话」撞车。

```js
// 只看某个群的 deepseek-flash 花了多少
bridge.apiGet("overview", { umo: "aiocqhttp:GroupMessage:76A8...", model: "deepseek-flash" });
```

### 4.1 `GET meta`

面板初始化用。轻量，适合首屏先拉一次。

```js
await bridge.apiGet("meta");
```

```json
{
  "plugin": "astrbot_plugin_context_usage",
  "version": "1.0.0",
  "persist": true,
  "enabled": true,
  "thresholds": { "low_hit_rate": 0.3, "high_usage": 0.85 },
  "capacity": {
    "max_records": 2000,
    "max_turns": 500,
    "max_sessions": 500,
    "series_points": 240
  },
  "counts": { "calls": 318, "turns": 96, "sessions": 7 },
  "generated_at": 1765360000.123
}
```

`thresholds` 就是面板的标红阈值，**请读这里的值**，不要在前端写死。

### 4.2 `GET overview`

首屏一次拿全。参数都可选。

| 参数 | 默认 | 范围 | 说明 |
| --- | --- | --- | --- |
| `sessions` | 60 | 1~500 | 返回多少个会话 |
| `records` | 60 | 1~500 | 返回多少条明细 |
| `umo` | 空 | | 只统计该会话（见 4.0） |
| `model` | 空 | | 只统计该模型（见 4.0） |
| `chart` | `call` | `call` / `turn` | 折线聚合粒度，回带在 `chart_mode` |

```js
await bridge.apiGet("overview", { sessions: 60, records: 60 });
```

```json
{
  "totals": { "...": "见 3.1" },
  "recent_hit_rate": 0.821,
  "sessions": [ "...见 3.2，按 context_tokens 降序" ],
  "session_options": [ "...见 3.2，全量会话列表，不随筛选收窄" ],
  "turns": [ "...见 3.3，新的在前，最多 40 条" ],
  "records": [ "...见 3.4，时间正序（最旧在前）" ],
  "series": [ "...见 3.5，时间正序" ],
  "series_by_turn": [ "...见 3.7，按轮次聚合，时间正序" ],
  "chart_mode": "call",
  "models": [ "...见 3.6，全量模型列表，不随筛选收窄" ],
  "filter": { "umo": "", "model": "" },
  "selected_session": null,
  "selected_model": null,
  "config": {
    "max_records": 2000,
    "series_points": 240,
    "low_hit_rate": 0.3,
    "high_usage": 0.85
  },
  "generated_at": 1765361234.5,
  "version": "1.0.0",
  "persist": true
}
```

注意 `records` 是**正序**（旧→新），`turns` 是**倒序**（新→旧）。
`overview` 之外的分接口同样遵循这个顺序。

**`models` 与 `session_options` 例外**：它们**永远返回全量列表**，不随
`umo` / `model` 收窄。它们是**下拉框的数据源** —— 如果跟着筛选走，选中
一个会话后列表里就只剩它自己、选中一个模型后同理，想换另一项必须先清除
筛选。`sessions` 则是筛选后的聚合结果（表格用），两者职责不同，不要混用。

`filter` 回带当前生效的筛选（空串表示没筛），方便前端确认后端实际收到了什么。
`selected_session` / `selected_model` 只在对应筛选开启时非 `null`，
是筛选范围内的聚合结果，用来渲染摘要区。

### 4.3 `GET sessions`

| 参数 | 默认 | 范围 |
| --- | --- | --- |
| `limit` | 100 | 1~500 |
| `umo` | 空 | 只统计该会话 |
| `model` | 空 | 只统计该模型 |

```json
{ "sessions": [ "...见 3.2" ] }
```

带筛选时按记录重算，`calls` / `turns` / `hit_rate` 都是筛选范围内的值。

### 4.4 `GET session`

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `umo` | ✅ | 会话标识 |
| `limit` | ❌ | 返回多少条该会话的明细，默认 60，1~500 |
| `model` | ❌ | 只看该模型在该会话里的调用 |

```js
await bridge.apiGet("session", { umo: "aiocqhttp:FriendMessage:123456", limit: 40 });
```

```json
{
  "session": { "...见 3.2" },
  "records": [ "...见 3.4，仅该会话，正序" ]
}
```

会话不存在时 `session` 为 `null`，`records` 为空数组。缺 `umo` 返回 400。
带了 `model` 但没有匹配记录时同样返回 `session: null`。

### 4.5 `GET records`

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `limit` | 100 | 1~500 |
| `umo` | 空 | 传了就只返回该会话 |
| `model` | 空 | 传了就只返回该模型 |

```json
{ "records": [ "...见 3.4" ] }
```

### 4.6 `GET turns`

| 参数 | 默认 | 范围 |
| --- | --- | --- |
| `limit` | 40 | 1~500 |
| `umo` | 空 | 只统计该会话 |
| `model` | 空 | 只统计该模型 |

```json
{ "turns": [ "...见 3.3，新的在前" ] }
```

### 4.6b `GET models`

模型维度用量排行，也是面板模型下拉框的数据源。

| 参数 | 默认 | 范围 |
| --- | --- | --- |
| `limit` | 100 | 1~500 |

```json
{ "models": [ "...见 3.6，按 total_tokens 降序" ] }
```

注意这个接口**不接受筛选参数**：它是筛选项的来源，自身必须是全量。

### 4.7 `GET series`

| 参数 | 默认 | 范围 |
| --- | --- | --- |
| `points` | `config.series_points` | 2~2000 |
| `umo` | 空 | 只统计该会话 |
| `model` | 空 | 只统计该模型 |
| `by` | `call` | 传 `turn` 则返回按轮次聚合的点 |

```json
{ "series": [ "...见 3.5 或 3.7" ] }
```

每个点带 `model` 与 `estimated`，方便标注估算点。

### 4.8 `GET export`

返回 CSV 文件流（`text/csv; charset=utf-8`，带 UTF-8 BOM，Excel 直接打开不乱码），
文件名 `context_usage.csv`。

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `limit` | 1000 | 1~500 |
| `umo` | 空 | 只导出该会话 |
| `model` | 空 | 只导出该模型 |

这是**唯一**不是 JSON 的接口。要触发下载请用：

```js
bridge.download("export", { limit: 1000 }, "context_usage.csv");
```

### 4.9 `POST backfill`

从 AstrBot 的请求账本**重新拉取最近记录**，清空现有统计后按账本重建。

| 参数 | 默认 | 范围 | 说明 |
| --- | --- | --- | --- |
| `limit` | 500 | 10~5000 | 从账本最新一条往回取多少条 |

```js
const r = await bridge.apiPost("backfill", {});
// → { "restored": 290, "requests": 500, "available": 1300 }
```

| 字段 | 含义 |
| --- | --- |
| `restored` | 实际并入的请求数 |
| `requests` | 本次从账本读取的条数 |
| `available` | 账本里的记录总数 |

**为什么需要它**：定时同步只补「游标之后」的新请求，早期版本漏记的
tool loop 中间步骤永远补不回来。而 `POST reset` 只清统计、不动游标 ——
清完再同步依然补不回来，面板会一直空着。`backfill` 把这两件事合成一步：
清空 → 从账本按最新顺序重读 → 重建。

重复调用是**替换**不是叠加（幂等）。找不到账本时返回 400 并带明确文案。

### 4.10 `POST reset`

清空所有统计并立即落盘。无参数。

```js
await bridge.apiPost("reset", {});
// → { "status": "ok" }
```

**破坏性操作，前端必须先二次确认。**

### 4.11 `GET prefs`

读取面板偏好。

> **为什么偏好存在后端**：宿主用
> `<iframe sandbox="allow-scripts allow-forms allow-downloads">` 加载插件视图，
> **没有 `allow-same-origin`**，origin 是 opaque，视图里的 `localStorage`
> 一访问就抛 `SecurityError`。所以刷新间隔等设置必须存插件后端。

```json
{
  "prefs": { "interval": 3000, "auto": true, "scope": "", "model": "" }
}
```

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `interval` | int | 自动刷新间隔（毫秒），只能是 2000 / 3000 / 5000 / 10000 / 30000 |
| `auto` | bool | 是否开启自动刷新 |
| `scope` | string | 当前筛选的会话 umo；空串表示全部会话。未标记会话用 `__unmarked__` |
| `model` | string | 当前筛选的模型 key；空串表示全部模型 |
| `grain` | string | 图表粒度，`call`（按调用）/ `turn`（按轮次，默认） |

后端**总会返回合法值**：没存过、存坏了、字段非法，都会被收敛成默认值
（`3000` / `true` / `""` / `""` / `"turn"`）而不是报错。

### 4.12 `POST prefs/save`

保存面板偏好。请求体是上面的 `prefs` 对象，字段可省略。

```js
await bridge.apiPost("prefs/save", {
  interval: 10000,
  auto: true,
  scope: "aiocqhttp:FriendMessage:123456",
  model: "deepseek-flash",
});
// → { "status": "ok", "prefs": { ...收敛后的值 } }
```

非法字段会被静默修正（不是 400），响应里回带修正后的值。
前端可以据此判断后端实际接受了什么。

---

## 5. 派生指标口径（前端展示请对齐）

**命中率** = `input_cached ÷ input_total`。只看输入侧，输出 token 不参与。

**上下文长度** = `input_other + input_cached`，即这次请求真正送进模型的输入量。

**轮次命中率**按 token 加权，不是对每轮命中率求平均：

```
turn.hit_rate = turn.input_cached / turn.input_total
```

**上下文窗口**按优先级解析：

1. 插件配置 `model_context_limits`（手动映射，如 `deepseek-flash:1048576`）
2. provider 配置的 `max_context_tokens`（仅钩子路径能拿到）
3. AstrBot 内置模型元数据（models.dev）
4. 插件配置 `fallback_max_context_tokens`

**第 1 步是必需的**：`deepseek-flash`、`glm-4.6v-flash` 这类模型在 AstrBot
内置元数据和 provider 配置里都可能缺窗口值，解析出来是 0，占用率就全显示
`—`、进度条全空。回填出来的记录尤其依赖这一步（账本里没有窗口字段）。

四者都没有时 `context_limit = 0`，面板应显示绝对值 + `—`，
**不要**假装是 100%。

**筛选后的口径**：给了 `umo` / `model`，上面所有派生值都在**筛选范围内重算** ——
命中率 = 范围内 `input_cached ÷ 范围内 input_total`，不是把全局值原样返回。
会话 `calls` / `turns`、模型 `sessions` / `turns` 同理。
只有 `models` 列表例外，它永远是全量的（见 4.2）。

**`estimated = true` 的记录**：该次调用 provider 没回 usage，数字为本地估算
（与 AstrBot 内部 `EstimateTokenCounter` 同系数）。UI 上请至少给一个角标，
别和真实值混在一起。

### 5.1 `no_cache` —— 结构上不做缓存的模型

有些模型**本来就不支持 prompt cache**：免费模型、纯视觉模型等。它们的
`input_cached` 恒为 0，命中率恒为 0% —— 那是设计如此，**不是缓存失效**。

插件配置里可以把这类模型列进 `no_cache_models`（片段匹配，大小写无关）。
列进去之后：

| 位置 | 表现 |
| --- | --- |
| `hit_rate` | **分母不含这些调用**，不拉低整体命中率 |
| `totals.no_cache_calls` / `no_cache_input` | 单独报出有多少次、多少 token |
| `record.no_cache` / `series[].no_cache` / `models[].no_cache` | 置 `true` |
| `input_total` / `total_tokens` | **仍然计入**（用量不会被吞掉） |

为什么要这么做：以本机真实数据为例，一个免费视觉模型 34 次调用、7.5 万
token，占总量仅 0.11%，但它在最近 240 个折线点里占 18 个、最近 60 条明细里
占 12 条。不排除的话图表每 12 个点就扎一根 0% 的针、明细表五分之一是红色，
真正的低命中就被盖住了。

前端渲染建议：明细里显示「不计缓存」而非 `0.0%` 并**不要标红**；折线在这些
点处**断开**，另用小灰点表示「这里有一次调用但不参与命中率」。

---

## 6. 本地开发（不启动 AstrBot）

```bash
# 在插件根目录运行，默认 http://127.0.0.1:8765
python dev/mock_server.py
```

它会：

1. 用后端自己的 `monitor.py` 生成一份持续的假数据（数字口径、字段结构与真机完全一致）
2. 走真实的 `api.py` 处理逻辑返回 JSON
3. 把 `views/context-usage/` 当静态目录托管
4. 注入 `dev/mock/bridge-mock.js`，在非 AstrBot 环境下伪造 `window.AstrBotPluginView`，
   所以**前端代码一行都不用改**就能在浏览器里跑

打开 `http://127.0.0.1:8765/views/context-usage/index.html` 即可。

---

## 7. 视图接入检查清单

- [ ] 文件放在 `views/context-usage/index.html`（必须有 `index.html`，否则宿主不认）
- [ ] 资源用相对路径引用：`./app.js`、`./style.css`
- [ ] 颜色读 CSS 变量：`var(--astrbot-color-primary)` / `-surface` / `-border` /
      `-text` / `-text-secondary` / `-error`，暗色模式自动跟随
- [ ] bridge 用 `window.AstrBotPluginView || window.AstrBotPluginPage`
- [ ] endpoint 不带前导斜杠
- [ ] 阈值从 `meta.thresholds` / `overview.config` 读，不写死
- [ ] `estimated=true` 有视觉标记
- [ ] 清空统计前二次确认
- [ ] 空数据状态有兜底文案（新装插件时 `calls = 0`）
- [ ] 筛选参数下发到后端，不要在前端自己过滤（两处口径容易走偏）
- [ ] 模型下拉框用 `models[].key` 做 value，且**不能被筛选收窄**
- [ ] 会话下拉框用 `session_options`，**不能用 `sessions`**（后者是筛选结果）
- [ ] 记住的筛选目标失效时要有兜底（自动清除或提示），不能一直空着
- [ ] 不需要 `fetch`、不需要跨域、不需要鉴权头
