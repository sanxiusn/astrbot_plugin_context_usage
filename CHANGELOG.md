# Changelog

本文件记录本插件的发布版本与主要变更。

## [1.0.0] - 2026-12-15

首个正式发布版本。

### 核心功能

- 通过 `on_llm_request` / `on_llm_response` 钩子采集每次模型调用的
  `input_other` / `input_cached` / `output` 用量
- 三个统计维度：单会话上下文、全局缓存命中率、每轮对话缓存命中率
- 滚动窗口命中率（最近 20 次调用）
- provider 不返回 usage 时降级为本地估算，并在记录上标注「估算」
- 上下文窗口按 provider 配置 → 模型元数据 → 配置兜底 的顺序解析
- 统计数据持久化，支持定时落盘与退出时落盘

### 数据完整性

- 读取 AstrBot 请求账本 `chat_request_stats` 补齐钩子漏记的 tool loop 中间
  请求，账本以只读方式访问
- 账本与钩子记录按会话、时间及 token 指纹去重，重复同步不会重复计数
- 跳过无会话标识的系统调用，以及其他插件发起的旁路请求
- 支持从账本回填历史记录（`/ctx backfill` 与面板按钮），每个会话各保留最近
  `backfill_per_session` 条

### 缓存口径

- 命中率只统计输入侧，不计输出 token
- 支持配置「不做缓存的模型」（`no_cache_models`）：这类调用不计入命中率分母、
  明细显示「不计缓存」、趋势图断开折线，token 用量照常计入合计
- 记录上下文相对同会话上一条的变化，并标注缓存中断原因
  （已压缩 / 缓存过期 / 换模型 / 尾部截断）

### WebUI 面板

- 五张概览卡：全局命中率、最近 20 次命中率、最长上下文会话、累计调用 / 轮次、总 token
- canvas 双轴趋势图，支持按轮次 / 按调用两种粒度切换，带低命中阈值线与估算标记
- 会话上下文排行，占用率进度条带超限提示
- 会话 + 模型双筛选（取交集），指标卡、图表、明细与导出同步生效
- 逐次调用明细，支持「只看估算」过滤与分页
- 模型维度聚合：调用数、轮次数、会话数、token 用量与加权命中率
- 导出 CSV（UTF-8 BOM，跟随当前筛选）
- 自动刷新（2 / 3 / 5 / 10 / 30 秒可选），后台标签页自动暂停
- 刷新间隔、自动刷新开关、筛选条件存于插件后端，重开面板自动恢复
- 全部配色走宿主 CSS 变量，暗色模式自动跟随
- 键盘可达：焦点可见、Esc 关弹层、表头带 `scope`、`aria-live` 提示

### 指令

- `/ctx`、`/ctx top [N]`、`/ctx turn`、`/ctx backfill`、`/ctx panel`、
  `/ctx reset`、`/ctx help`

### 接口

- 13 个 Web API：`meta` / `overview` / `sessions` / `session` / `records` /
  `turns` / `models` / `series` / `export` / `prefs` / `prefs/save` /
  `backfill` / `reset`
- 除 `meta` / `models` / `prefs` / `backfill` / `reset` 外的读取接口均支持
  `umo` + `model` 双筛选
- 完整契约见 [`docs/API.md`](docs/API.md)

### 兼容性

- AstrBot `>= 4.5.7`
- Python 3.10+
- 无第三方依赖
