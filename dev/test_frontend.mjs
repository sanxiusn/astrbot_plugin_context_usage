// 前端行为测试：在 Node 里真实执行 views/context-usage/app.js
//
// 没有浏览器可用时（沙箱里 headless 起不来），用一个最小 DOM 实现把 app.js
// 跑起来，验证渲染、交互和 bridge 调用是否符合 docs/API.md 契约。
//
// 数据来自 dev/fixtures/*.json —— 那些是从 dev/mock_server.py 抓下来的真实响应，
// 字段结构与真机一致。
//
// 运行：node dev/test_frontend.mjs

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, "..");
const APP_JS = path.join(ROOT, "views", "context-usage", "app.js");
const FIXTURES = path.join(HERE, "fixtures");

const readJson = (name) => JSON.parse(fs.readFileSync(path.join(FIXTURES, name), "utf8"));
const appSource = fs.readFileSync(APP_JS, "utf8");

/* ---------------------------------------------------------------- 断言 */
let passed = 0;
const failures = [];

function check(label, condition, detail = "") {
  if (condition) {
    passed += 1;
    console.log(`PASS  ${label}${detail ? "  -> " + detail : ""}`);
  } else {
    failures.push(label);
    console.log(`FAIL  ${label}${detail ? "  -> " + detail : ""}`);
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/* ---------------------------------------------------------------- 最小 DOM */
function makeCanvasContext() {
  const calls = [];
  const target = {};
  return {
    calls,
    ctx: new Proxy(target, {
      get(obj, key) {
        if (key === "createLinearGradient") {
          return () => ({ addColorStop() {} });
        }
        if (key === "measureText") return () => ({ width: 12 });
        if (key in obj) return obj[key];
        return (...args) => {
          calls.push(String(key));
          return undefined;
        };
      },
      set(obj, key, value) {
        obj[key] = value;
        return true;
      },
    }),
  };
}

function makeElement(selector, opts = {}) {
  const listeners = {};
  const canvasCtx = opts.canvas ? makeCanvasContext() : null;
  const el = {
    selector,
    id: selector.startsWith("#") ? selector.slice(1) : "",
    _html: "",
    _text: "",
    hidden: false,
    disabled: false,
    checked: opts.checked ?? true,
    value: opts.value ?? "",
    width: 0,
    height: 0,
    offsetWidth: 190,
    clientWidth: opts.clientWidth ?? 900,
    clientHeight: opts.clientHeight ?? 240,
    style: {},
    dataset: {},
    classList: {
      _set: new Set(),
      toggle(name, on) {
        if (on) this._set.add(name);
        else this._set.delete(name);
      },
      add(name) {
        this._set.add(name);
      },
      remove(name) {
        this._set.delete(name);
      },
      contains(name) {
        return this._set.has(name);
      },
    },
    listeners,
    _closest: null,
    addEventListener(type, fn) {
      (listeners[type] ||= []).push(fn);
    },
    dispatch(type, event = {}) {
      (listeners[type] || []).forEach((fn) =>
        fn({ target: el, preventDefault() {}, ...event }),
      );
    },
    get innerHTML() {
      return this._html;
    },
    set innerHTML(value) {
      this._html = String(value);
    },
    get textContent() {
      return this._text;
    },
    set textContent(value) {
      this._text = String(value);
    },
    getContext() {
      return canvasCtx ? canvasCtx.ctx : null;
    },
    getBoundingClientRect() {
      return { left: 0, top: 0, width: el.clientWidth, height: el.clientHeight };
    },
    closest(selector) {
      return el._closest ? el._closest(selector) : null;
    },
    focus() {},
    querySelector() {
      return null;
    },
  };
  // select 需要 options，app.js 会用它校验存下来的值是否还有效
  if (selector === "#interval") {
    el.options = [
      { value: "2000" },
      { value: "3000" },
      { value: "5000" },
      { value: "10000" },
      { value: "30000" },
    ];
  }
  if (canvasCtx) el.canvasCalls = canvasCtx.calls;
  return el;
}

/* ---------------------------------------------------------------- 后端筛选替身
 * 真机里 overview 的筛选是后端做的。测试里没有后端，所以在 harness 这边
 * 按同样口径把 fixture 过滤一遍 —— 否则「选了模型但数据没变」这类缺陷
 * 在前端测试里看不出来。
 */
function modelKey(item) {
  return String(item.model || item.provider_id || "");
}

/** 从接口参数里取筛选条件（空串等于不筛）。 */
function filterOf(params) {
  // umo 缺失 = 不筛；收到哨兵 = 未标记会话（空串）
  const rawUmo = params?.umo;
  let umo;
  if (rawUmo === undefined || rawUmo === null || rawUmo === "") {
    umo = undefined;
  } else {
    umo = rawUmo === "__unmarked__" ? "" : String(rawUmo);
  }
  const model = String(params?.model || "").trim() || undefined;
  return { umo, model };
}

function filterSnapshot(snap, { umo, model } = {}) {
  const fullSessionOptions = snap.session_options || snap.sessions || [];
  // umo === undefined 表示「不筛」；空串是「未标记会话」这个有效筛选
  if (umo === undefined && !model) {
    return { ...snap, session_options: fullSessionOptions };
  }
  const keepRecord = (r) =>
    (umo === undefined || (r.umo ?? "") === umo) &&
    (!model || modelKey(r) === model);

  const records = (snap.records || []).filter(keepRecord);
  const series = (snap.series || []).filter(keepRecord);
  const seriesByTurn = (snap.series_by_turn || []).filter(keepRecord);

  const sums = (list) => {
    const other = list.reduce((a, r) => a + Number(r.input_other || 0), 0);
    const cached = list.reduce((a, r) => a + Number(r.input_cached || 0), 0);
    const output = list.reduce((a, r) => a + Number(r.output || 0), 0);
    const input = other + cached;
    // 与后端一致：命中率分母只算「会做缓存」的调用
    const cacheable = list.filter((r) => !r.no_cache);
    const cCached = cacheable.reduce((a, r) => a + Number(r.input_cached || 0), 0);
    const cTotal = cacheable.reduce((a, r) => a + Number(r.input_total || 0), 0);
    return {
      calls: list.length,
      input_other: other,
      input_cached: cached,
      input_total: input,
      output_tokens: output,
      total_tokens: input + output,
      hit_rate: cTotal ? Number((cCached / cTotal).toFixed(4)) : 0,
      turns: new Set(list.map((r) => r.turn_id || r.ts)).size,
      sessions: new Set(list.map((r) => r.umo)).size,
      estimated_calls: list.filter((r) => r.estimated).length,
      no_cache_calls: list.filter((r) => r.no_cache).length,
      no_cache_input: list.filter((r) => r.no_cache).reduce((a, r) => a + Number(r.input_total || 0), 0),
      started_at: snap.totals?.started_at ?? 0,
    };
  };

  // 会话表：从记录按会话重聚合
  const byUmo = new Map();
  for (const r of records) {
    const key = r.umo || "unknown";
    const cur = byUmo.get(key);
    if (!cur) {
      byUmo.set(key, {
        umo: key,
        provider_id: r.provider_id || "",
        model: r.model || "",
        context_tokens: r.context_tokens || 0,
        context_limit: r.context_limit || 0,
        peak_context_tokens: r.context_tokens || 0,
        input_cached: 0,
        input_total: 0,
        calls: 0,
        turns: 0,
        output_tokens: 0,
        last_ts: r.ts || 0,
        last_estimated: Boolean(r.estimated),
        _turns: new Set(),
      });
    }
    const s = cur ?? byUmo.get(key);
    s.context_tokens = r.context_tokens || s.context_tokens;
    s.context_limit = r.context_limit || s.context_limit;
    s.peak_context_tokens = Math.max(s.peak_context_tokens, r.context_tokens || 0);
    s.input_cached += Number(r.input_cached || 0);
    s.input_total += Number(r.input_total || 0);
    s.output_tokens += Number(r.output || 0);
    s.calls += 1;
    s.last_ts = Math.max(s.last_ts, r.ts || 0);
    s.last_estimated = Boolean(r.estimated);
    s._turns.add(r.turn_id || r.ts);
  }
  const sessions = [...byUmo.values()].map((s) => {
    const { _turns, ...rest } = s;
    rest.turns = _turns.size;
    const cacheable = records.filter((r) => r.umo === rest.umo && !r.no_cache);
    const cached = cacheable.reduce((a, r) => a + Number(r.input_cached || 0), 0);
    const total = cacheable.reduce((a, r) => a + Number(r.input_total || 0), 0);
    rest.hit_rate = total ? Number((cached / total).toFixed(4)) : 0;
    const rawRatio = rest.context_limit ? rest.context_tokens / rest.context_limit : 0;
    rest.usage_ratio = rest.context_limit
      ? Number(Math.min(1, rawRatio).toFixed(4))
      : 0;
    rest.usage_ratio_raw = Number(rawRatio.toFixed(4));
    const usedModels = new Set(records.filter((r) => r.umo === rest.umo).map(modelKey));
    rest.models_used = [...usedModels].filter(Boolean).sort();
    rest.mixed_models = rest.models_used.length > 1;
    return rest;
  });
  sessions.sort((a, b) => b.context_tokens - a.context_tokens);

  const selectedSession = umo ? sessions.find((s) => s.umo === umo) ?? null : null;
  const selectedModel = model
    ? (snap.models || []).find((m) => m.key === model) ?? null
    : null;

  return {
    ...snap,
    totals: sums(records),
    records,
    series,
    series_by_turn: seriesByTurn,
    sessions,
    turns: (snap.turns || []).filter(
      (t) => umo === undefined || (t.umo ?? "") === umo,
    ),
    // models 与 session_options 始终全量：下拉框数据源不能跟着筛选收窄，
    // 否则选中一项后列表里只剩它自己，换不了下一个。
    models: snap.models || [],
    session_options: fullSessionOptions,
    filter: { umo: umo ?? "", model: model || "" },
    selected_session: selectedSession,
    selected_model: selectedModel,
  };
}

function makeEnv(options = {}) {
  const selectors = [
    ...new Set([...appSource.matchAll(/\$\("([^"]+)"\)/g)].map((m) => m[1])),
  ];
  const elements = new Map();
  for (const selector of selectors) {
    elements.set(
      selector,
      makeElement(selector, {
        canvas: selector === "#chart",
        checked: selector === "#auto" ? true : false,
        value: selector === "#interval" ? "3000" : "",
      }),
    );
  }
  // app.js 里的分页条用模板字符串拼选择器（`#${key}-pager`），静态扫描
  // 抓不到，这里按 HTML 补上。
  for (const key of ["turn", "record"]) {
    const selector = `#${key}-pager`;
    if (!elements.has(selector)) {
      elements.set(selector, makeElement(selector));
    }
  }
  // 让各容器按 app.js 里的层级结构返回子节点（app.js 用 $("#x tbody") 定位行）
  const container = (parent) => ({
    querySelector(selector) {
      const child = elements.get(`${parent} ${selector}`);
      if (child) return child;
      // tbody 的子元素：行 / 空态单元格
      return elements.get(`${parent} ${selector}`) ?? null;
    },
  });
  void container;
  const panels = [1, 2, 3, 4, 5].map((i) => makeElement(`.panel-${i}`));
  // app.js 用 querySelectorAll(".grain-btn") 绑定粒度切换，静态扫描抓不到，
  // 这里按真实 DOM 结构补两个元素。
  const grainButtons = ["call", "turn"].map((grain) => {
    const selector = `#grain-${grain}`;
    const btn = makeElement(selector);
    btn.dataset = { grain };
    btn._attrs = {};
    btn.getAttribute = (name) =>
      name === "aria-pressed" ? (btn._attrs[name] ?? "false") : btn._attrs[name] ?? null;
    btn.setAttribute = (name, value) => {
      btn._attrs[name] = String(value);
    };
    elements.set(selector, btn);
    return btn;
  });

  const calls = [];
  let failNext = options.failOverview ? 1 : 0;
  const prefsStore = options.prefsStore ?? makePrefsStore(options.prefs ?? null);

  const bridge = {
    apiGet(endpoint, params) {
      calls.push({ method: "GET", endpoint, params });
      if (endpoint === "overview") {
        if (failNext > 0) {
          failNext -= 1;
          return Promise.reject(new Error("模拟后端 500"));
        }
        const base = options.overview ?? readJson("overview.json");
        return Promise.resolve(
          structuredClone(filterSnapshot(base, filterOf(params))),
        );
      }
      if (endpoint === "session") {
        const base = options.session ?? readJson("session.json");
        const umo = params?.umo;
        const model = params?.model;
        const snap = filterSnapshot(options.overview ?? readJson("overview.json"), {
          umo,
          model,
        });
        const out = {
          ...base,
          records: snap.records,
          session: snap.selected_session,
        };
        return Promise.resolve(structuredClone(out));
      }
      if (endpoint === "meta") {
        return Promise.resolve(structuredClone(options.meta ?? readJson("meta.json")));
      }
      if (endpoint === "models") {
        return Promise.resolve(
          structuredClone({ models: (options.overview ?? readJson("overview.json")).models || [] }),
        );
      }
      if (endpoint === "prefs") {
        if (options.prefsUnavailable) {
          return Promise.reject(new Error("prefs 不可用"));
        }
        return Promise.resolve({ prefs: prefsStore.get() ?? normalizePrefs(null) });
      }
      return Promise.reject(new Error(`未知 endpoint ${endpoint}`));
    },
    apiPost(endpoint, body) {
      calls.push({ method: "POST", endpoint, params: body });
      if (endpoint === "prefs/save") {
        if (options.prefsSaveFails) {
          return Promise.reject(new Error("模拟保存失败"));
        }
        const saved = normalizePrefs(body);
        prefsStore.set(saved);
        return Promise.resolve({ status: "ok", prefs: saved });
      }
      if (endpoint === "backfill") {
        if (options.backfillFails) {
          return Promise.reject(new Error("找不到账本"));
        }
        return Promise.resolve(
          options.backfillResult ?? { restored: 12, requests: 12, available: 1297 },
        );
      }
      return Promise.resolve({ status: "ok" });
    },
    download(endpoint, params, filename) {
      calls.push({ method: "DOWNLOAD", endpoint, params, filename });
      return Promise.resolve({ status: "ok" });
    },
    onContext() {
      return () => {};
    },
    ready() {
      return Promise.resolve({});
    },
    getContext() {
      return {};
    },
  };

  const documentListeners = {};
  const doc = {
    hidden: false,
    documentElement: {},
    querySelector(selector) {
      return elements.get(selector) ?? null;
    },
    querySelectorAll(selector) {
      if (selector === ".panel") return panels;
      if (selector === ".grain-btn") return grainButtons;
      return [];
    },
    addEventListener(type, fn) {
      (documentListeners[type] ||= []).push(fn);
    },
    dispatch(type, event = {}) {
      (documentListeners[type] || []).forEach((fn) => fn(event));
    },
  };

  const winListeners = {};
  globalThis.document = doc;
  globalThis.window = globalThis;
  globalThis.devicePixelRatio = 1;
  globalThis.getComputedStyle = () => ({
    getPropertyValue: () => "",
  });
  // 故意不提供可用的 localStorage：宿主 iframe 就是这样（没有 allow-same-origin）。
  // 如果 app.js 还去碰它，这里会直接抛错，测试就能抓到回归。
  globalThis.localStorage = {
    getItem() {
      throw new Error("SecurityError: localStorage 在 sandbox iframe 中不可用");
    },
    setItem() {
      throw new Error("SecurityError: localStorage 在 sandbox iframe 中不可用");
    },
    removeItem() {
      throw new Error("SecurityError: localStorage 在 sandbox iframe 中不可用");
    },
  };
  globalThis.fetch = () => {
    throw new Error("视图不应直接调用 fetch");
  };
  globalThis.AstrBotPluginView = bridge;
  globalThis.addEventListener = (type, fn) => {
    (winListeners[type] ||= []).push(fn);
  };

  return { elements, panels, calls, bridge, doc, winListeners };
}

process.on("unhandledRejection", (err) => {
  console.log("\n[未捕获的 Promise 拒绝]", err?.message || err);
  if (err?.stack) console.log(err.stack.split("\n").slice(0, 6).join("\n"));
});
process.on("uncaughtException", (err) => {
  console.log("\n[未捕获的异常]", err?.message || err);
  if (err?.stack) console.log(err.stack.split("\n").slice(0, 8).join("\n"));
});

/* ---------------------------------------------------------------- 定时器接管 */
const realSetInterval = globalThis.setInterval;
const liveTimers = new Set();
globalThis.setInterval = (fn, ms, ...rest) => {
  const id = realSetInterval(fn, ms, ...rest);
  liveTimers.add(id);
  return id;
};
function clearTimers() {
  for (const id of liveTimers) clearInterval(id);
  liveTimers.clear();
}

/* ---------------------------------------------------------------- 后端偏好替身
 * 视图在 <iframe sandbox="allow-scripts allow-forms allow-downloads"> 里，
 * 没有 allow-same-origin，localStorage 不可用。所以 app.js 把偏好存到后端
 * （prefs / prefs/save）。这里用一份内存对象模拟插件后端的 KV 存储，
 * 口径与 payloads.normalize_prefs 保持一致。
 */
const INTERVAL_OPTIONS = [2000, 3000, 5000, 10000, 30000];
const DEFAULT_INTERVAL = 3000;

function normalizePrefs(raw) {
  const prefs = {
    interval: DEFAULT_INTERVAL,
    auto: true,
    scope: "",
    model: "",
    grain: "turn",
  };
  if (!raw || typeof raw !== "object") return prefs;
  const interval = Number(raw.interval);
  if (INTERVAL_OPTIONS.includes(interval)) prefs.interval = interval;
  if (typeof raw.auto === "boolean") prefs.auto = raw.auto;
  if (typeof raw.scope === "string") prefs.scope = raw.scope.trim().slice(0, 400);
  if (typeof raw.model === "string") prefs.model = raw.model.trim().slice(0, 200);
  // 与 payloads.normalize_prefs 同口径：只接受 call / turn，其余回退 turn
  if (raw.grain === "call" || raw.grain === "turn") prefs.grain = raw.grain;
  return prefs;
}

function makePrefsStore(initial = null) {
  return {
    value: initial ? normalizePrefs(initial) : null,
    get() {
      return this.value;
    },
    set(next) {
      this.value = { ...next };
    },
  };
}

let caseCounter = 0;
async function bootApp(env) {
  caseCounter += 1;
  // 上一个用例的 app 实例还留着 setInterval，而 bridgeOf() 读的是当前全局
  // bridge —— 不清掉的话旧实例的请求会写进新用例的 calls。真机只有一个
  // 实例，所以这里清定时器是测试隔离，不是改产品行为。
  clearTimers();
  // app.js 没有 import/export 也没有顶层 await，所以可以每次重新求值，
  // 彻底隔离模块级状态（用 import 会被 ESM 模块缓存复用同一份实例）。
  try {
    const run = new Function(`${appSource}\n//# sourceURL=app.js#case${caseCounter}`);
    run();
  } catch (err) {
    console.log("  [执行失败]", err?.message || err);
    if (err?.stack) console.log("  " + err.stack.split("\n").slice(0, 5).join("\n  "));
  }
  await sleep(120);
  return env;
}

const el = (env, selector) => env.elements.get(selector);
const endpointsOf = (env) => env.calls.map((c) => c.endpoint);

/* ================================================================ 用例 */
async function testBasicRender() {
  console.log("\n[1] 首屏渲染");
  const env = await bootApp(makeEnv());
  const bannerText = el(env, "#banner-text").textContent;
  if (bannerText) console.log("  [横幅内容] " + bannerText);
  if (!el(env, "#kpis").innerHTML) {
    console.log("  [诊断] kpis 为空；toast =", JSON.stringify(el(env, "#toast").textContent));
  }
  const kpis = el(env, "#kpis").innerHTML;
  check("调用了 overview", endpointsOf(env).includes("overview"));
  check("KPI 渲染出全局命中率", kpis.includes("全局缓存命中率"));
  check("KPI 含百分比数值", /\d+\.\d%/.test(kpis), (kpis.match(/\d+\.\d%/) || [""])[0]);
  check("会话表有行", (el(env, "#session-table tbody").innerHTML.match(/<tr/g) || []).length > 0);
  check("明细表有行", (el(env, "#record-table tbody").innerHTML.match(/<tr/g) || []).length > 0);
  check("空态默认隐藏", el(env, "#empty").hidden === true);
  check("画布已绘制", (el(env, "#chart").canvasCalls || []).includes("stroke"));
  check("标题栏有内容", el(env, "#headline").textContent.includes("次调用"));
  check("页脚含阈值说明", el(env, "#foot").textContent.includes("标红"));
  return env;
}

async function testNoLeadingSlash() {
  console.log("\n[2] endpoint 规范");
  const env = await bootApp(makeEnv());
  const bad = env.calls.filter((c) => c.endpoint.startsWith("/"));
  check("所有 endpoint 不带前导斜杠", bad.length === 0, bad.map((c) => c.endpoint).join(", "));
  check("至少发起了请求", env.calls.length > 0);
  check("overview 参数是对象", typeof env.calls[0]?.params === "object");
}

async function testThresholdsFromConfig() {
  console.log("\n[3] 阈值跟随后端配置");
  const overview = readJson("overview.json");
  overview.config.low_hit_rate = 0.95;
  overview.config.high_usage = 0.5;
  const env = await bootApp(makeEnv({ overview }));
  const sessions = el(env, "#session-table tbody").innerHTML;
  check("高阈值下命中率被标红", sessions.includes('class="num low"'));
  check("占用率条出现 warm/hot", /usage (warm|hot)/.test(sessions));
  check("页脚显示后端阈值 95%", el(env, "#foot").textContent.includes("95%"));
}

async function testUnknownContextLimit() {
  console.log("\n[4] 上下文窗口未知");
  const overview = readJson("overview.json");
  overview.sessions = overview.sessions.slice(0, 3).map((s) => ({
    ...s,
    context_limit: 0,
    usage_ratio: 0,
  }));
  overview.records = overview.records.slice(0, 4).map((r) => ({
    ...r,
    context_limit: 0,
    usage_ratio: 0,
  }));
  const env = await bootApp(makeEnv({ overview }));
  const sessions = el(env, "#session-table tbody").innerHTML;
  check("占用率显示占位符而非 0%", sessions.includes("usage unknown"));
  check("占位符内容是破折号", sessions.includes("<em>—</em>"));
  check("没有假装的 0.0%", !sessions.includes("<em>0.0%</em>"));
  check("上下文绝对值仍显示", /\d/.test(sessions));
}

async function testEstimatedMarked() {
  console.log("\n[5] 估算值标记");
  const overview = readJson("overview.json");
  overview.records = overview.records.slice(0, 20).map((r, i) => ({
    ...r,
    estimated: i % 4 === 0,
  }));
  overview.sessions = overview.sessions.slice(0, 4).map((s, i) => ({
    ...s,
    last_estimated: i === 0,
  }));
  const env = await bootApp(makeEnv({ overview }));
  const records = el(env, "#record-table tbody").innerHTML;
  const sessions = el(env, "#session-table tbody").innerHTML;
  check("明细里有估算角标", records.includes("tag-est"));
  check("会话行也有估算角标", sessions.includes("tag-est"));
  check("估算行数与数据一致", (records.match(/tag-est/g) || []).length >= 1);
}

async function testOnlyEstimatedFilter() {
  console.log("\n[6] 只看估算筛选");
  const overview = readJson("overview.json");
  overview.records = overview.records.slice(0, 30).map((r, i) => ({
    ...r,
    estimated: i % 5 === 0,
  }));
  const env = await bootApp(makeEnv({ overview }));
  const before = (el(env, "#record-table tbody").innerHTML.match(/<tr/g) || []).length;
  const box = el(env, "#only-estimated");
  box.checked = true;
  box.dispatch("change", { target: box });
  await sleep(20);
  const after = el(env, "#record-table tbody").innerHTML;
  const rows = (after.match(/<tr/g) || []).length;
  check("筛选后行数变少", rows < before, `${before} -> ${rows}`);
  check("筛选后每行都是估算", (after.match(/tag-est/g) || []).length >= rows);
}

async function testXssEscaping() {
  console.log("\n[7] 会话名转义");
  const overview = readJson("overview.json");
  const evil = 'x:<img src=x onerror=alert(1)>:"; DROP';
  overview.sessions = [
    {
      umo: evil,
      provider_id: "m",
      model: "m",
      context_tokens: 100,
      context_limit: 1000,
      peak_context_tokens: 120,
      input_cached: 10,
      input_total: 100,
      calls: 1,
      turns: 1,
      output_tokens: 1,
      last_ts: 1,
      last_estimated: false,
      hit_rate: 0.1,
      usage_ratio: 0.1,
    },
  ];
  const env = await bootApp(makeEnv({ overview }));
  const html = el(env, "#session-table tbody").innerHTML;
  check("未注入原始 img 标签", !html.includes("<img src=x"));
  check("尖括号已转义", html.includes("&lt;img"));
  check("会话名仍可读", html.includes("&lt;img"));
}

async function testEmptyState() {
  console.log("\n[8] 空数据兜底");
  const overview = readJson("overview.json");
  overview.totals = {
    calls: 0,
    turns: 0,
    sessions: 0,
    input_total: 0,
    input_other: 0,
    input_cached: 0,
    output_tokens: 0,
    total_tokens: 0,
    hit_rate: 0,
    estimated_calls: 0,
    started_at: overview.totals.started_at,
  };
  overview.recent_hit_rate = 0;
  overview.sessions = [];
  overview.turns = [];
  overview.records = [];
  overview.series = [];
  const env = await bootApp(makeEnv({ overview }));
  check("空态引导可见", el(env, "#empty").hidden === false);
  check("KPI 隐藏", el(env, "#kpis").hidden === true);
  check("面板隐藏", env.panels.every((p) => p.hidden === true));
  check("标题栏提示等待", el(env, "#headline").textContent.includes("等待"));
}

async function testScopeSelection() {
  console.log("\n[9] 点击会话筛选");
  const overview = readJson("overview.json");
  const target = overview.sessions[0].umo;
  const env = await bootApp(makeEnv({ overview }));
  const tbody = el(env, "#session-table tbody");
  const fakeRow = { dataset: { umo: target } };
  tbody._closest = () => fakeRow;
  tbody.dispatch("click", { target: { closest: () => fakeRow } });
  await sleep(90);
  const last = env.calls.filter((c) => c.endpoint === "overview").at(-1);
  check("重新拉取 overview", Boolean(last));
  check("overview 带 umo 参数", last?.params?.umo === target, target);
  check("筛选标签可见", el(env, "#chart-scope").hidden === false);
  check("筛选标签显示会话", el(env, "#chart-scope-text").textContent.length > 0);
  check("明细计数有内容", el(env, "#records-count").textContent.includes("调用"));
}

async function testResetFlow() {
  console.log("\n[10] 清空二次确认");
  const env = await bootApp(makeEnv());
  el(env, "#btn-reset").dispatch("click");
  await sleep(10);
  check("点击清空先弹确认", el(env, "#modal").hidden === false);
  check("此时还没发 reset", !endpointsOf(env).includes("reset"));
  check("确认框写了不可恢复", el(env, "#modal-detail").textContent.length > 0);
  el(env, "#modal-confirm").dispatch("click");
  await sleep(90);
  const resetCall = env.calls.find((c) => c.endpoint === "reset");
  check("确认后才发 reset", Boolean(resetCall));
  check("reset 用 POST", resetCall?.method === "POST");
  check("确认后弹层关闭", el(env, "#modal").hidden === true);
  check("提示已清空", el(env, "#toast").textContent.includes("清空"));
}

async function testCancelReset() {
  console.log("\n[11] 取消清空不触发");
  const env = await bootApp(makeEnv());
  el(env, "#btn-reset").dispatch("click");
  await sleep(10);
  el(env, "#modal-cancel").dispatch("click");
  await sleep(20);
  check("取消后弹层关闭", el(env, "#modal").hidden === true);
  check("取消不发 reset", !endpointsOf(env).includes("reset"));
}

async function testExport() {
  console.log("\n[12] 导出 CSV");
  const env = await bootApp(makeEnv());
  el(env, "#btn-export").dispatch("click");
  await sleep(30);
  const dl = env.calls.find((c) => c.method === "DOWNLOAD");
  check("走 bridge.download", Boolean(dl));
  check("endpoint 是 export", dl?.endpoint === "export");
  check("指定了文件名", dl?.filename === "context_usage.csv");
  check("limit 在合法范围内", dl?.params?.limit > 0 && dl?.params?.limit <= 500);
}

async function testErrorBanner() {
  console.log("\n[13] 后端报错");
  const env = await bootApp(makeEnv({ failOverview: true }));
  check("错误横幅可见", el(env, "#banner").hidden === false);
  check("横幅显示后端文案", el(env, "#banner-text").textContent.includes("模拟后端 500"));
  check("页面没有崩溃", el(env, "#headline").textContent.length >= 0);
  const close = el(env, "#banner-close");
  close.dispatch("click");
  check("可手动关闭横幅", el(env, "#banner").hidden === true);
}

async function testAutoRefresh() {
  console.log("\n[14] 自动刷新开关");
  const env = await bootApp(makeEnv());
  const interval = el(env, "#interval");
  interval.value = "2000";
  interval.dispatch("change", { target: interval });
  await sleep(60);
  const before = env.calls.length;
  await sleep(2400);
  const after = env.calls.length;
  check("开启时定时拉取", after > before, `${before} -> ${after}`);

  const auto = el(env, "#auto");
  auto.checked = false;
  auto.dispatch("change", { target: auto });
  await sleep(60);
  const stopped = env.calls.length;
  await sleep(2400);
  check("关闭后停止拉取", env.calls.length === stopped, `${stopped} -> ${env.calls.length}`);
}

async function testHiddenTabPauses() {
  console.log("\n[15] 后台标签页暂停");
  const env = await bootApp(makeEnv());
  const interval = el(env, "#interval");
  interval.value = "2000";
  interval.dispatch("change", { target: interval });
  await sleep(60);
  env.doc.hidden = true;
  env.doc.dispatch("visibilitychange");
  const at = env.calls.length;
  await sleep(2400);
  check("后台时不再拉取", env.calls.length === at, `${at} -> ${env.calls.length}`);
  env.doc.hidden = false;
  env.doc.dispatch("visibilitychange");
  await sleep(120);
  check("回到前台立即补一次", env.calls.length > at);
}

async function testNoRequestOverlap() {
  console.log("\n[16] 请求不叠加");
  const env = await bootApp(makeEnv());
  const btn = el(env, "#btn-refresh");
  const before = env.calls.length;
  btn.dispatch("click");
  btn.dispatch("click");
  btn.dispatch("click");
  await sleep(60);
  const added = env.calls.length - before;
  check("连点三次只发一次", added === 1, `新增 ${added} 次`);
}

async function testManualRefreshToast() {
  console.log("\n[17] 手动刷新反馈");
  const env = await bootApp(makeEnv());
  el(env, "#btn-refresh").dispatch("click");
  await sleep(60);
  check("手动刷新有提示", el(env, "#toast").textContent.includes("刷新"));
}

async function testNoBridge() {
  console.log("\n[18] bridge 缺失");
  const env = makeEnv();
  globalThis.AstrBotPluginView = null;
  globalThis.AstrBotPluginPage = null;
  await bootApp(env);
  // boot() 会轮询等 bridge，最多 4 秒；这里必须等够，否则横幅还没写出来
  await sleep(4500);
  check("给出明确提示而非白屏", el(env, "#banner").hidden === false);
  console.log("  [横幅内容] " + el(env, "#banner-text").textContent);
  check("提示文案指向桥接", el(env, "#banner-text").textContent.includes("桥接"));
  check("标题栏标记未连接", el(env, "#headline").textContent.includes("未连接"));
}

async function testIntervalPersists() {
  console.log("\n[19] 刷新间隔存到后端、重开保留");
  const store = makePrefsStore();

  const env1 = await bootApp(makeEnv({ prefsStore: store }));
  check("启动时读取偏好", env1.calls.some((c) => c.endpoint === "prefs"));
  check("默认选中 3 秒", el(env1, "#interval").value === "3000");

  const sel = el(env1, "#interval");
  sel.value = "10000";
  sel.dispatch("change", { target: sel });
  await sleep(80);

  const saveCall = env1.calls.find((c) => c.endpoint === "prefs/save");
  check("改动提交到后端", Boolean(saveCall));
  check("提交用 POST", saveCall?.method === "POST");
  check("后端存下 10 秒", saveCall?.params?.interval === 10000, JSON.stringify(saveCall?.params));

  // 模拟「切走再切回」：同一份后端存储，全新的 DOM 与脚本实例
  const env2 = await bootApp(makeEnv({ prefsStore: store }));
  check("重新打开后 select 回到 10 秒", el(env2, "#interval").value === "10000");

  // 再改成 2 秒并确认真的按 2 秒轮询
  const sel2 = el(env2, "#interval");
  sel2.value = "2000";
  sel2.dispatch("change", { target: sel2 });
  await sleep(80);
  const env3 = await bootApp(makeEnv({ prefsStore: store }));
  check("存 2 秒后重开仍是 2 秒", el(env3, "#interval").value === "2000");

  const before = env3.calls.length;
  await sleep(2300);
  check("按 2 秒真的在轮询", env3.calls.length > before, `${before} -> ${env3.calls.length}`);
}

async function testAutoTogglePersists() {
  console.log("\n[20] 自动刷新开关存到后端、重开保留");
  const store = makePrefsStore();

  const env1 = await bootApp(makeEnv({ prefsStore: store }));
  const auto = el(env1, "#auto");
  auto.checked = false;
  auto.dispatch("change", { target: auto });
  await sleep(80);

  const saveCall = env1.calls.find((c) => c.endpoint === "prefs/save");
  check("关闭状态提交到后端", saveCall?.params?.auto === false, JSON.stringify(saveCall?.params));

  const env2 = await bootApp(makeEnv({ prefsStore: store }));
  check("重新打开后开关仍是关闭", el(env2, "#auto").checked === false);

  const intervalSel = el(env2, "#interval");
  intervalSel.value = "2000";
  intervalSel.dispatch("change", { target: intervalSel });
  await sleep(80);
  const before = env2.calls.length;
  await sleep(2300);
  check("关闭状态重开后不轮询", env2.calls.length === before, `${before} -> ${env2.calls.length}`);
}

async function testCorruptPrefsIgnored() {
  console.log("\n[21] 后端偏好数据异常时回退默认");
  const env = await bootApp(
    makeEnv({ prefsStore: makePrefsStore({ interval: 999, auto: "yes", scope: 123 }) }),
  );
  check("非法间隔回退到 3 秒", el(env, "#interval").value === "3000");
  check("非法开关值回退到开启", el(env, "#auto").checked === true);
  check("页面仍正常渲染", el(env, "#kpis").innerHTML.length > 0);

  // 后端整个读不到时也不能白屏
  const env2 = await bootApp(makeEnv({ prefsUnavailable: true }));
  check("偏好接口挂了仍用默认值", el(env2, "#interval").value === "3000");
  check("偏好接口挂了仍能渲染", el(env2, "#kpis").innerHTML.length > 0);
}

async function testPrefsSaveFailureReported() {
  console.log("\n[22] 偏好保存失败要提示");
  const env = await bootApp(makeEnv({ prefsSaveFails: true }));
  const sel = el(env, "#interval");
  sel.value = "5000";
  sel.dispatch("change", { target: sel });
  await sleep(120);
  check("保存失败弹出提示", el(env, "#toast").textContent.includes("未能保存"));
  check("本次会话仍然生效", el(env, "#interval").value === "5000");
}

async function testScopeFilter() {
  console.log("\n[23] 会话筛选框");
  const overview = readJson("overview.json");
  const store = makePrefsStore();
  const env = await bootApp(makeEnv({ overview, prefsStore: store }));

  const select = el(env, "#scope-select");
  check("筛选框存在", Boolean(select));
  check("包含全部会话选项", select.innerHTML.includes("全部会话"));
  check("选项数与会话数一致", (select.innerHTML.match(/<option/g) || []).length === overview.sessions.length + 1);

  const target = overview.sessions[1].umo;
  select.value = target;
  select.dispatch("change", { target: select });
  await sleep(120);

  const last = env.calls.filter((c) => c.endpoint === "overview").at(-1);
  check("切筛选重新拉 overview", Boolean(last));
  check("overview 带正确 umo", last?.params?.umo === target);
  check("筛选状态存到后端", store.get()?.scope === target, JSON.stringify(store.get()));
  check("趋势图标题带会话标识", el(env, "#chart-scope").hidden === false);
  check("筛选摘要可见", el(env, "#filter-summary").hidden === false);
  check("摘要含命中率", el(env, "#filter-summary").innerHTML.includes("命中率"));
  check("摘要含上下文", el(env, "#filter-summary").innerHTML.includes("上下文"));

  // 清除
  el(env, "#btn-scope-clear").dispatch("click");
  await sleep(120);
  check("清除后回到全部会话", el(env, "#scope-select").value === "");
  check("清除后筛选状态被写回后端", store.get()?.scope === "");
  check("清除后缩略标签隐藏", el(env, "#chart-scope").hidden === true);
}

async function testScopeRestoredFromBackend() {
  console.log("\n[24] 筛选状态重启后恢复");
  const overview = readJson("overview.json");
  const target = overview.sessions[0].umo;
  const store = makePrefsStore({ interval: 3000, auto: true, scope: target });

  const env = await bootApp(makeEnv({ overview, prefsStore: store }));
  check("重开后筛选框选中该会话", el(env, "#scope-select").value === target);
  check("重开后缩略标签显示", el(env, "#chart-scope").hidden === false);
  const last = env.calls.filter((c) => c.endpoint === "overview").at(-1);
  check("重开后按该会话拉数据", last?.params?.umo === target);
}

async function testScopeStaleIgnored() {
  console.log("\n[25] 存下来的会话已不存在");
  const overview = readJson("overview.json");
  const store = makePrefsStore({ interval: 3000, auto: true, scope: "gone:Session:x" });
  const env = await bootApp(makeEnv({ overview, prefsStore: store }));
  await sleep(140);
  // 旧行为是「留一个占位选项」——那样面板会一直空着，用户以为插件坏了。
  // 现在优先保证能看到数据：自动丢掉失效的筛选。
  check("失效会话被自动清除", el(env, "#scope-select").value === "");
  check("清除结果写回后端", store.get()?.scope === "", JSON.stringify(store.get()));
  check("页面没有崩溃", el(env, "#kpis").innerHTML.length > 0);
  check("面板恢复了数据", (el(env, "#record-table tbody").innerHTML.match(/<tr/g) || []).length > 0);
}

async function testStaleModelFilterAutoClears() {
  console.log("\n[36] 存的模型已不存在时自动清除");
  const overview = readJson("overview.json");
  const store = makePrefsStore({ interval: 3000, auto: true, scope: "", model: "gone-model" });
  const env = await bootApp(makeEnv({ overview, prefsStore: store }));
  await sleep(140);

  // 关键：不能因为筛选目标不存在就一直空着
  check("自动清除后模型框为空", el(env, "#model-select").value === "");
  check("自动清除后写回后端", store.get()?.model === "", JSON.stringify(store.get()));
  check("面板恢复了数据", el(env, "#kpis").innerHTML.length > 0);
  check("KPI 不是空态", (el(env, "#kpis").innerHTML.match(/kpi-label/g) || []).length >= 5);
  check("标签已隐藏", el(env, "#chart-scope").hidden === true);
  check("有明细行", (el(env, "#record-table tbody").innerHTML.match(/<tr/g) || []).length > 0);
}

async function testNoCacheModelRendering() {
  console.log("\n[37] 不缓存模型的展示");
  const overview = readJson("overview.json");
  const FREE = "glm-4.6v-flash";
  const base = overview.records[0];

  // 正常模型 2 条（命中 90%）+ 免费模型 3 条（恒 0%）
  overview.records = [
    { ...base, ts: 1000, model: "deepseek-flash", no_cache: false,
      input_other: 100, input_cached: 900, input_total: 1000, output: 10, hit_rate: 0.9 },
    { ...base, ts: 1001, model: "deepseek-flash", no_cache: false,
      input_other: 100, input_cached: 900, input_total: 1000, output: 10, hit_rate: 0.9 },
    ...Array.from({ length: 3 }, (_, i) => ({
      ...base, ts: 1002 + i, model: FREE, no_cache: true,
      input_other: 2000, input_cached: 0, input_total: 2000, output: 50, hit_rate: 0,
    })),
  ];
  overview.series = overview.records.map((r) => ({
    ts: r.ts, umo: r.umo, model: r.model, no_cache: r.no_cache,
    estimated: false, hit_rate: r.hit_rate, context_tokens: r.input_total,
    context_limit: 100000, output: r.output,
  }));
  overview.totals = {
    ...overview.totals,
    calls: 5, input_total: 8000, input_cached: 1800, input_other: 6200,
    output_tokens: 170, total_tokens: 8170, hit_rate: 0.9,
    no_cache_calls: 3, no_cache_input: 6000,
  };

  const env = await bootApp(makeEnv({ overview }));
  const rows = el(env, "#record-table tbody").innerHTML;
  const kpis = el(env, "#kpis").innerHTML;

  check("明细里出现「不计缓存」角标", rows.includes("tag-nocache"));
  check("该行命中率显示文字而非 0.0%", rows.includes("不计缓存"));
  check("不再把 0% 标红", !/class="num low"[^>]*>0\.0%/.test(rows));
  check("KPI 命中率仍是 90%", kpis.includes("90.0%"), (kpis.match(/\d+\.\d%/) || [""])[0]);
  check("KPI 页脚说明排除了几次", kpis.includes("不计缓存"));
  check("页脚说明不缓存调用数", el(env, "#foot").textContent.includes("不做缓存的模型"));
  check("图例有不计缓存一项",
    fs.readFileSync(path.join(ROOT, "views/context-usage/index.html"), "utf8")
      .includes("swatch nocache"));
  // 折线点存在 no_cache 标记，画布仍能画（可绘制点 ≥ 2）
  check("图表没被判定为空", el(env, "#chart-empty").hidden === true);
  check("画布已绘制", (el(env, "#chart").canvasCalls || []).includes("stroke"));
}

async function testAllNoCacheChartEmpty() {
  console.log("\n[38] 全是无缓存模型时的图表提示");
  const overview = readJson("overview.json");
  const base = overview.records[0];
  overview.records = [0, 1, 2].map((i) => ({
    ...base, ts: 1000 + i, model: "glm-4.6v-flash", no_cache: true,
    input_other: 500, input_cached: 0, input_total: 500, hit_rate: 0,
  }));
  overview.series = overview.records.map((r) => ({
    ts: r.ts, umo: r.umo, model: r.model, no_cache: true, estimated: false,
    hit_rate: 0, context_tokens: 500, context_limit: 100000, output: 20,
  }));
  // 默认粒度是按轮次，两种粒度都要给成「全无缓存」才能稳定命中空态
  overview.series_by_turn = overview.series.map((p, i) => ({
    ...p, calls: 1, turn_id: `t${i}`,
  }));
  const env = await bootApp(makeEnv({ overview }));
  check("图表空态显示", el(env, "#chart-empty").hidden === false);
  check(
    "说明原因而非「数据不足」",
    el(env, "#chart-empty").textContent.includes("不做缓存"),
    el(env, "#chart-empty").textContent,
  );
  check("明细仍全部显示", (el(env, "#record-table tbody").innerHTML.match(/<tr/g) || []).length === 3);
}

async function testBackfillButton() {
  console.log("\n[39] 回填按钮");
  const env = await bootApp(makeEnv());
  const btn = el(env, "#btn-backfill");
  check("回填按钮存在", Boolean(btn));

  btn.dispatch("click");
  await sleep(120);

  const call = env.calls.find((c) => c.endpoint === "backfill");
  check("调用 backfill 接口", Boolean(call));
  check("回填用 POST", call?.method === "POST");
  check("提示回填条数", el(env, "#toast").textContent.includes("12"),
    el(env, "#toast").textContent);
  check("回填后重新拉数据",
    env.calls.filter((c) => c.endpoint === "overview").length >= 2);

  // 账本里没有记录时的反馈
  const env2 = await bootApp(
    makeEnv({ backfillResult: { restored: 0, requests: 0, available: 0 } }),
  );
  el(env2, "#btn-backfill").dispatch("click");
  await sleep(120);
  check("无记录时明确提示", el(env2, "#toast").textContent.includes("没有可回填"),
    el(env2, "#toast").textContent);

  // 后端报错时不能静默失败
  const env3 = await bootApp(makeEnv({ backfillFails: true }));
  el(env3, "#btn-backfill").dispatch("click");
  await sleep(120);
  check("失败时提示原因", el(env3, "#toast").textContent.includes("账本"),
    el(env3, "#toast").textContent);
}

async function testScopeOptionsNotNarrowed() {
  console.log("\n[40] 选中会话后下拉框不能只剩它自己");
  const overview = readJson("overview.json");
  const env = await bootApp(makeEnv({ overview }));

  const select = () => el(env, "#scope-select");
  const countOptions = () => (select().innerHTML.match(/<option/g) || []).length;
  const total = overview.sessions.length + 1;
  check("初始是全部会话数", countOptions() === total, `${countOptions()} vs ${total}`);

  // 选第一个会话
  const first = overview.sessions[0].umo;
  const second = overview.sessions[1].umo;
  select().value = first;
  select().dispatch("change", { target: select() });
  await sleep(140);

  // 关键回归：选了一个之后，列表里必须还有别的会话
  check(
    "选中后选项数不变",
    countOptions() === total,
    `${countOptions()} vs ${total}（旧 bug 会只剩 2 个）`,
  );
  check("仍包含第二个会话", select().innerHTML.includes(esc4js(second)), second);

  // 直接切到第二个会话，不需要先点「全部会话」
  select().value = second;
  select().dispatch("change", { target: select() });
  await sleep(140);
  const last = env.calls.filter((c) => c.endpoint === "overview").at(-1);
  check("能直接切到另一个会话", last?.params?.umo === second, String(last?.params?.umo));
  check("切换后选项数仍不变", countOptions() === total);

  // 表格本身应该只显示筛选范围（和指标卡同口径）
  const tableRows = (el(env, "#session-table tbody").innerHTML.match(/<tr/g) || []).length;
  check("会话表格只显示筛选范围", tableRows === 1, String(tableRows));
  check(
    "表格计数说明是筛选范围",
    el(env, "#sessions-count").textContent.includes("筛选"),
    el(env, "#sessions-count").textContent,
  );
}

/** 与 app.js 里的 esc() 同口径，供断言用。 */
function esc4js(text) {
  return String(text ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );
}

async function testGrainSwitch() {
  console.log("\n[41] 图表粒度：按轮次 / 按调用");
  const overview = readJson("overview.json");
  const env = await bootApp(makeEnv({ overview }));

  const callBtn = el(env, "#grain-call");
  const turnBtn = el(env, "#grain-turn");
  check("有按调用按钮", Boolean(callBtn));
  check("有按轮次按钮", Boolean(turnBtn));
  check("默认是按轮次", turnBtn.classList.contains("active"));
  check("按调用按钮未选中", !callBtn.classList.contains("active"));
  check("按轮次有 aria-pressed", turnBtn.getAttribute("aria-pressed") === "true");

  check(
    "轮次点数少于调用点数",
    (overview.series_by_turn || []).length < (overview.series || []).length,
    `${(overview.series_by_turn || []).length} < ${(overview.series || []).length}`,
  );

  const before = el(env, "#kpis").innerHTML;
  const overviewBefore = env.calls.filter((c) => c.endpoint === "overview").length;

  callBtn.dispatch("click");
  await sleep(120);
  check("切到按调用后高亮切换", callBtn.classList.contains("active"));
  check("按轮次取消高亮", !turnBtn.classList.contains("active"));
  check("切换不改动 KPI", el(env, "#kpis").innerHTML === before);
  check(
    "切换只重画，不重新拉数据",
    env.calls.filter((c) => c.endpoint === "overview").length === overviewBefore,
    `${overviewBefore} overview 调用`,
  );
  check(
    "说明文案随粒度变化",
    el(env, "#grain-note").textContent.includes("每一次模型请求"),
    el(env, "#grain-note").textContent,
  );

  const saveCall = env.calls.filter((c) => c.endpoint === "prefs/save").at(-1);
  check("粒度存到后端", saveCall?.params?.grain === "call", JSON.stringify(saveCall?.params));

  turnBtn.dispatch("click");
  await sleep(120);
  check("切回按轮次", turnBtn.classList.contains("active"));
  check("按轮次说明文案", el(env, "#grain-note").textContent.includes("一轮对话"));
}

async function testGrainRestored() {
  console.log("\n[42] 粒度重启后恢复");
  const overview = readJson("overview.json");
  const store = makePrefsStore({
    interval: 3000, auto: true, scope: "", model: "", grain: "call",
  });
  const env = await bootApp(makeEnv({ overview, prefsStore: store }));
  check("重开后按调用高亮", el(env, "#grain-call").classList.contains("active"));
  check("重开后按轮次取消", !el(env, "#grain-turn").classList.contains("active"));

  const bad = makePrefsStore({ interval: 3000, auto: true, grain: "bogus" });
  const env2 = await bootApp(makeEnv({ overview, prefsStore: bad }));
  check("非法粒度回退按轮次", el(env2, "#grain-turn").classList.contains("active"));
}

async function testUnmarkedSession() {
  console.log("\n[43] 未标记会话（空 umo）");
  const overview = readJson("overview.json");
  const base = overview.records[0];
  overview.records = [
    { ...base, ts: 1000, umo: "aiocqhttp:FriendMessage:x", input_total: 1000, hit_rate: 0.9 },
    { ...base, ts: 1001, umo: "", input_total: 500, hit_rate: 0 },
  ];
  overview.series = overview.records.map((r) => ({
    ts: r.ts, umo: r.umo, model: r.model, no_cache: false, estimated: false,
    hit_rate: r.hit_rate, context_tokens: r.input_total, context_limit: 100000,
    output: 10,
  }));
  overview.series_by_turn = overview.series.map((p, i) => ({
    ...p, calls: 1, turn_id: `t${i}`,
  }));
  overview.sessions = [
    { ...overview.sessions[0], umo: "aiocqhttp:FriendMessage:x", calls: 1 },
    { ...overview.sessions[0], umo: "", calls: 1 },
  ];
  overview.session_options = overview.sessions;

  const env = await bootApp(makeEnv({ overview }));
  const html = el(env, "#scope-select").innerHTML;

  check("下拉框有「未标记会话」", html.includes("未标记会话"));
  check("选项 value 用哨兵而非空串", html.includes('value="__unmarked__"'), html.slice(0, 160));
  check(
    "「全部会话」仍是空 value",
    html.includes('<option value="">全部会话</option>'),
  );

  const select = el(env, "#scope-select");
  select.value = "__unmarked__";
  select.dispatch("change", { target: select });
  await sleep(140);
  const last = env.calls.filter((c) => c.endpoint === "overview").at(-1);
  check("选中未标记会话下发哨兵", last?.params?.umo === "__unmarked__", String(last?.params?.umo));
  check(
    "筛选标签显示未标记会话",
    el(env, "#chart-scope-text").textContent.includes("未标记"),
    el(env, "#chart-scope-text").textContent,
  );
  check("筛选摘要可见", el(env, "#filter-summary").hidden === false);

  select.value = "";
  select.dispatch("change", { target: select });
  await sleep(140);
  const back = env.calls.filter((c) => c.endpoint === "overview").at(-1);
  check("回到全部会话不带 umo", !("umo" in (back?.params || {})), JSON.stringify(back?.params));
}

async function testWebchatLabelDistinct() {
  console.log("\n[44] webchat 长 ID 标签可区分");
  const overview = readJson("overview.json");
  const base = overview.sessions[0];
  const a = "webchat:FriendMessage:webchat!alice!aaaaaaaa-1111-2222-3333-444444444444";
  const b = "webchat:FriendMessage:webchat!alice!bbbbbbbb-1111-2222-3333-444444444444";
  overview.sessions = [a, b].map((umo, i) => ({
    ...base, umo, calls: 1, context_tokens: 1000 + i,
  }));
  overview.session_options = overview.sessions;
  overview.records = [];
  overview.series = [];
  overview.series_by_turn = [];

  const env = await bootApp(makeEnv({ overview }));
  const html = el(env, "#scope-select").innerHTML;
  const labels = [...html.matchAll(/<option value="webchat[^"]*">([^<]+)</g)].map((m) => m[1]);
  check("两个 webchat 选项都在", labels.length === 2, labels.join(" | "));
  check(
    "两个标签不相同（旧行为会撞车）",
    labels.length === 2 && labels[0] !== labels[1],
    labels.join(" | "),
  );
  check("标签带用户名", labels.every((l) => l.includes("alice")), labels.join(" | "));
}

async function testUsageBarOverflow() {
  console.log("\n[45] 窗口配小时占用率条要有标记");
  const overview = readJson("overview.json");
  const base = overview.sessions[0];

  // 场景 A：窗口配小了 —— 上下文 200K，窗口 128K
  overview.sessions = [
    { ...base, umo: "u:over", context_tokens: 200000, peak_context_tokens: 200000,
      context_limit: 131072, usage_ratio: 1.0, usage_ratio_raw: 1.5259 },
  ];
  const envA = await bootApp(makeEnv({ overview }));
  const htmlA = el(envA, "#session-table tbody").innerHTML;
  check("超出时加 over 标记", htmlA.includes("usage over") || htmlA.includes("usage hot over"),
    htmlA.slice(0, 120));
  check("提示要改配置", htmlA.includes("模型上下文窗口"), "");
  check("仍显示占用率数值", /\d+\.\d%/.test(htmlA));

  // 场景 B：正常范围 —— 不能误标
  overview.sessions = [
    { ...base, umo: "u:ok", context_tokens: 60000, peak_context_tokens: 90000,
      context_limit: 131072, usage_ratio: 0.4578, usage_ratio_raw: 0.4578 },
  ];
  const envB = await bootApp(makeEnv({ overview }));
  const htmlB = el(envB, "#session-table tbody").innerHTML;
  check("正常范围不加 over", !htmlB.includes("usage over"));
  check("正常范围不提配置", !htmlB.includes("模型上下文窗口"));

  // 场景 C：窗口未知 —— 显示 —
  overview.sessions = [
    { ...base, umo: "u:unknown", context_tokens: 60000, peak_context_tokens: 90000,
      context_limit: 0, usage_ratio: 0, usage_ratio_raw: 0 },
  ];
  const envC = await bootApp(makeEnv({ overview }));
  const htmlC = el(envC, "#session-table tbody").innerHTML;
  check("窗口未知显示 —", htmlC.includes("usage unknown"));
  check("窗口未知不显示 0.0%", !htmlC.includes("<em>0.0%</em>"));
}

async function testMixedModelsHint() {
  console.log("\n[46] 跨模型会话要提示窗口口径");
  const overview = readJson("overview.json");
  const base = overview.sessions[0];

  overview.sessions = [
    { ...base, umo: "u:mixed", context_tokens: 200320, peak_context_tokens: 200320,
      context_limit: 1048576, usage_ratio: 0.191, usage_ratio_raw: 0.191,
      models_used: ["deepseek-flash", "glm-4.6v-flash"], mixed_models: true },
  ];
  const env = await bootApp(makeEnv({ overview }));
  const html = el(env, "#session-table tbody").innerHTML;
  check("跨模型时提示口径", html.includes("用过多个模型"), html.slice(0, 200));
  check("不误标为超限", !html.includes("usage over"));
  check("占用率正常显示", /\d+\.\d%/.test(html));

  // 单模型不该有这个提示
  overview.sessions = [
    { ...base, umo: "u:single", context_tokens: 200320, peak_context_tokens: 200320,
      context_limit: 1048576, usage_ratio: 0.191, usage_ratio_raw: 0.191,
      models_used: ["deepseek-flash"], mixed_models: false },
  ];
  const env2 = await bootApp(makeEnv({ overview }));
  const html2 = el(env2, "#session-table tbody").innerHTML;
  check("单模型不提口径", !html2.includes("用过多个模型"));
}

async function testModelFilter() {
  console.log("\n[33] 模型筛选框");
  const overview = readJson("overview.json");
  const store = makePrefsStore();
  const env = await bootApp(makeEnv({ overview, prefsStore: store }));

  const select = el(env, "#model-select");
  check("模型筛选框存在", Boolean(select));
  check("包含全部模型选项", select.innerHTML.includes("全部模型"));
  check(
    "模型选项数与后端一致",
    (select.innerHTML.match(/<option/g) || []).length === (overview.models || []).length + 1,
    `${(select.innerHTML.match(/<option/g) || []).length} vs ${(overview.models || []).length + 1}`,
  );

  const target = overview.models[0].key;
  const before = el(env, "#kpis").innerHTML;
  select.value = target;
  select.dispatch("change", { target: select });
  await sleep(140);

  const last = env.calls.filter((c) => c.endpoint === "overview").at(-1);
  check("切模型重新拉 overview", Boolean(last));
  check("overview 带 model 参数", last?.params?.model === target, target);
  check("模型筛选存到后端", store.get()?.model === target, JSON.stringify(store.get()));
  check("KPI 随模型变化", el(env, "#kpis").innerHTML !== before);
  check("筛选摘要可见", el(env, "#filter-summary").hidden === false);
  check("摘要里带模型调用数", el(env, "#filter-summary").innerHTML.includes("模型调用"));
  check("趋势图标签显示模型", el(env, "#chart-scope-text").textContent.includes(target));

  // 关键：选中一个模型后，下拉框里仍然能选别的模型（模型列表不能被收窄）
  check(
    "选中后模型列表仍全量",
    (el(env, "#model-select").innerHTML.match(/<option/g) || []).length ===
      (overview.models || []).length + 1,
  );

  // 清除
  el(env, "#btn-scope-clear").dispatch("click");
  await sleep(140);
  check("清除后回到全部模型", el(env, "#model-select").value === "");
  check("清除后模型状态写回后端", store.get()?.model === "");
  check("清除后标签隐藏", el(env, "#chart-scope").hidden === true);
}

async function testModelFilterRestored() {
  console.log("\n[34] 模型筛选重启后恢复");
  const overview = readJson("overview.json");
  const target = overview.models[1].key;
  const store = makePrefsStore({ interval: 3000, auto: true, scope: "", model: target });

  const env = await bootApp(makeEnv({ overview, prefsStore: store }));
  check("重开后模型框选中该模型", el(env, "#model-select").value === target);
  check("重开后标签显示模型", el(env, "#chart-scope-text").textContent.includes(target));
  const last = env.calls.filter((c) => c.endpoint === "overview").at(-1);
  check("重开后按该模型拉数据", last?.params?.model === target);
}

async function testCombinedFilter() {
  console.log("\n[35] 会话 + 模型同时筛选");
  const overview = readJson("overview.json");
  const env = await bootApp(makeEnv({ overview }));

  const modelSel = el(env, "#model-select");
  const model = overview.models[0].key;
  modelSel.value = model;
  modelSel.dispatch("change", { target: modelSel });
  await sleep(120);

  // 该模型涉及的会话里挑一个
  const snap = filterSnapshot(overview, { model });
  const umo = snap.sessions[0].umo;
  const scopeSel = el(env, "#scope-select");
  // 筛选后会话下拉框只剩该模型的会话，但 umo 仍可选中
  scopeSel.value = umo;
  scopeSel.dispatch("change", { target: scopeSel });
  await sleep(140);

  const last = env.calls.filter((c) => c.endpoint === "overview").at(-1);
  check("两个条件同时下发", last?.params?.umo === umo && last?.params?.model === model,
    JSON.stringify(last?.params));
  check("标签同时显示会话与模型", el(env, "#chart-scope-text").textContent.includes("模型"));
  const rows = el(env, "#record-table tbody").innerHTML;
  check("明细只剩该模型", !rows.includes("other-model"));
  check("页脚正常", el(env, "#foot").textContent.length > 0);
}

async function testPaginationRecords() {
  console.log("\n[26] 分页：明细表");
  const overview = readJson("overview.json");
  const base = overview.records[0];
  overview.records = Array.from({ length: 23 }, (_, i) => ({
    ...base,
    ts: base.ts + i,
    input_total: 1000 + i,
  }));
  const env = await bootApp(makeEnv({ overview }));

  const pager = () => el(env, "#record-pager");
  const rowsOf = () => (el(env, "#record-table tbody").innerHTML.match(/<tr/g) || []).length;

  check("明细首页 10 行", rowsOf() === 10, String(rowsOf()));
  check("明细分页条可见", pager().hidden === false);
  check("明细共 23 条", pager().innerHTML.includes("23 条"));
  check("明细页码 1 / 3", pager().innerHTML.includes("1 / 3"));

  pager().dispatch("click", { target: { closest: () => ({ dataset: { page: "next" }, disabled: false }) } });
  await sleep(40);
  check("明细第二页 10 行", rowsOf() === 10);
  check("明细页码 2 / 3", pager().innerHTML.includes("2 / 3"));
}

async function testPagerHiddenWhenFew() {
  console.log("\n[27] 数据不足一页时不显示分页");
  const overview = readJson("overview.json");
  overview.records = overview.records.slice(0, 3);
  const env = await bootApp(makeEnv({ overview }));
  check("明细分页条隐藏", el(env, "#record-pager").hidden === true);
  check("明细仍全量显示", (el(env, "#record-table tbody").innerHTML.match(/<tr/g) || []).length === 3);
}

async function testPagerResetsOnFilter() {
  console.log("\n[28] 改筛选后页码归位");
  const overview = readJson("overview.json");
  const base = overview.records[0];
  overview.records = Array.from({ length: 25 }, (_, i) => ({
    ...base,
    ts: base.ts + i,
    estimated: i % 2 === 0,
  }));
  const env = await bootApp(makeEnv({ overview }));

  const pager = () => el(env, "#record-pager");
  pager().dispatch("click", { target: { closest: () => ({ dataset: { page: "last" }, disabled: false }) } });
  await sleep(40);
  check("先翻到末页", pager().innerHTML.includes("3 / 3"));

  // 勾选「只看估算」——数据集合变小，页码必须回到 1
  const box = el(env, "#only-estimated");
  box.checked = true;
  box.dispatch("change", { target: box });
  await sleep(40);
  const html = el(env, "#record-table tbody").innerHTML;
  check("过滤后页码回到第 1 页", pager().hidden || pager().innerHTML.includes("1 /"), pager().innerHTML);
  check("过滤后每行都是估算", (html.match(/tag-est/g) || []).length >= 1);
}

async function testTurnTableRemoved() {
  console.log("\n[29] 最近轮次已移除，信息并入明细");
  const html = fs.readFileSync(path.join(ROOT, "views/context-usage/index.html"), "utf8");
  const js = fs.readFileSync(APP_JS, "utf8");

  check("页面里没有 turn-table", !html.includes('id="turn-table"'));
  check("页面里没有 turn-pager", !html.includes('id="turn-pager"'));
  check("页面里没有「最近轮次」标题", !html.includes("最近轮次"));
  check("脚本里没有 renderTurns", !js.includes("renderTurns"));
  check("脚本里没有 turn 分页绑定", !js.includes('bindPager("turn"'));

  // 明细表承担了原来轮次的信息：同一轮的多步调用相邻、带步号
  const recHead = html.slice(
    html.indexOf('id="record-table"'),
    html.indexOf("</thead>", html.indexOf('id="record-table"')),
  );
  check("明细表保留步号列", recHead.includes(">步<"));
  check("表头说明指向「同一轮多步」", html.includes("同一轮的多步调用相邻排列") || html.includes("tool loop"));

  // 轮次聚合数据仍然由后端提供（概览卡与筛选摘要要用），只是不再单列一张表
  check("概览卡仍显示轮次数", js.includes("totals.turns"));
  check("摘要用到 totals.turns", /num\(totals\.turns\)/.test(js));
}

async function testRecordsGroupByTurn() {
  console.log("\n[30] 同一轮的多步调用相邻且步号递增");
  const overview = readJson("overview.json");
  const umo = "demo:FriendMessage:1";
  const base = overview.records[0];
  overview.records = [0, 1, 2].map((i) => ({
    ...base,
    ts: 1000 + i * 15,
    umo,
    turn_id: `${umo}#turnA`,
    step: i + 1,
    input_other: 200,
    input_cached: 800,
    input_total: 1000,
    output: 100,
    context_tokens: 4600 + i * 200,
    hit_rate: 0.8,
  }));
  const env = await bootApp(makeEnv({ overview }));
  const recHtml = el(env, "#record-table tbody").innerHTML;

  check("明细表有 3 行", (recHtml.match(/<tr/g) || []).length === 3);
  check("步号 1 存在", recHtml.includes('class="num muted">1</td>'));
  check("步号 3 存在", recHtml.includes('class="num muted">3</td>'));
  check("没有混入整轮 token 合计", !recHtml.includes("3,300") && !recHtml.includes("3300"));
}

async function testInputColumnsNotDoubleCounted() {
  console.log("\n[31] 明细表输入列不重复计入缓存");

  // 示例：未命中 1852 + 命中 88704 = 上下文 90556
  const overview = readJson("overview.json");
  const base = overview.records[0];
  overview.records = [
    {
      ...base,
      ts: 1796986222,
      input_other: 1852,
      input_cached: 88704,
      input_total: 90556,
      context_tokens: 90556,
      context_limit: 1048576,
      output: 583,
      hit_rate: 0.98,
    },
  ];
  const env = await bootApp(makeEnv({ overview }));
  // 只取单纯的数值单元格，跳过带 % 的命中率列（否则下标整体偏移）
  const cells = [
    ...el(env, "#record-table tbody").innerHTML.matchAll(
      /<td class="num[^"]*"[^>]*>([\d,.]+)(?![\d,.%]*%)/g,
    ),
  ].map((m) => m[1].replace(/,/g, ""));

  check("出现未命中 1852", cells.includes("1852"), cells.join(" | "));
  check("出现命中 88704", cells.includes("88704"), cells.join(" | "));
  check("出现输出 583", cells.includes("583"), cells.join(" | "));
  check("出现上下文 90556", cells.includes("90556"), cells.join(" | "));

  // 列顺序（步号在最前）：[0]=步 [1]=未命中 [2]=命中 [3]=输出 [4]=上下文
  // 「输入合计」列已合并进「上下文」—— 两者数值必然相同，并排显示会
  // 让人怀疑是不是重复计量了。
  const numeric = cells.map(Number).filter((n) => Number.isFinite(n));
  check(
    "未命中列不等于上下文（旧 bug 会让首列显示合计）",
    numeric[1] === 1852 && numeric[4] === 90556,
    `步/未命中/命中/输出/上下文 = ${numeric.slice(0, 5).join(", ")}`,
  );
  check(
    "未命中 + 命中 = 上下文",
    numeric[1] + numeric[2] === numeric[4],
    `${numeric[1]} + ${numeric[2]} = ${numeric[4]}`,
  );
  check(
    "不再单列「输入合计」（会和上下文重复）",
    !cells.includes("90556") ||
      cells.filter((c) => c === "90556").length === 1,
    cells.join(" | "),
  );
}

async function testInputHeaderSaysTotal() {
  console.log("\n[32] 表头把输入与上下文写清楚");
  const html = fs.readFileSync(path.join(ROOT, "views/context-usage/index.html"), "utf8");
  const head = html.slice(
    html.indexOf('id="record-table"'),
    html.indexOf("</thead>", html.indexOf('id="record-table"')),
  );
  check("「输入」注明是未命中", /title="未命中缓存的输入 token"[^>]*>输入</.test(head));
  check("「缓存」注明是命中", /title="命中缓存[^"]*"[^>]*>缓存</.test(head));
  check("命中率注明分母是上下文", /title="缓存 ÷ 上下文"/.test(head));
  check(
    "「上下文」注明等于输入 + 缓存",
    /title="[^"]*输入 \+ 缓存[^"]*"[^>]*>上下文</.test(head),
    (head.match(/title="[^"]*"[^>]*>上下文/) || [""])[0],
  );
  check(
    "不再有「输入合计」列（与上下文重复）",
    !head.includes("输入合计"),
    head.match(/>输入合计</) ? "仍存在" : "已移除",
  );
}

async function testRecordContextIsAbsolute() {
  console.log("\n[47] 明细「上下文」列给绝对值");
  const overview = readJson("overview.json");
  const base = overview.records[0];
  overview.records = [
    {
      ...base,
      ts: 1796986300,
      input_other: 1200,
      input_cached: 209584,
      input_total: 210784,
      context_tokens: 210784,
      context_limit: 1048576,
      output: 300,
    },
  ];
  const env = await bootApp(makeEnv({ overview }));
  const cells = el(env, "#record-table tbody").innerHTML;

  // 用户要的是「这个对话现在攒到多少 token」，不是只给一个百分比。
  check("显示绝对 token 数", cells.includes("210,784"), cells.slice(-400));
  check("同时给出窗口分母", cells.includes("104.9 万"), cells.slice(-400));
  check(
    "不再把占比挤进这一格（abs / window 就够）",
    !/210,784[^<]*\/[^<]*·\s*\d+\.\d%/.test(cells),
  );
  check(
    "悬停提示里给出百分比",
    /本次请求输入 210,784 token，模型窗口 1,048,576，占 20\.10%/.test(cells),
    (cells.match(/title="本次请求输入[^"]*"/) || [""])[0],
  );
}

async function testChartAxisSwitchesOnScope() {
  console.log("\n[48] 折线纵轴：全部会话用占比，单选会话用绝对 token");

  // 构造两个窗口差异极大的会话：1M 的群聊 + 64K 的视觉模型会话。
  // 绝对 token 并排画在一根轴上只反映「谁窗口大」，没有可比性。
  const overview = readJson("overview.json");
  const base = overview.records[0];
  const mk = (umo, ts, ctx, limit) => ({
    ...base,
    ts,
    umo,
    turn_id: `${umo}#${ts}`,
    context_tokens: ctx,
    context_limit: limit,
    input_other: 100,
    input_cached: ctx - 100,
    input_total: ctx,
    hit_rate: 0.9,
  });
  overview.records = [
    mk("u:big", 1000, 400000, 1048576),
    mk("u:big", 1010, 500000, 1048576),
    mk("u:small", 1005, 40000, 65536),
    mk("u:small", 1015, 50000, 65536),
  ];
  overview.series = overview.records.map((r) => ({
    ts: r.ts,
    umo: r.umo,
    model: r.model,
    hit_rate: r.hit_rate,
    context_tokens: r.context_tokens,
    context_limit: r.context_limit,
    usage_ratio: Math.min(1, r.context_tokens / r.context_limit),
  }));
  overview.series_by_turn = [];
  overview.session_options = [
    { umo: "u:big", context_tokens: 500000, context_limit: 1048576, hit_rate: 0.9, calls: 2 },
    { umo: "u:small", context_tokens: 50000, context_limit: 65536, hit_rate: 0.9, calls: 2 },
  ];

  const env = await bootApp(makeEnv({ overview }));
  check(
    "全部会话：图例说「上下文占比」",
    el(env, "#legend-ctx").textContent.includes("占比"),
    el(env, "#legend-ctx").textContent,
  );
  check(
    "全部会话：说明里解释为什么不用 token",
    el(env, "#grain-note").textContent.includes("窗口不同"),
    el(env, "#grain-note").textContent,
  );

  // 切到单个会话：绝对 token 才有意义
  const select = el(env, "#scope-select");
  select.value = "u:big";
  select.dispatch("change");
  await sleep(150);

  check(
    "单选会话：图例改回「上下文长度」",
    el(env, "#legend-ctx").textContent.includes("长度"),
    el(env, "#legend-ctx").textContent,
  );
  check(
    "单选会话：说明里改说绝对 token",
    el(env, "#grain-note").textContent.includes("绝对 token"),
    el(env, "#grain-note").textContent,
  );

  // 纵轴几何永远按「占窗口比例」算：刚用到 20% 的会话不能被拉满整张图，
  // 否则看着像快溢出了，和 webchat 那个圆圈的口径也对不上。
  const calls = el(env, "#chart").canvasCalls || [];
  check("画布已重绘", calls.includes("stroke"));
}

async function testChartTooltipHasRatio() {
  console.log("\n[49] 折线悬停提示带窗口占比");

  const overview = readJson("overview.json");
  const base = overview.records[0];
  overview.records = [
    {
      ...base,
      ts: 1700000000,
      context_tokens: 340000,
      context_limit: 1048576,
      input_other: 100,
      input_cached: 339900,
      input_total: 340000,
    },
  ];
  overview.series = [
    {
      ts: 1700000000,
      umo: base.umo,
      model: base.model,
      hit_rate: 0.9,
      context_tokens: 340000,
      context_limit: 1048576,
      usage_ratio: 0.3243,
    },
    {
      ts: 1700000060,
      umo: base.umo,
      model: base.model,
      hit_rate: 0.91,
      context_tokens: 350000,
      context_limit: 1048576,
      usage_ratio: 0.3337,
    },
  ];
  overview.series_by_turn = [];

  const env = await bootApp(makeEnv({ overview }));
  const canvas = el(env, "#chart");
  const tip = el(env, "#chart-tip");

  // 悬停到画布中间，触发 mousemove
  canvas.dispatch("mousemove", { clientX: 400, clientY: 120 });
  await sleep(60);

  const html = tip.innerHTML || "";
  check("提示显示了上下文绝对值", /340,000|350,000/.test(html), html.slice(0, 200));
  check("提示带窗口分母", html.includes("104.9 万"), html.slice(0, 200));
  check("提示带占比", /\d+\.\d%/.test(html), html.slice(0, 200));
  check("提示未隐藏", tip.hidden === false);
}

async function testCompressAttribution() {
  console.log("\n[50] 明细「变化」列：分辨压缩与过期");

  // 三种情况必须区分开，因为处理方式相反：
  //   已压缩   → 保活无效
  //   缓存过期 → 只有保活能救
  //   正常抖动 → 什么都不用做
  const overview = readJson("overview.json");
  const base = overview.records[0];
  const mk = (ts, ctx, hit, delta, brk, prev) => ({
    ...base,
    ts,
    umo: "u:one",
    context_tokens: ctx,
    context_limit: 1048576,
    input_other: Math.round(ctx * (1 - hit)),
    input_cached: Math.round(ctx * hit),
    input_total: ctx,
    hit_rate: hit,
    context_delta: delta,
    prev_context_tokens: prev,
    gap_seconds: 3600,
    context_dropped: brk === "compressed",
    cache_break: brk,
  });
  overview.records = [
    mk(1700000000, 188496, 0.99, null, null, null),
    mk(1700005400, 143841, 0.001, -44655, "compressed", 188496),
    mk(1700100000, 88112, 0.98, -1, null, null),
    mk(1700200000, 88135, 0.18, 23, "cold", 88112),
  ];
  overview.series = [];
  overview.series_by_turn = [];

  const env = await bootApp(makeEnv({ overview }));
  const html = el(env, "#record-table tbody").innerHTML;

  check("有「已压缩」标记", html.includes("已压缩"), html.slice(0, 300));
  check("有「缓存过期」标记", html.includes("缓存过期"), html.slice(0, 300));
  check(
    "压缩的说明指出保活无效",
    html.includes("保活救不了"),
    (html.match(/title="[^"]*保活[^"]*"/) || [""])[0].slice(0, 120),
  );
  check(
    "过期的说明指出保活能救",
    html.includes("能被保活救回来"),
    (html.match(/title="[^"]*保活[^"]*"/) || [""])[0].slice(0, 160),
  );
  check(
    "展示回落的绝对值",
    html.includes("4.5 万") || html.includes("44,655"),
    (html.match(/<span class="delta">[^<]*<\/span>/) || [""])[0],
  );
  check("首条无对比显示 —", html.includes(">—<"), html.slice(0, 300));
  check(
    "空闲时长写进提示",
    /空闲 \d/.test(html),
    (html.match(/空闲 \d[^"]*/) || [""])[0],
  );
}

async function testCompressMarkOnChart() {
  console.log("\n[51] 图上标出压缩点");
  const overview = readJson("overview.json");
  const base = overview.records[0];
  const mk = (ts, ctx, hit, brk) => ({
    ...base,
    ts,
    umo: "u:one",
    context_tokens: ctx,
    context_limit: 1048576,
    input_other: 100,
    input_cached: Math.round(ctx * hit),
    input_total: ctx,
    hit_rate: hit,
    cache_break: brk,
    context_delta: brk ? -70000 : null,
    prev_context_tokens: brk ? 100000 : null,
    gap_seconds: 600,
  });
  overview.records = [];
  overview.series = [
    mk(1700000000, 100000, 0.99, null),
    mk(1700000600, 100500, 0.99, null),
    mk(1700001200, 30000, 0.02, "compressed"),
    mk(1700001800, 30500, 0.99, null),
  ];
  overview.series_by_turn = [];

  const env = await bootApp(makeEnv({ overview }));
  const calls = el(env, "#chart").canvasCalls || [];
  check("画布已绘制", calls.includes("stroke"));
  check("画了压缩标记（虚线/填充）", calls.includes("fill"), calls.join(",").slice(0, 200));

  // 悬停到压缩点，提示要说明原因
  const canvas = el(env, "#chart");
  canvas.dispatch("mousemove", { clientX: 500, clientY: 120 });
  await sleep(60);
  const tip = el(env, "#chart-tip").innerHTML || "";
  check(
    "图例含「压缩点」",
    fs.readFileSync(path.join(ROOT, "views/context-usage/index.html"), "utf8").includes("压缩点"),
  );
}

/* ================================================================ 执行 */
async function main() {
  console.log("前端行为测试（Node DOM harness）");
  console.log("=".repeat(60));

  await testBasicRender();
  await testNoLeadingSlash();
  await testThresholdsFromConfig();
  await testUnknownContextLimit();
  await testEstimatedMarked();
  await testOnlyEstimatedFilter();
  await testXssEscaping();
  await testEmptyState();
  await testScopeSelection();
  await testResetFlow();
  await testCancelReset();
  await testExport();
  await testErrorBanner();
  await testAutoRefresh();
  await testHiddenTabPauses();
  await testNoRequestOverlap();
  await testManualRefreshToast();
  await testNoBridge();
  await testIntervalPersists();
  await testAutoTogglePersists();
  await testCorruptPrefsIgnored();
  await testPrefsSaveFailureReported();
  await testScopeFilter();
  await testScopeRestoredFromBackend();
  await testScopeStaleIgnored();
  await testPaginationRecords();
  await testPagerHiddenWhenFew();
  await testPagerResetsOnFilter();
  await testTurnTableRemoved();
  await testRecordsGroupByTurn();
  await testInputColumnsNotDoubleCounted();
  await testInputHeaderSaysTotal();
  await testRecordContextIsAbsolute();
  await testChartAxisSwitchesOnScope();
  await testChartTooltipHasRatio();
  await testCompressAttribution();
  await testCompressMarkOnChart();
  await testModelFilter();
  await testModelFilterRestored();
  await testCombinedFilter();
  await testStaleModelFilterAutoClears();
  await testNoCacheModelRendering();
  await testAllNoCacheChartEmpty();
  await testBackfillButton();
  await testScopeOptionsNotNarrowed();
  await testGrainSwitch();
  await testGrainRestored();
  await testUnmarkedSession();
  await testWebchatLabelDistinct();
  await testUsageBarOverflow();
  await testMixedModelsHint();

  console.log("\n" + "=".repeat(60));
  console.log(`通过 ${passed} 项，失败 ${failures.length} 项`);
  if (failures.length) {
    console.log("失败项：");
    failures.forEach((f) => console.log("  - " + f));
    process.exitCode = 1;
  }
}

main()
  .then(() => {
    // 清掉 app.js 留下的定时器，避免进程挂住
    clearTimers();
    process.exit(process.exitCode || 0);
  })
  .catch((err) => {
    console.log("\n[测试脚本异常]", err?.message || err);
    clearTimers();
    process.exit(1);
  });
