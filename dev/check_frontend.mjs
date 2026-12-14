// 前端静态自检：DOM id 接线、禁用项、契约字段覆盖
import fs from "node:fs";

const html = fs.readFileSync("views/context-usage/index.html", "utf8");
const js = fs.readFileSync("views/context-usage/app.js", "utf8");
const css = fs.readFileSync("views/context-usage/style.css", "utf8");

const problems = [];
const ok = (label, pass, detail = "") =>
  console.log(`${pass ? "PASS" : "FAIL"}  ${label}${detail ? "  -> " + detail : ""}`);

// 1. DOM id 接线
const ids = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1]));
const usedIds = new Set([...js.matchAll(/\$\("#([A-Za-z0-9_-]+)"\)/g)].map((m) => m[1]));
const missing = [...usedIds].filter((x) => !ids.has(x));
ok("js 引用的 id 都存在于 html", missing.length === 0, missing.join(", "));

// 2. 不允许直接 fetch
ok("app.js 不含 fetch(", !/\bfetch\s*\(/.test(js));

// 3. bridge 兼容
ok(
  "bridge 新旧全局名都兼容",
  /AstrBotPluginView/.test(js) && /AstrBotPluginPage/.test(js),
);

// 4. endpoint 不带前导斜杠
const endpoints = [...js.matchAll(/call\(\s*"([^"]+)"/g)].map((m) => m[1]);
const badEndpoint = endpoints.filter((e) => e.startsWith("/"));
ok("endpoint 不带前导斜杠", badEndpoint.length === 0, badEndpoint.join(", "));
console.log("      调用到的 endpoint:", [...new Set(endpoints)].join(", "));

// 5. 阈值不写死
ok("阈值从 config 读取", /state\.thresholds/.test(js) && /config\.low_hit_rate/.test(js));
ok("阈值不写死 0.3/0.85 判定", !/<\s*0\.3\b/.test(js) && !/>=\s*0\.85\b/.test(js));

// 6. estimated 有标记
ok("estimated 有视觉标记", /tag-est/.test(js) && /estimated/.test(js));
ok("tag-est 样式已定义", /\.tag-est/.test(css));

// 7. context_limit 未知不假装
ok("context_limit=0 显示占位符", /usage unknown/.test(js) && /usage\.unknown/.test(css));

// 8. 二次确认
ok("清空前二次确认", /id="modal"/.test(html) && /openModal/.test(js));

// 9. 空态
ok("空数据兜底", /id="empty"/.test(html) && /hidden = hasData|empty/.test(js));

// 10. CSS 变量
const vars = [...new Set([...css.matchAll(/--astrbot-color-[a-z-]+/g)].map((m) => m[0]))];
ok("使用宿主 CSS 变量", vars.length >= 6, vars.join(" "));

// 11. 相对路径引用
const assets = [...html.matchAll(/(?:src|href)="(\.[^"]+)"/g)].map((m) => m[1]);
ok("资源用相对路径", assets.length > 0 && assets.every((a) => a.startsWith("./")), assets.join(" "));

// 12. 自动刷新可暂停
ok("自动刷新可关", /id="auto"/.test(html) && /stopAuto/.test(js));
ok("后台标签页暂停", /visibilitychange/.test(js) && /document\.hidden/.test(js));
ok("请求不叠加", /state\.loading/.test(js));

// 13. 契约字段覆盖
// 注意：turn_id 在轮次表移除后视图不再直接读，改由 totals.turns 与
// selected_model 等聚合字段承担，所以不在这里要求。
const required = [
  "input_other", "input_cached", "input_total", "output",
  "context_tokens", "context_limit", "usage_ratio", "hit_rate",
  "peak_context_tokens", "estimated", "estimated_calls", "recent_hit_rate",
  "step", "started_at", "generated_at", "persist",
  // 会话 / 模型双筛选
  "models", "selected_session", "selected_model", "filter",
];
const absent = required.filter((f) => !js.includes(f));
ok("契约字段覆盖", absent.length === 0, absent.join(", "));

// 14. 导出
ok("使用 bridge.download 导出", /bridge\.download/.test(js) || /\.download\(/.test(js));

// 15. 无外部依赖
ok("无 CDN / 外链", !/(https?:)?\/\/(cdn|unpkg|cdnjs|jsdelivr)/i.test(html + css + js));

console.log("\n检查完成。");
