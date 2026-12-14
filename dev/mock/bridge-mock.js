/* 本地联调用的 bridge 伪造层。
 *
 * 真实环境里 AstrBot 会注入 /api/plugin/page/bridge-sdk.js，提供
 * window.AstrBotPluginView。这里在浏览器里伪造同样的 API，让视图代码
 * 可以完全不改就在纯本地跑起来。
 *
 * 只在 dev/mock_server.py 托管的页面里注入，不会被发布。
 */
(function attachMockBridge() {
  const CHANNEL = "astrbot-plugin-page";
  const API_PREFIX = "/api/plug/astrbot_plugin_context_usage/";

  const context = {
    pluginName: "astrbot_plugin_context_usage",
    displayName: "上下文与缓存观测",
    pageName: "context-usage",
    pageTitle: "观测面板",
    locale: "zh-CN",
    isDark: window.matchMedia?.("(prefers-color-scheme: dark)").matches || false,
    themeColors: {},
    target: "plugin_page",
    i18n: {},
    mock: true,
  };

  function buildUrl(endpoint, params) {
    const clean = String(endpoint || "").replace(/^\/+/, "");
    const url = new URL(API_PREFIX + clean, window.location.origin);
    for (const [key, value] of Object.entries(params || {})) {
      if (value === undefined || value === null || value === "") continue;
      url.searchParams.set(key, String(value));
    }
    return url.toString();
  }

  async function call(endpoint, params, method) {
    const paramsInQuery = method === "GET";
    const url = paramsInQuery ? buildUrl(endpoint, params) : buildUrl(endpoint, null);
    const response = await fetch(url, {
      method,
      headers: paramsInQuery ? {} : { "Content-Type": "application/json" },
      body: paramsInQuery ? undefined : JSON.stringify(params || {}),
    });
    const text = await response.text();
    let data;
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { raw: text };
    }
    if (!response.ok || data?.status === "error") {
      throw Object.assign(new Error(data?.message || `HTTP ${response.status}`), {
        status: response.status,
        data,
      });
    }
    return data;
  }

  // 主题变量：跟宿主一致的 CSS 变量名
  const tokens = {
    primary: "#3c96ca",
    secondary: "#2f86bd",
    "on-primary": "#ffffff",
    text: "#1b1c1d",
    "text-secondary": "#000000aa",
    background: "#ffffff",
    surface: "#ffffff",
    border: "#d0d0d0",
    error: "#f44336",
  };
  for (const [name, value] of Object.entries(tokens)) {
    document.documentElement.style.setProperty(`--astrbot-color-${name}`, value);
  }

  window.AstrBotPluginView = {
    async ready() {
      return context;
    },
    getContext() {
      return context;
    },
    getLocale() {
      return context.locale;
    },
    getI18n() {
      return context.i18n;
    },
    t(key, fallback) {
      return fallback || key;
    },
    onContext(handler) {
      if (typeof handler === "function") handler(context);
      return () => {};
    },
    apiGet(endpoint, params) {
      return call(endpoint, params, "GET");
    },
    apiPost(endpoint, body) {
      return call(endpoint, body, "POST");
    },
    upload() {
      return Promise.reject(new Error("mock 未实现 upload"));
    },
    async download(endpoint, params, filename) {
      const response = await fetch(buildUrl(endpoint, params));
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename || "download.csv";
      link.click();
      URL.revokeObjectURL(url);
      return { status: "ok" };
    },
    subscribeSSE() {
      return Promise.reject(new Error("mock 未实现 SSE"));
    },
    unsubscribeSSE() {
      return Promise.resolve();
    },
  };
  window.AstrBotPluginPage = window.AstrBotPluginView;

  // 和真机一样，模拟一次宿主下发 context 的时序
  window.parent?.postMessage?.(
    { channel: CHANNEL, kind: "context", context },
    window.location.origin,
  );

  console.info("[mock bridge] 已注入，接口前缀", API_PREFIX);
})();
