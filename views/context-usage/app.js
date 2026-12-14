/* 上下文与缓存观测面板
 *
 * 通信全部走 AstrBot 的插件视图 bridge：
 *   新版全局名 window.AstrBotPluginView，旧版 window.AstrBotPluginPage
 *
 * 不直接 fetch：宿主用受限 iframe 加载视图，直接请求拿不到 Dashboard 登录态。
 * endpoint 只写插件名之后的部分（不带前导斜杠），宿主负责补前缀。
 */

const bridgeOf = () => window.AstrBotPluginView || window.AstrBotPluginPage || null;

/** 允许的自动刷新间隔（毫秒），与 index.html 里的 option 保持同步 */
const INTERVAL_OPTIONS = [2000, 3000, 5000, 10000, 30000];
const DEFAULT_INTERVAL = 3000;

/** querySelector 简写。
 *
 * 必须定义在所有函数之前：boot() → applyPrefsToControls() 会在模块求值
 * 阶段就用到它，写成 const 放在后面会撞上暂时性死区（TDZ）。
 */
const $ = (sel) => document.querySelector(sel);

/* ================================================================ 状态 */
const state = {
  /** 最近一次 overview 快照 */
  snap: null,
  /** 阈值，初始给兜底值，拿到 meta/overview 后以后端为准 */
  thresholds: { low_hit_rate: 0.3, high_usage: 0.85 },
  /** 选中的会话；null 表示全部。注意它可能是空串（未标记会话） */
  scope: null,
  /** 是否选中了某个会话（用于区分「全部会话」与「未标记会话」，后者 umo 也是空串） */
  scopeActive: false,
  /** 选中的模型；null 表示全部。两个筛选可以同时生效（取交集） */
  model: null,
  auto: true,
  interval: DEFAULT_INTERVAL,
  /** 图表粒度：call = 一次调用一点，turn = 一轮对话一点。
   *  按轮次能把 tool loop 里「调工具那几步」的小输入低命中摊平，
   *  否则它们会在图上扎出一串噪声针，把整体趋势盖住。 */
  grain: "turn",
  loading: false,
  onlyEstimated: false,
  chart: null,
  /** 两个表格的分页状态：{ turn: {page,total}, record: {page,total} } */
  pages: {},
};

/* ================================================================ 偏好持久化
 *
 * 宿主把视图放在 <iframe sandbox="allow-scripts allow-forms allow-downloads">
 * 里，**没有 allow-same-origin** —— origin 是 opaque，localStorage 一访问就抛
 * SecurityError。所以偏好不能存浏览器，只能存插件后端（KV 存储落盘）。
 *
 * 读写流程：
 *   boot()  → GET  prefs           → 回填控件与 state
 *   用户改  → POST prefs/save      → 失败也不打断使用，仅提示一次
 */

async function loadPrefs() {
  try {
    const data = await call("prefs");
    const prefs = data?.prefs;
    if (!prefs || typeof prefs !== "object") return null;
    const interval = Number(prefs.interval);
    return {
      interval: INTERVAL_OPTIONS.includes(interval) ? interval : DEFAULT_INTERVAL,
      auto: typeof prefs.auto === "boolean" ? prefs.auto : true,
      scope: typeof prefs.scope === "string" ? prefs.scope : "",
      model: typeof prefs.model === "string" ? prefs.model : "",
      grain: prefs.grain === "call" ? "call" : "turn",
    };
  } catch {
    // 后端不可用（老版本 / 首次启动）：用默认值，不阻塞面板
    return null;
  }
}

let prefsSaveFailed = false;

async function savePrefs() {
  try {
    await call(
      "prefs/save",
      {
        interval: state.interval,
        auto: state.auto,
        // 存哨兵值而不是空串：空串在 prefs 里表示「没选会话」，
        // 而「未标记会话」是一个真实筛选，两者必须能区分。
        scope: state.scopeActive ? umoOptionValue(state.scope ?? "") : "",
        model: state.model || "",
        grain: state.grain,
      },
      "POST",
    );
    prefsSaveFailed = false;
  } catch (err) {
    // 只提示一次，避免自动刷新时刷屏
    if (!prefsSaveFailed) {
      prefsSaveFailed = true;
      toast(`设置未能保存：${err?.message || "后端不可用"}`, true);
    }
  }
}

/* ================================================================ 格式化 */
const NUM = new Intl.NumberFormat("zh-CN");

function num(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  return NUM.format(Math.round(n));
}

function compact(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  const abs = Math.abs(n);
  if (abs >= 1e8) return (n / 1e8).toFixed(2) + " 亿";
  if (abs >= 1e4) return (n / 1e4).toFixed(1) + " 万";
  return NUM.format(Math.round(n));
}

function pct(value, digits = 1) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  return (n * 100).toFixed(digits) + "%";
}

function clock(ts, withDate = false) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return "—";
  const d = new Date(n * 1000);
  const p = (x) => String(x).padStart(2, "0");
  const time = `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  return withDate ? `${p(d.getMonth() + 1)}-${p(d.getDate())} ${time}` : time;
}

function duration(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d) return `${d} 天 ${h} 小时`;
  if (h) return `${h} 小时 ${m} 分`;
  if (m) return `${m} 分`;
  return `${s} 秒`;
}

function clip(text, limit = 40) {
  const s = String(text ?? "").trim() || "—";
  return s.length <= limit ? s : s.slice(0, limit - 1) + "…";
}

function esc(text) {
  return String(text ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );
}

/** 会话标识的展示文案。
 *
 * 三种情况分别处理：
 *
 * 1. **空 umo**：provider 没上报会话标识（多见于部分 webchat / 网关）。
 *    显示成「未标记会话」，否则下拉框里会出现一个空白项。
 * 2. **webchat 一类带 ``!`` 的长 ID**：``webchat:FriendMessage:webchat!user!uuid``。
 *    末段是一长串 UUID，截尾 6 位时两个不同会话可能撞成一样的标签，
 *    用户会以为是重复项、且分不清点的是哪个。这里改为「用户 + 短哈希」。
 * 3. **普通数字/哈希 ID**：保留尾 6 位（够区分，也够短）。
 */
function umoLabel(umo) {
  const s = String(umo ?? "");
  if (!s) return "未标记会话";

  const parts = s.split(":");
  if (parts.length < 3) return clip(s, 40);

  const platform = parts[0];
  const kind = parts[1];
  const tail = parts[parts.length - 1];

  // 带 ! 分隔的复合 ID：取「用户名 + 末段短哈希」，可读且不撞车
  if (tail.includes("!")) {
    const bits = tail.split("!").filter(Boolean);
    const user = bits.length >= 2 ? bits[bits.length - 2] : "";
    const hash = bits[bits.length - 1] || "";
    const shortHash = hash.length > 4 ? hash.slice(0, 4) : hash;
    const label = user ? `${user}#${shortHash}` : shortHash;
    return `${platform}:${kind}:${label}`;
  }

  const shortTail = tail.length > 8 ? "…" + tail.slice(-6) : tail;
  return `${platform}:${kind}:${shortTail}`;
}

/* ================================================================ 提示 */
let toastTimer = null;

function toast(message, isError = false) {
  const node = $("#toast");
  if (!node) return;
  node.textContent = message;
  node.classList.toggle("err", Boolean(isError));
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    node.hidden = true;
  }, isError ? 5200 : 2400);
}

function showBanner(message) {
  const box = $("#banner");
  $("#banner-text").textContent = message;
  box.hidden = false;
}

function hideBanner() {
  $("#banner").hidden = true;
}

/* ================================================================ API */
async function waitForBridge(timeoutMs = 4000) {
  const started = Date.now();
  let bridge = bridgeOf();
  while (!bridge && Date.now() - started < timeoutMs) {
    await new Promise((r) => setTimeout(r, 60));
    bridge = bridgeOf();
  }
  return bridge;
}

async function call(endpoint, params, method = "GET") {
  const bridge = bridgeOf();
  if (!bridge) throw new Error("AstrBot 桥接未加载，请刷新页面");
  const fn = method === "POST" ? bridge.apiPost : bridge.apiGet;
  if (typeof fn !== "function") throw new Error("当前 AstrBot 版本不支持该调用");
  const data = await fn.call(bridge, endpoint, params || {});
  if (data && data.status === "error") throw new Error(data.message || "请求失败");
  return data;
}

/* ================================================================ 拉取 */
/** 当前筛选条件拼成接口参数；空值不传，保持 URL 干净。
 *
 * 「未标记会话」的 umo 是空串，但它仍是一个有效筛选 —— 所以这里按
 * ``scopeActive`` 判断要不要传，而不是看 ``scope`` 是否非空。
 */
function filterParams(extra = {}) {
  const params = { ...extra };
  if (state.scopeActive) params.umo = umoOptionValue(state.scope ?? "");
  if (state.model) params.model = state.model;
  return params;
}

/** 是否有任何筛选生效。
 *
 * 注意「未标记会话」的 umo 是空串，而「全部会话」也是空串 —— 两者只能靠
 * ``scopeActive`` 区分：它记录用户**是否选了**某个会话，而不是选了什么。
 */
function hasFilter() {
  return state.scopeActive || Boolean(state.model);
}

/** 筛选目标是否**确实不存在**了（会话被淘汰 / 模型不再使用）。
 *
 * 判据必须严格：只认「全量选项列表里找不到这个目标」。
 *
 * 早期版本用「筛出来 0 条」当判据，那是错的 —— 一个会话完全可能仍在列表里
 * 但当前保留窗口内没有记录（记录有 max_records 上限），这时把它弹回
 * 「全部会话」等于把用户的选择抢走，看起来就像「点了又跳回去」。
 *
 * 拿不到全量列表（老版本后端不返回 ``session_options``）时**不做判断**，
 * 宁可让用户自己点清除，也不要擅自改他的筛选。
 */
function staleScopeTarget(snap) {
  if (!state.scopeActive) return false;
  const options = snap?.session_options;
  if (!Array.isArray(options)) return false; // 没有全量列表，无从判断
  const target = state.scope ?? "";
  return !options.some((item) => String(item.umo ?? "") === target);
}

function staleModelTarget(snap) {
  if (!state.model) return false;
  const models = snap?.models;
  if (!Array.isArray(models)) return false;
  return !models.some((item) => (item.key || item.model || item.provider_id) === state.model);
}

async function refresh({ manual = false } = {}) {
  if (state.loading) return;
  state.loading = true;
  const refreshBtn = $("#btn-refresh");
  if (refreshBtn) refreshBtn.disabled = true;
  try {
    // 筛选条件交给后端算：指标卡、会话排行、明细、折线、轮次全部按同一口径
    // 聚合，前端不再自己过滤一遍（那样两处口径容易走偏）。
    state.snap = await call("overview", filterParams({ sessions: 60, records: 60 }));
    if (state.snap?.config) {
      state.thresholds = {
        low_hit_rate: Number(state.snap.config.low_hit_rate ?? 0.3),
        high_usage: Number(state.snap.config.high_usage ?? 0.85),
      };
    }
    // 只有「目标真的不在全量列表里」才自动清除，避免把用户的选择抢走。
    // 筛出 0 条不算 —— 会话可能仍在，只是当前保留窗口内没记录。
    const dropScope = staleScopeTarget(state.snap);
    const dropModel = staleModelTarget(state.snap);
    if (dropScope || dropModel) {
      if (dropScope) {
        state.scope = null;
        state.scopeActive = false;
      }
      if (dropModel) state.model = null;
      resetPages();
      savePrefs();
      state.snap = await call("overview", filterParams({ sessions: 60, records: 60 }));
      if (manual) toast("原筛选目标已不存在，已自动清除筛选");
    }
    hideBanner();
    render();
    if (manual) toast("已刷新");
  } catch (err) {
    const message = err?.message || "读取统计失败";
    if (manual) toast(message, true);
    else showBanner(`${message}（自动刷新会继续尝试）`);
  } finally {
    state.loading = false;
    if (refreshBtn) refreshBtn.disabled = false;
  }
}

/* ================================================================ 渲染 */
function render() {
  const snap = state.snap;
  if (!snap) return;
  const hasData = (snap.totals?.calls || 0) > 0;

  $("#empty").hidden = hasData;
  $("#kpis").hidden = !hasData;
  document.querySelectorAll(".panel").forEach((p) => {
    // 筛选区始终显示：没有数据时也要让用户知道筛选器的存在，
    // 而且清空统计后下拉框需要立即可见地变空。
    p.hidden = !hasData && p.id !== "filter-panel";
  });
  renderHeadline(snap, hasData);
  if (hasData) {
    renderKpis(snap);
    renderSessions(snap);
    renderRecords(snap);
    renderChart();
    renderFoot(snap);
  }
  // 空数据时也要刷新下拉框（清空后会立刻失去所有选项）
  renderScopeOptions();
  renderModelOptions();
  renderFilterSummary();
  updateScopeChip();
  // 图例与说明随筛选变化（全部会话 → 占比，单选会话 → 绝对 token），
  // 所以必须挂在 render 里。只在 setGrain 里调会让切换筛选后文案不动。
  syncGrainButtons();
}

function renderHeadline(snap, hasData) {
  const node = $("#headline");
  if (!hasData) {
    node.textContent = hasFilter()
      ? "当前筛选范围内没有调用记录"
      : "已连接，等待第一次模型调用";
    return;
  }
  const totals = snap.totals || {};
  const uptime = duration((snap.generated_at || 0) - (totals.started_at || 0));
  const bits = [
    `运行 ${uptime}`,
    `${num(totals.calls)} 次调用`,
    `${num(totals.turns)} 轮`,
    `${num(totals.sessions)} 个会话`,
  ];
  if (snap.persist === false) bits.push("仅内存");
  if (state.model) bits.push(`模型 ${state.model}`);
  if (state.scopeActive) bits.push("已筛选单个会话");
  node.textContent = bits.join(" · ");
}

function renderKpis(snap) {
  const totals = snap.totals || {};
  const sessions = snap.sessions || [];
  const busiest = sessions[0];
  const { low_hit_rate: lowHit, high_usage: highUsage } = state.thresholds;
  const recent = Number(snap.recent_hit_rate ?? 0);
  const global = Number(totals.hit_rate ?? 0);
  const estRatio = totals.calls ? (totals.estimated_calls || 0) / totals.calls : 0;

  const tone = (rate) => (rate >= lowHit * 1.6 ? "ok" : rate >= lowHit ? "" : "warn");
  const cards = [
    {
      label: "全局缓存命中率",
      value: pct(global),
      foot: totals.no_cache_calls
        ? `缓存 ${compact(totals.input_cached)} / 输入 ${compact(totals.input_total)} · 排除 ${num(totals.no_cache_calls)} 次不计缓存`
        : `缓存 ${compact(totals.input_cached)} / 输入 ${compact(totals.input_total)}`,
      tone: tone(global),
      title: `命中缓存的输入 token ÷ 全部输入 token（不含不做缓存的模型）`,
    },
    {
      label: "最近 20 次命中率",
      value: pct(recent),
      foot: recent >= global ? "高于累计均值" : "低于累计均值",
      tone: tone(recent),
      title: "滚动窗口，反映当前这一波的表现",
    },
    {
      label: "上下文最长的会话",
      value: busiest ? compact(busiest.context_tokens) : "—",
      foot: busiest
        ? `${umoLabel(busiest.umo)}${
            busiest.context_limit ? ` · 占 ${pct(busiest.usage_ratio)}` : ""
          }`
        : "—",
      tone:
        busiest && busiest.context_limit && busiest.usage_ratio >= highUsage
          ? "bad"
          : busiest && busiest.usage_ratio >= highUsage * 0.7
            ? "warn"
            : "",
      title: busiest ? busiest.umo : "",
    },
    {
      label: "累计调用 / 轮次",
      value: `${num(totals.calls)} / ${num(totals.turns)}`,
      foot: `${num(totals.sessions)} 个会话参与统计`,
      tone: "",
      title: "一次调用 = 一次模型请求；一轮 = 一条用户消息触发的全部调用",
    },
    {
      label: "总 token",
      value: compact(totals.total_tokens),
      foot: `输出 ${compact(totals.output_tokens)} · 估算 ${num(totals.estimated_calls)} 次`,
      tone: estRatio > 0.25 ? "warn" : "",
      title: `估算占比 ${pct(estRatio)}，估算值不是 provider 真实回传`,
    },
  ];

  $("#kpis").innerHTML = cards
    .map(
      (c) => `
      <article class="kpi ${c.tone}" title="${esc(c.title)}">
        <p class="kpi-label">${esc(c.label)}</p>
        <p class="kpi-value">${esc(c.value)}</p>
        <p class="kpi-foot" title="${esc(c.foot)}">${esc(c.foot)}</p>
      </article>`,
    )
    .join("");
}

function usageBar(ratio, limit, peak, raw, mixed) {
  if (!limit || limit <= 0) {
    return `<div class="usage unknown"><em>—</em></div>`;
  }
  const value = Math.max(0, Math.min(1, Number(ratio) || 0));
  const { high_usage: high } = state.thresholds;
  const cls = value >= high ? "hot" : value >= high * 0.7 ? "warm" : "";
  // 未裁剪的占用率 > 1，或峰值超过窗口 → 窗口配小了，占用率不准。
  // 这时进度条永远是「满」，看着像一直卡在阈值上，其实是配置问题。
  const rawOver = Number(raw || 0) > 1.0001;
  const peakOver = Number(peak || 0) > limit;
  const over = rawOver || peakOver;
  const notes = [];
  if (over) {
    notes.push(
      `峰值 ${num(Math.max(Number(peak || 0), Number(raw || 0) * limit))} 已超出窗口 ${num(
        limit,
      )}，请在插件配置的「模型上下文窗口」里改大`,
    );
  }
  if (mixed) {
    notes.push("该会话用过多个模型，占用率按最近一次的模型窗口算");
  }
  const note = notes.length ? `，${notes.join("；")}` : "";
  return `<div class="usage ${cls}${over ? " over" : ""}" title="占用率 ${pct(
    value,
    2,
  )}${note}"><i style="width:${(
    value * 100
  ).toFixed(1)}%"></i><em>${pct(value)}</em></div>`;
}

function renderSessions(snap) {
  const rows = snap.sessions || [];
  const body = $("#session-table tbody");
  const { low_hit_rate: lowHit } = state.thresholds;
  // 表格展示的是筛选范围内的会话（这是对的，它跟指标卡同口径）；
  // 但下拉框不能跟着收窄，那个用 session_options —— 见 renderScopeOptions。
  $("#sessions-count").textContent = rows.length
    ? `${hasFilter() ? "筛选范围内" : "共"} ${rows.length} 个`
    : "";

  if (!rows.length) {
    body.innerHTML = `<tr><td colspan="6" class="empty-cell">没有会话记录</td></tr>`;
    return;
  }

  body.innerHTML = rows
    .map((item) => {
      const hit = Number(item.hit_rate || 0);
      const active = state.scopeActive && (state.scope ?? "") === (item.umo ?? "");
      const ctx = item.context_limit
        ? `${num(item.context_tokens)} / ${compact(item.context_limit)}`
        : `${num(item.context_tokens)}`;
      return `
        <tr class="clickable ${active ? "active" : ""}" data-umo="${esc(item.umo)}"
            title="${esc(item.umo)}${item.last_estimated ? "（最近一次为估算值）" : ""}">
          <td class="mono clip">${esc(umoLabel(item.umo))}${
            item.last_estimated ? ' <span class="tag-est">估算</span>' : ""
          }</td>
          <td class="num">${ctx}</td>
          <td>${usageBar(item.usage_ratio, item.context_limit, item.peak_context_tokens, item.usage_ratio_raw, item.mixed_models)}</td>
          <td class="num muted">${num(item.peak_context_tokens)}</td>
          <td class="num ${hit < lowHit ? "low" : hit >= lowHit * 1.6 ? "good" : ""}">${pct(hit)}</td>
          <td class="num muted">${num(item.calls)}</td>
        </tr>`;
    })
    .join("");
}

/** 每页条数与当前页码（1 起）。表格数据来自 overview / session，翻页纯前端切分。 */
const PAGE_SIZE = 10;

function pageState(key) {
  if (!state.pages[key]) state.pages[key] = { page: 1, total: 0 };
  return state.pages[key];
}

/** 把页码钳制到合法范围，返回本页切片。 */
function paginate(key, rows) {
  const info = pageState(key);
  const totalPages = Math.max(1, Math.ceil(rows.length / PAGE_SIZE));
  info.total = totalPages;
  // 数据变少（清空 / 切换筛选）时把页码拉回最后一张有效页
  if (info.page > totalPages) info.page = totalPages;
  if (info.page < 1) info.page = 1;
  const start = (info.page - 1) * PAGE_SIZE;
  return {
    slice: rows.slice(start, start + PAGE_SIZE),
    page: info.page,
    totalPages,
    from: rows.length ? start + 1 : 0,
    to: Math.min(rows.length, start + PAGE_SIZE),
    count: rows.length,
  };
}

/** 渲染表格底部的分页条。 */
function renderPager(key, meta, unit) {
  const box = $(`#${key}-pager`);
  if (!box) return;
  if (meta.count <= PAGE_SIZE) {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }
  box.hidden = false;
  const disabledFirst = meta.page <= 1 ? "disabled" : "";
  const disabledLast = meta.page >= meta.totalPages ? "disabled" : "";
  box.innerHTML = `
    <span class="pager-info">第 ${meta.from}–${meta.to} 条，共 ${meta.count} ${unit}</span>
    <div class="pager-controls">
      <button class="btn pager-btn" data-page="first" ${disabledFirst} title="首页" aria-label="首页">«</button>
      <button class="btn pager-btn" data-page="prev" ${disabledFirst} title="上一页" aria-label="上一页">‹</button>
      <span class="pager-page" aria-live="polite">${meta.page} / ${meta.totalPages}</span>
      <button class="btn pager-btn" data-page="next" ${disabledLast} title="下一页" aria-label="下一页">›</button>
      <button class="btn pager-btn" data-page="last" ${disabledLast} title="末页" aria-label="末页">»</button>
    </div>`;
}

/** 分页按钮的点击处理，供两个表格共用。 */
function bindPager(key, rerender) {
  const box = $(`#${key}-pager`);
  if (!box) return;
  box.addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-page]");
    if (!btn || btn.disabled) return;
    const info = pageState(key);
    const action = btn.dataset.page;
    if (action === "first") info.page = 1;
    else if (action === "prev") info.page -= 1;
    else if (action === "next") info.page += 1;
    else if (action === "last") info.page = info.total;
    rerender();
  });
}

function renderRecords(snap) {
  const rows = (snap.records || []).slice().reverse();
  const filtered = state.onlyEstimated ? rows.filter((r) => r.estimated) : rows;
  const body = $("#record-table tbody");
  const { low_hit_rate: lowHit } = state.thresholds;
  const meta = paginate("record", filtered);

  $("#records-count").textContent = filtered.length
    ? `${hasFilter() ? "筛选范围内" : "最近"} ${filtered.length} 次调用`
    : "";

  if (!filtered.length) {
    body.innerHTML = `<tr><td colspan="10" class="empty-cell">${
      state.onlyEstimated ? "没有估算值的调用" : "没有调用明细"
    }</td></tr>`;
    renderPager("record", meta, "条");
    return;
  }

  body.innerHTML = meta.slice
    .map((item) => {
      const hit = Number(item.hit_rate || 0);
      const model = item.model || item.provider_id || "—";
      // 「上下文」这一列给**绝对值**：本次请求送进模型的输入 token 数，
      // 以及它占模型窗口多少。不显示百分比本身 —— 用户要看的是
      // 「这个对话现在攒到多少了」，百分比换算反而丢掉了那个信息。
      const ctxTotal = Number(item.context_tokens || 0);
      const ctxLimit = Number(item.context_limit || 0);
      const ctx = ctxLimit
        ? `${num(ctxTotal)} <span class="muted">/ ${compact(ctxLimit)}</span>`
        : num(ctxTotal);
      const ctxTitle = ctxLimit
        ? `本次请求输入 ${num(ctxTotal)} token，模型窗口 ${num(
            ctxLimit,
          )}，占 ${pct(ctxTotal / ctxLimit, 2)}`
        : `本次请求输入 ${num(ctxTotal)} token，窗口未知`;
      // 「输入」只显示未命中部分，「缓存」显示命中部分。
      // 两列相加才是完整输入，不能把含缓存的合计再和缓存并列，
      // 否则读者会加出双倍、误判用量（这是曾经的真实缺陷）。
      const other = Number(item.input_other || 0);
      const cached = Number(item.input_cached || 0);
      const inputTitle =
        `未命中 ${num(other)} + 命中 ${num(cached)} = 上下文 ${num(other + cached)}`;
      // 不缓存模型：命中率恒为 0 是设计如此，不能标红成「缓存有问题」
      const noCache = Boolean(item.no_cache);
      const hitCell = noCache
        ? `<td class="num muted" title="该模型结构上不做 prompt cache，命中率不参与统计">不计缓存</td>`
        : `<td class="num ${hit < lowHit ? "low" : hit >= lowHit * 1.6 ? "good" : ""}">${pct(hit)}</td>`;
      // 相对同会话上一条的上下文变化，以及缓存中断的归因。
      // 这一列解决的是「命中率突然掉到 5%，是过期了还是被压缩了」——
      // 两者处理方式完全不同：过期可以保活，压缩保活纯属浪费钱。
      const delta = item.context_delta;
      const change = contextChangeCell(item, delta);
      return `
        <tr title="${esc(item.umo)} · ${clock(item.ts, true)}">
          <td class="mono muted">${clock(item.ts)}</td>
          <td class="mono clip">${esc(umoLabel(item.umo))}</td>
          <td class="clip" title="${esc(model)}">${esc(clip(model, 20))}${
            noCache
              ? ' <span class="tag-nocache" title="该模型结构上不做 prompt cache，命中率恒为 0 属正常">不计缓存</span>'
              : item.estimated
                ? ' <span class="tag-est" title="provider 未回传 usage，数字为本地估算">估算</span>'
                : ""
          }</td>
          <td class="num muted">${num(item.step)}</td>
          <td class="num" title="${esc(inputTitle)}">${num(other)}</td>
          <td class="num">${num(cached)}</td>
          <td class="num">${num(item.output)}</td>
          ${hitCell}
          ${change}
          <td class="num" title="${esc(ctxTitle)}">${ctx}</td>
        </tr>`;
    })
    .join("");
  renderPager("record", meta, "条");
}

/** 「变化」单元格：上下文相对上一条的增减，以及它解释了哪种缓存中断。
 *
 * 三个必要区分：
 *
 * 1. **被压缩**：上下文大幅回落 + 命中率崩掉。缓存前缀被重写，保活救不了。
 * 2. **冷启动 / 过期**：上下文没怎么变却读不到缓存。这种**只有保活能救**。
 * 3. **尾部截断**：回落了但幅度不大、命中率还高。属于正常抖动，不标注。
 *
 * 把 1 和 2 混在一起说「命中率低」是没有指导意义的 —— 用户不知道该
 * 花钱保活还是该接受压缩。
 */
function contextChangeCell(item, delta) {
  const brk = item.cache_break;
  const gap = Number(item.gap_seconds || 0);
  const gapText =
    gap > 0
      ? gap >= 3600
        ? `空闲 ${(gap / 3600).toFixed(1)}h`
        : `空闲 ${Math.round(gap / 60)}min`
      : "";
  const prev = Number(item.prev_context_tokens || 0);

  if (delta === null || delta === undefined) {
    return `<td class="num muted" title="这是该会话在本窗口内的第一条记录，没有可比较的上一条">—</td>`;
  }
  const d = Number(delta);
  const cls = d < 0 ? "muted" : "muted";
  const sign = d > 0 ? "+" : "";
  const ratio = prev > 0 ? (d / prev) * 100 : 0;
  const value = `<span class="delta">${sign}${compact(d)}</span>`;

  let tag = "";
  let tip = `相对上一条 ${compact(prev)} → ${compact(prev + d)}（${sign}${Math.round(
    ratio,
  )}%）`;
  if (gap > 0) tip += `，${gapText}`;

  if (brk === "compressed") {
    tag = `<span class="tag-compress" title="${esc(
      tip + "；缓存前缀被重写，命中率必然崩掉。保活救不了这种失效。",
    )}">已压缩</span>`;
  } else if (brk === "cold") {
    tag = `<span class="tag-cold" title="${esc(
      tip + "；上下文基本没变却读不到缓存，属于过期或前缀变动。只有这种能被保活救回来。",
    )}">缓存过期</span>`;
  } else if (brk === "model_switch") {
    tag = `<span class="tag-cold" title="${esc(tip + "；换了模型，缓存不通用。")}">换模型</span>`;
  } else if (item.context_dropped) {
    // 回落够大但命中率没崩：尾部截断之类，前缀仍有效，不当作异常
    tag = `<span class="tag-trunc" title="${esc(
      tip + "；回落幅度不小，但缓存仍命中，说明只是尾部变化、前缀完好。",
    )}">尾部截断</span>`;
  }
  return `<td class="num ${cls}" title="${esc(tip)}">${value}${tag}</td>`;
}

function renderFoot(snap) {
  const cfg = snap.config || {};
  const totals = snap.totals || {};
  $("#foot").textContent =
    `v${snap.version || "?"} · 记录上限 ${num(cfg.max_records)} 条 · ` +
    `命中率低于 ${pct(state.thresholds.low_hit_rate, 0)} 标红 · ` +
    `占用率高于 ${pct(state.thresholds.high_usage, 0)} 标红` +
    (totals.no_cache_calls
      ? ` · ${num(totals.no_cache_calls)} 次调用来自不做缓存的模型，不计入命中率`
      : "") +
    (snap.persist === false ? " · 未开启持久化" : "");
}

/* ================================================================ 图表 */
const PAD = { left: 48, right: 52, top: 16, bottom: 26 };

function cssVar(name, fallback) {
  const value = getComputedStyle(document.documentElement)
    .getPropertyValue(name)
    .trim();
  return value || fallback;
}

function withAlpha(color, alpha) {
  const value = String(color || "").trim();
  if (value.startsWith("#")) {
    let hex = value.slice(1);
    if (hex.length === 3) hex = hex.split("").map((c) => c + c).join("");
    const int = parseInt(hex.slice(0, 6), 16);
    if (Number.isNaN(int)) return `rgba(60,150,202,${alpha})`;
    return `rgba(${(int >> 16) & 255},${(int >> 8) & 255},${int & 255},${alpha})`;
  }
  const match = value.match(/rgba?\(([^)]+)\)/);
  if (match) {
    const parts = match[1].split(",").map((p) => parseFloat(p));
    return `rgba(${parts[0] || 60},${parts[1] || 150},${parts[2] || 202},${alpha})`;
  }
  return `rgba(60,150,202,${alpha})`;
}

function chartPoints() {
  const snap = state.snap;
  // 按轮次取 series_by_turn，按调用取 series。两者都随筛选收窄，
  // 所以切换粒度不用重新请求。
  //
  // 注意必须判长度而不是用 `||`：空数组 `[]` 是 truthy，`series_by_turn || series`
  // 在轮次序列为空时会**静默返回空数组**，图直接不画了。这正是「切到按轮次
  // 后空白」的成因。
  const turnSeries = Array.isArray(snap?.series_by_turn) ? snap.series_by_turn : [];
  const callSeries = Array.isArray(snap?.series) ? snap.series : [];
  const raw = state.grain === "turn" && turnSeries.length ? turnSeries : callSeries;
  return raw
    .map((p) => ({
      ts: Number(p.ts) || 0,
      hit: Math.max(0, Math.min(1, Number(p.hit_rate) || 0)),
      ctx: Math.max(0, Number(p.context_tokens) || 0),
      // 每个点自己的窗口占比。多会话视图里绝对 token 不可比，改用这个。
      ctxRatio: Math.max(0, Math.min(1, Number(p.usage_ratio) || 0)),
      limit: Math.max(0, Number(p.context_limit) || 0),
      // 相对同会话上一条的上下文变化 + 缓存中断归因（后端 annotate_cache_breaks）
      delta: p.context_delta === null || p.context_delta === undefined
        ? null
        : Number(p.context_delta),
      prevCtx: Number(p.prev_context_tokens || 0),
      breakKind: p.cache_break || null,
      gap: Number(p.gap_seconds || 0),
      estimated: Boolean(p.estimated),
      noCache: Boolean(p.no_cache),
      firstStep: Boolean(p.first_step),
      calls: Number(p.calls || 0),
      umo: p.umo || "",
      model: p.model || "",
    }))
    .sort((a, b) => a.ts - b.ts);
}

/** 折线的「上下文」纵轴用哪个量纲。
 *
 * 单选一个会话时用绝对 token：同一个会话的窗口固定，绝对值直接可读，
 * 也方便对照「现在多少 / 窗口多少」。
 *
 * 全部会话时**必须**改用占比：每个会话的窗口不同（1M 的群聊和 64K 的
 * 视觉模型会话混在一起），把它们的绝对 token 画在同一根轴上，曲线的
 * 高低只反映「谁的窗口大」，不反映「谁更接近上限」—— 这就是那条曲线
 * 在全部会话模式下毫无价值的原因。
 */
function ctxAxisMode() {
  return state.scopeActive ? "tokens" : "ratio";
}

function renderChart() {
  const canvas = $("#chart");
  const empty = $("#chart-empty");
  if (!canvas) return;
  const points = chartPoints();
  // 「不计缓存」的点不画命中率线，所以要按可绘制的点数判断
  const drawable = points.filter((p) => !p.noCache);

  if (drawable.length < 2) {
    empty.hidden = false;
    empty.textContent =
      points.length >= 2
        ? "这些调用都来自不做缓存的模型，没有命中率可画"
        : state.grain === "turn"
          ? "轮次不足，至少需要两轮对话"
          : "数据不足，至少需要两次调用";
    canvas.style.visibility = "hidden";
    state.chart = null;
    $("#chart-tip").hidden = true;
    return;
  }
  empty.hidden = true;
  canvas.style.visibility = "visible";

  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const cssWidth = canvas.clientWidth || 800;
  const cssHeight = canvas.clientHeight || 240;
  if (canvas.width !== Math.round(cssWidth * dpr)) canvas.width = Math.round(cssWidth * dpr);
  if (canvas.height !== Math.round(cssHeight * dpr)) canvas.height = Math.round(cssHeight * dpr);

  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssWidth, cssHeight);

  const colorText = cssVar("--cu-muted", "#888");
  const colorGrid = cssVar("--cu-border", "#ddd");
  const colorHit = cssVar("--cu-primary", "#3c96ca");
  const colorCtx = cssVar("--cu-secondary", "#2f86bd");
  const colorWarn = cssVar("--cu-warn", "#d98324");
  const colorError = cssVar("--cu-error", "#f44336");

  const width = Math.max(40, cssWidth - PAD.left - PAD.right);
  const height = Math.max(40, cssHeight - PAD.top - PAD.bottom);
  const n = points.length;
  const xAt = (i) => PAD.left + (n === 1 ? width / 2 : (i / (n - 1)) * width);
  // 纵轴几何**永远**按「占各自窗口的比例」算，两种模式只差右轴刻度文案。
  //
  // 为什么单选会话也不按 max(points) 缩放：那样一个刚用到 20% 的会话会被
  // 拉满整张图，看着像快溢出了 —— 和 webchat 那个圆圈的口径也对不上。
  // 用窗口当分母，曲线高度就等于占用率，读法和圆圈一致。
  const axisMode = ctxAxisMode();
  const maxCtx = Math.max(1, ...points.map((p) => p.ctx));
  const axisLimit = points.reduce((acc, p) => (p.limit > 0 ? p.limit : acc), 0);
  const yHit = (v) => PAD.top + height - v * height;
  const ctxValue = (p) =>
    p.limit > 0 ? p.ctxRatio : Math.min(1, p.ctx / maxCtx);
  const yCtx = (v) => PAD.top + height - v * height;

  // 网格 + 左轴（命中率）
  ctx.font = "11px system-ui, -apple-system, sans-serif";
  ctx.lineWidth = 1;
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (let i = 0; i <= 4; i += 1) {
    const ratio = i / 4;
    const y = Math.round(PAD.top + height - ratio * height) + 0.5;
    ctx.strokeStyle = withAlpha(colorGrid, i === 0 ? 0.9 : 0.45);
    ctx.beginPath();
    ctx.moveTo(PAD.left, y);
    ctx.lineTo(PAD.left + width, y);
    ctx.stroke();
    ctx.fillStyle = colorText;
    ctx.fillText(`${Math.round(ratio * 100)}%`, PAD.left - 8, y);
  }

  // 右轴（上下文）
  // 纵轴几何固定是「占窗口的比例」，所以顶端永远是 100%。只有单选会话时
  // 才在下面标出窗口的绝对大小 —— 全部会话视图里各会话窗口不同，标任何
  // 一个具体数都会误导。
  ctx.textAlign = "left";
  ctx.fillStyle = withAlpha(colorCtx, 0.95);
  ctx.fillText("100%", PAD.left + width + 8, PAD.top + 6);
  if (axisMode === "tokens" && axisLimit > 0) {
    ctx.fillStyle = withAlpha(colorCtx, 0.7);
    ctx.textBaseline = "alphabetic";
    ctx.fillText(`窗口 ${compact(axisLimit)}`, PAD.left + width + 8, PAD.top + 20);
  }
  ctx.textBaseline = "middle";
  ctx.fillStyle = withAlpha(colorText, 0.8);
  ctx.fillText("0", PAD.left + width + 8, PAD.top + height);

  // 低命中阈值线
  const lowHit = state.thresholds.low_hit_rate;
  if (lowHit > 0 && lowHit < 1) {
    const y = Math.round(yHit(lowHit)) + 0.5;
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = withAlpha(colorError, 0.55);
    ctx.beginPath();
    ctx.moveTo(PAD.left, y);
    ctx.lineTo(PAD.left + width, y);
    ctx.stroke();
    ctx.setLineDash([]);
  }

  // 命中率面积 + 折线
  //
  // 「不计缓存」的模型（免费模型 / 纯视觉模型）命中率恒为 0，那是设计如此。
  // 如果照样连成线，每 12 个点就会往 0% 扎一根针，把真正的低命中盖掉 ——
  // 所以这些点**断开**，不参与连线，单独用小灰点标出来。
  const grad = ctx.createLinearGradient(0, PAD.top, 0, PAD.top + height);
  grad.addColorStop(0, withAlpha(colorHit, 0.34));
  grad.addColorStop(1, withAlpha(colorHit, 0.02));

  /** 连续的「参与命中率」点的分段下标。 */
  const segments = [];
  let current = [];
  points.forEach((p, i) => {
    if (p.noCache) {
      if (current.length) segments.push(current);
      current = [];
      return;
    }
    current.push(i);
  });
  if (current.length) segments.push(current);

  // 面积（每段单独闭合，断点处不互相连）
  for (const seg of segments) {
    if (seg.length < 2) continue;
    ctx.beginPath();
    seg.forEach((i, k) => {
      const x = xAt(i);
      const y = yHit(points[i].hit);
      if (k === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.lineTo(xAt(seg[seg.length - 1]), PAD.top + height);
    ctx.lineTo(xAt(seg[0]), PAD.top + height);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();
  }

  // 上下文长度（先画，压在下面）
  ctx.beginPath();
  points.forEach((p, i) => {
    const x = xAt(i);
    const y = yCtx(ctxValue(p));
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = withAlpha(colorCtx, 0.55);
  ctx.lineWidth = 1.5;
  ctx.lineJoin = "round";
  ctx.stroke();

  // 压缩点：曲线上那道断崖就是缓存被重写的地方。
  // 在断崖位置画一条竖虚线 + 一个小三角，比单看命中率掉下去更容易定位。
  points.forEach((p, i) => {
    if (p.breakKind !== "compressed") return;
    const x = Math.round(xAt(i)) + 0.5;
    ctx.setLineDash([3, 3]);
    ctx.strokeStyle = withAlpha(colorWarn, 0.6);
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x, PAD.top);
    ctx.lineTo(x, PAD.top + height);
    ctx.stroke();
    ctx.setLineDash([]);
    // 断崖顶部的小三角，指向「这里上下文掉下去了」
    ctx.beginPath();
    ctx.moveTo(x, PAD.top + 2);
    ctx.lineTo(x - 4, PAD.top + 9);
    ctx.lineTo(x + 4, PAD.top + 9);
    ctx.closePath();
    ctx.fillStyle = withAlpha(colorWarn, 0.85);
    ctx.fill();
  });

  // 命中率折线：只连「会做缓存」的点，断点处抬笔
  ctx.beginPath();
  for (const seg of segments) {
    seg.forEach((i, k) => {
      const x = xAt(i);
      const y = yHit(points[i].hit);
      if (k === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
  }
  ctx.strokeStyle = colorHit;
  ctx.lineWidth = 2;
  ctx.lineJoin = "round";
  ctx.stroke();

  // 不计缓存的点：小灰点，表示「这里有一次调用，但不参与命中率」
  ctx.fillStyle = withAlpha(colorText, 0.45);
  points.forEach((p, i) => {
    if (!p.noCache) return;
    ctx.beginPath();
    ctx.arc(xAt(i), PAD.top + height - 4, 2, 0, Math.PI * 2);
    ctx.fill();
  });

  // 低命中点分两种，视觉上要能区分：
  //   · first_step：这一轮以新上下文为主，缓存还没建起来 —— 正常现象，
  //     画成淡淡的小点，不要用「告警红」抢视线
  //   · 其它低命中：可能是缓存真出问题了，保持醒目
  points.forEach((p, i) => {
    if (p.noCache || p.hit >= lowHit) return;
    const x = xAt(i);
    const y = yHit(p.hit);
    if (p.firstStep) {
      ctx.beginPath();
      ctx.arc(x, y, 2.5, 0, Math.PI * 2);
      ctx.fillStyle = withAlpha(colorHit, 0.4);
      ctx.fill();
    } else {
      ctx.beginPath();
      ctx.arc(x, y, 3.2, 0, Math.PI * 2);
      ctx.fillStyle = colorError;
      ctx.fill();
    }
  });

  // 估算点标记
  points.forEach((p, i) => {
    if (!p.estimated) return;
    const x = xAt(i);
    const y = yHit(p.hit);
    ctx.beginPath();
    ctx.arc(x, y, 3.5, 0, Math.PI * 2);
    ctx.fillStyle = cssVar("--cu-surface", "#fff");
    ctx.fill();
    ctx.setLineDash([2, 2]);
    ctx.strokeStyle = colorWarn;
    ctx.lineWidth = 1.5;
    ctx.stroke();
    ctx.setLineDash([]);
  });

  // 时间轴
  ctx.textBaseline = "alphabetic";
  ctx.fillStyle = colorText;
  ctx.textAlign = "left";
  ctx.fillText(clock(points[0].ts, true), PAD.left, cssHeight - 8);
  ctx.textAlign = "right";
  ctx.fillText(clock(points[n - 1].ts, true), PAD.left + width, cssHeight - 8);
  if (n > 4) {
    ctx.textAlign = "center";
    ctx.fillText(
      clock(points[Math.floor((n - 1) / 2)].ts, true),
      PAD.left + width / 2,
      cssHeight - 8,
    );
  }

  state.chart = { points, xAt, width, height, cssWidth, cssHeight };
}

/* ------------------------------------------------------------ 悬停提示 */
function bindChartHover() {
  const canvas = $("#chart");
  const tip = $("#chart-tip");
  if (!canvas || !tip) return;

  const show = (event) => {
    const chart = state.chart;
    if (!chart) return;
    const rect = canvas.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const { points, xAt } = chart;
    let idx = 0;
    let best = Infinity;
    for (let i = 0; i < points.length; i += 1) {
      const dist = Math.abs(xAt(i) - x);
      if (dist < best) {
        best = dist;
        idx = i;
      }
    }
    const p = points[idx];
    tip.innerHTML = `
      <div class="tip-time">${clock(p.ts, true)}</div>
      ${
        p.noCache
          ? `<div class="tip-row"><span>命中率</span><span>不计缓存</span></div>`
          : `<div class="tip-row"><span>命中率</span><span>${pct(p.hit, 2)}</span></div>`
      }
      <div class="tip-row"><span>上下文</span><span>${
        p.limit
          ? `${num(p.ctx)} / ${compact(p.limit)} · ${pct(p.ctxRatio)}`
          : num(p.ctx)
      }</span></div>
      ${
        state.grain === "turn" && p.calls
          ? `<div class="tip-row"><span>本轮调用</span><span>${num(p.calls)} 次</span></div>`
          : ""
      }
      ${p.model ? `<div class="tip-row"><span>模型</span><span>${esc(clip(p.model, 18))}</span></div>` : ""}
      ${p.umo ? `<div class="tip-row"><span>会话</span><span>${esc(clip(umoLabel(p.umo), 18))}</span></div>` : ""}
      ${
        p.delta === null
          ? ""
          : `<div class="tip-row"><span>较上一条</span><span>${
              p.delta > 0 ? "+" : ""
            }${num(p.delta)}${
              p.prevCtx > 0
                ? ` (${((p.delta / p.prevCtx) * 100).toFixed(1)}%)`
                : ""
            }</span></div>`
      }
      ${
        p.breakKind === "compressed"
          ? `<div class="tip-note">这里发生了上下文压缩：缓存前缀被重写，命中率必然崩掉。保活救不了这种失效。</div>`
          : p.breakKind === "cold"
            ? `<div class="tip-note">缓存读不到但上下文基本没变：属于过期或前缀变动。只有这种能靠保活避免。</div>`
            : p.breakKind === "model_switch"
              ? `<div class="tip-note">换了模型，缓存不通用。</div>`
              : ""
      }
      ${p.noCache ? `<div class="tip-note">该模型结构上不做 prompt cache</div>` : ""}
      ${p.firstStep ? `<div class="tip-note">这一轮以新上下文为主，首次读这段前缀必然未命中</div>` : ""}
      ${p.estimated ? `<div class="tip-note">估算值：provider 未回传 usage</div>` : ""}
    `;
    tip.hidden = false;
    const tipWidth = tip.offsetWidth || 180;
    let left = x + 14;
    if (left + tipWidth > rect.width) left = x - tipWidth - 14;
    tip.style.left = `${Math.max(4, left)}px`;
    tip.style.top = `${Math.max(4, Math.min(60, (event.clientY - rect.top) - 10))}px`;
  };

  canvas.addEventListener("mousemove", show);
  canvas.addEventListener("mouseleave", () => {
    tip.hidden = true;
  });
  canvas.addEventListener("touchstart", (event) => {
    const touch = event.touches?.[0];
    if (touch) show(touch);
  }, { passive: true });
}

/* ================================================================ 交互 */
let timer = null;

function startAuto() {
  stopAuto();
  if (!state.auto || document.hidden) return;
  timer = setInterval(() => refresh(), state.interval);
}

function stopAuto() {
  if (timer) clearInterval(timer);
  timer = null;
}

function setScope(umo) {
  // 点击表格行切换筛选。umo 可能是空串（未标记会话），所以用 scopeActive
  // 记录「有没有在筛」，不能靠 scope 是否非空来判断。
  if (state.scopeActive && (state.scope ?? "") === umo) {
    state.scope = null;
    state.scopeActive = false;
  } else {
    state.scope = umo ?? "";
    state.scopeActive = true;
  }
  // 换了会话就换了一批明细，页码回到第一页
  resetPages();
  updateScopeChip();
  syncFilters();
  savePrefs();
  refresh();
}

/** 数据集合变了（切筛选 / 清空 / 换过滤）时把两个表的页码归位。 */
function resetPages() {
  state.pages = {};
}

function updateScopeChip() {
  const chip = $("#chart-scope");
  if (!hasFilter()) {
    chip.hidden = true;
    return;
  }
  chip.hidden = false;
  const bits = [];
  if (state.scopeActive) bits.push(umoLabel(state.scope ?? ""));
  if (state.model) bits.push(`模型 ${state.model}`);
  $("#chart-scope-text").textContent = bits.join(" · ");
}

/** 下拉框的会话选项来源。
 *
 * 必须是**全量**列表（overview.session_options），不能用 snap.sessions ——
 * 后者是筛选后的聚合结果，选中会话 A 之后里面就只剩 A，下拉框跟着只剩
 * 一个选项，想切到 B 必须先点「全部会话」。这是真实发生过的缺陷。
 */
function sessionOptionSource() {
  const snap = state.snap;
  return snap?.session_options || snap?.sessions || [];
}

/** 下拉框 / 接口里代表「空 umo」的哨兵值，必须与后端 payloads.UNMARKED_UMO 一致。
 *
 * 空 umo 是真实存在的会话（provider 没上报标识），但 ``<option value="">``
 * 已经被「全部会话」占了，直接传空串后端又会当成「不筛」。所以两端都用
 * 这个哨兵值，后端收到后换回空串再去匹配。
 */
const EMPTY_UMO_SENTINEL = "__unmarked__";

/** 后端返回的 umo → 下拉框 value / 接口参数。 */
function umoOptionValue(umo) {
  return umo ? umo : EMPTY_UMO_SENTINEL;
}

/** 下拉框 value → 内部 state.scope（空串表示未标记会话）。 */
function optionValueToUmo(value) {
  return value === EMPTY_UMO_SENTINEL ? "" : value;
}

/** 把会话列表灌进筛选下拉框，保留当前选中项。 */
function renderScopeOptions() {
  const select = $("#scope-select");
  if (!select) return;
  const sessions = sessionOptionSource();
  const current = state.scope ?? "";
  const currentValue = umoOptionValue(current);

  const options = ['<option value="">全部会话</option>'];
  for (const item of sessions) {
    const umo = String(item.umo ?? "");
    const value = esc(umoOptionValue(umo));
    const label = esc(umoLabel(umo));
    const hit = pct(item.hit_rate);
    options.push(`<option value="${value}">${label} · 命中 ${hit}</option>`);
  }
  // 选中的会话可能不在列表里（比如刚被淘汰），补一个占位项免得选中态丢失
  const present = sessions.some((s) => String(s.umo ?? "") === current);
  if (current !== "" && !present) {
    options.push(
      `<option value="${esc(umoOptionValue(current))}">${esc(umoLabel(current))}</option>`,
    );
  }
  select.innerHTML = options.join("");
  select.value = state.scopeActive ? currentValue : "";
  select.disabled = !sessions.length && !state.scopeActive;
}

/** 把模型用量列表灌进模型下拉框，保留当前选中项。
 *
 * 模型列表永远来自后端全量（overview.models），不随筛选收窄 —— 否则选中
 * 一个模型后下拉框里只剩它自己，想换一个就得先清除。
 */
function renderModelOptions() {
  const select = $("#model-select");
  if (!select) return;
  const models = state.snap?.models || [];
  const current = state.model || "";

  const options = ['<option value="">全部模型</option>'];
  for (const item of models) {
    const key = item.key || item.model || item.provider_id || "";
    if (!key) continue;
    const value = esc(key);
    const tokens = compact(item.total_tokens || 0);
    const hit = pct(item.hit_rate || 0);
    options.push(`<option value="${value}">${esc(key)} · ${tokens} · 命中 ${hit}</option>`);
  }
  // 之前存的模型可能已经不在最近记录里，补一个占位项免得选中态丢失
  if (current && !models.some((m) => (m.key || m.model || m.provider_id) === current)) {
    options.push(`<option value="${esc(current)}">${esc(current)}</option>`);
  }
  select.innerHTML = options.join("");
  select.value = current;
  select.disabled = !models.length && !current;
}

/** 两个下拉框的选中态与 state 对齐。 */
function syncFilters() {
  const scopeSelect = $("#scope-select");
  if (scopeSelect) {
    scopeSelect.value = state.scopeActive ? umoOptionValue(state.scope ?? "") : "";
  }
  const modelSelect = $("#model-select");
  if (modelSelect) modelSelect.value = state.model || "";
}

/** 筛选区的统计摘要：当前筛选范围内的命中率 / 上下文 / 占用率。 */
function renderFilterSummary() {
  const box = $("#filter-summary");
  if (!box) return;

  if (!hasFilter()) {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }

  const totals = state.snap?.totals || {};
  const { low_hit_rate: lowHit } = state.thresholds;
  const hit = Number(totals.hit_rate || 0);
  const hitCls = hit < lowHit ? "low" : hit >= lowHit * 1.6 ? "good" : "";
  const session = state.snap?.selected_session;
  const model = state.snap?.selected_model;

  const stats = [
    ["命中率", pct(hit, 2), hitCls],
    ["输入合计", num(totals.input_total), ""],
    ["缓存", num(totals.input_cached), ""],
    ["输出", num(totals.output_tokens), ""],
    ["调用", `${num(totals.calls)} 次 / ${num(totals.turns)} 轮`, ""],
    [
      "会话",
      state.scopeActive ? umoLabel(state.scope ?? "") : `${num(totals.sessions)} 个`,
      "",
    ],
  ];
  if (session?.context_tokens) {
    stats.splice(1, 0, ["上下文", num(session.context_tokens), ""]);
    const limit = Number(session.context_limit || 0);
    stats.splice(2, 0, [
      "占用率",
      limit > 0 ? pct(session.usage_ratio) : "—",
      "",
    ]);
  }
  if (model?.calls) {
    stats.push(["模型调用", `${num(model.calls)} 次`, ""]);
  }

  box.innerHTML = stats
    .map(
      ([label, value, cls]) => `
      <div class="filter-stat ${cls}">
        <span>${esc(label)}</span><strong>${esc(value)}</strong>
      </div>`,
    )
    .join("");
  box.hidden = false;
}

async function doExport() {
  try {
    const bridge = bridgeOf();
    if (!bridge || typeof bridge.download !== "function") {
      throw new Error("当前 AstrBot 版本不支持下载");
    }
    const params = filterParams({ limit: 500 });
    await bridge.download("export", params, "context_usage.csv");
    toast(hasFilter() ? "已开始下载（仅筛选范围内）" : "已开始下载 CSV");
  } catch (err) {
    toast(err?.message || "导出失败", true);
  }
}

async function doBackfill() {
  const btn = $("#btn-backfill");
  if (btn) btn.disabled = true;
  try {
    // 回填会清空并按账本重建，属于破坏性操作但可恢复（数据来自账本），
    // 所以不弹二次确认，只给一次明确的 toast。
    const result = await call("backfill", {}, "POST");
    const restored = Number(result?.restored || 0);
    if (restored > 0) {
      toast(
        `已回填 ${num(restored)} 条请求（账本共 ${num(result?.available || 0)} 条）`,
      );
    } else {
      toast("账本里没有可回填的记录", true);
    }
    resetPages();
    await refresh();
  } catch (err) {
    toast(err?.message || "回填失败", true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

function openModal() {
  const totals = state.snap?.totals || {};
  $("#modal-detail").textContent = totals.calls
    ? `当前累计 ${num(totals.calls)} 次调用、${num(totals.turns)} 轮、${num(
        totals.sessions,
      )} 个会话。`
    : "当前没有任何统计。";
  $("#modal").hidden = false;
  $("#modal-cancel").focus();
}

function closeModal() {
  $("#modal").hidden = true;
}

async function confirmReset() {
  closeModal();
  try {
    await call("reset", {}, "POST");
    state.scope = null;
    state.scopeActive = false;
    state.model = null;
    resetPages();
    updateScopeChip();
    syncFilters();
    savePrefs();
    toast("已清空统计");
    await refresh();
  } catch (err) {
    toast(err?.message || "清空失败", true);
  }
}

/** 切换图表粒度（按调用 / 按轮次），只重画不重新请求。 */
function setGrain(grain) {
  const next = grain === "call" ? "call" : "turn";
  if (state.grain === next) return;
  state.grain = next;
  syncGrainButtons();
  renderChart();
  savePrefs();
}

function syncGrainButtons() {
  document.querySelectorAll(".grain-btn").forEach((btn) => {
    const on = btn.dataset.grain === state.grain;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-pressed", on ? "true" : "false");
  });
  const note = $("#grain-note");
  if (note) {
    const grainText =
      state.grain === "turn"
        ? "按轮次：一轮对话一个点，命中率按该轮全部调用的 token 加权，调工具那几步的低命中不会单独扎针。"
        : "按调用：每一次模型请求一个点，能看清单次构成（同一轮里 tool loop 的多次调用会各占一个点）。";
    // 纵轴口径必须跟着说清楚：多会话视图里「上下文」是占比而不是 token。
    // 不说的话，读者会把占比当成 token 数去读。
    const axisText = state.scopeActive
      ? "「上下文」用绝对 token 数（同一会话窗口固定）。"
      : "因为各会话窗口不同，全部会话视图的「上下文」改用占各自窗口的百分比；想看绝对 token 请筛选单个会话。";
    note.textContent = `${grainText}${axisText}`;
  }
  const legendCtx = $("#legend-ctx");
  if (legendCtx) {
    legendCtx.textContent = state.scopeActive ? "上下文长度" : "上下文占比";
  }
}

function bind() {
  $("#btn-refresh").addEventListener("click", () => refresh({ manual: true }));
  $("#btn-backfill").addEventListener("click", doBackfill);
  $("#btn-export").addEventListener("click", doExport);
  $("#btn-reset").addEventListener("click", openModal);
  $("#modal-cancel").addEventListener("click", closeModal);
  $("#modal-confirm").addEventListener("click", confirmReset);
  $("#modal").addEventListener("click", (event) => {
    if (event.target === $("#modal")) closeModal();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !$("#modal").hidden) closeModal();
  });

  $("#banner-close").addEventListener("click", hideBanner);

  document.querySelectorAll(".grain-btn").forEach((btn) => {
    btn.addEventListener("click", () => setGrain(btn.dataset.grain));
  });
  $("#chart-scope-clear").addEventListener("click", () => {
    // 标签上的 ✕ 清掉全部筛选，和「清除」按钮一致
    if (!hasFilter()) return;
    state.scope = null;
    state.scopeActive = false;
    state.model = null;
    resetPages();
    updateScopeChip();
    syncFilters();
    savePrefs();
    refresh();
  });

  $("#auto").addEventListener("change", (event) => {
    state.auto = event.target.checked;
    savePrefs();
    if (state.auto) {
      refresh();
      startAuto();
    } else {
      stopAuto();
    }
  });

  $("#interval").addEventListener("change", (event) => {
    const picked = Number(event.target.value);
    state.interval = INTERVAL_OPTIONS.includes(picked) ? picked : DEFAULT_INTERVAL;
    savePrefs();
    startAuto();
    if (state.auto) refresh();
  });

  $("#only-estimated").addEventListener("change", (event) => {
    state.onlyEstimated = event.target.checked;
    // 过滤条件变了，页码回到第一页，否则可能停在一张空页上
    pageState("record").page = 1;
    if (state.snap) renderRecords(state.snap);
  });

  bindPager("record", () => {
    if (state.snap) renderRecords(state.snap);
  });

  $("#session-table tbody").addEventListener("click", (event) => {
    const row = event.target.closest("tr[data-umo]");
    if (row) setScope(row.dataset.umo);
  });

  const scopeSelect = $("#scope-select");
  if (scopeSelect) {
    scopeSelect.addEventListener("change", (event) => {
      const picked = event.target.value || "";
      state.scopeActive = picked !== "";
      state.scope = picked === "" ? null : optionValueToUmo(picked);
      resetPages();
      updateScopeChip();
      savePrefs();
      refresh();
    });
  }

  const modelSelect = $("#model-select");
  if (modelSelect) {
    modelSelect.addEventListener("change", (event) => {
      state.model = event.target.value || null;
      resetPages();
      updateScopeChip();
      savePrefs();
      refresh();
    });
  }

  const scopeClear = $("#btn-scope-clear");
  if (scopeClear) {
    scopeClear.addEventListener("click", () => {
      if (!hasFilter()) {
        toast("当前没有任何筛选");
        return;
      }
      state.scope = null;
      state.scopeActive = false;
      state.model = null;
      resetPages();
      updateScopeChip();
      syncFilters();
      savePrefs();
      refresh();
    });
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stopAuto();
    } else if (state.auto) {
      refresh();
      startAuto();
    }
  });

  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      if (state.snap) renderChart();
    }, 120);
  });

  bindChartHover();
}

/* ================================================================ 启动 */
function applyPrefsToControls() {
  const auto = $("#auto");
  const interval = $("#interval");
  if (auto) auto.checked = state.auto;
  if (interval) {
    // 选项里没有存下来的值时回退到默认项，避免 select 显示空白
    const value = String(state.interval);
    const options = Array.from(interval.options || []);
    const exists = options.some((opt) => opt.value === value);
    interval.value = exists ? value : String(DEFAULT_INTERVAL);
    if (!exists) state.interval = DEFAULT_INTERVAL;
  }
}

async function boot() {
  const prefs = await loadPrefs();
  if (prefs) {
    state.auto = prefs.auto;
    state.interval = prefs.interval;
    // 存下来的 scope 可能是哨兵值或空串：空串代表「未标记会话」这个筛选，
    // 只有真的空（null / 没存过）才是「全部会话」。
    const saved = prefs.scope;
    if (saved === EMPTY_UMO_SENTINEL) {
      state.scope = "";
      state.scopeActive = true;
    } else if (typeof saved === "string" && saved !== "") {
      state.scope = saved;
      state.scopeActive = true;
    } else {
      state.scope = null;
      state.scopeActive = false;
    }
    state.model = prefs.model || null;
    state.grain = prefs.grain || "turn";
  }
  applyPrefsToControls();
  bind();
  syncGrainButtons();
  updateScopeChip();
  renderScopeOptions();
  renderModelOptions();

  const bridge = await waitForBridge();
  if (!bridge) {
    showBanner("未能连接 AstrBot：桥接脚本未加载。请返回 WebUI 重新打开面板。");
    $("#headline").textContent = "未连接";
    return;
  }
  // 跟随宿主主题变量：宿主可能晚于首屏下发配色
  if (typeof bridge.onContext === "function") {
    bridge.onContext(() => {
      if (state.snap) renderChart();
    });
  }
  await refresh();
  startAuto();
}

boot();
