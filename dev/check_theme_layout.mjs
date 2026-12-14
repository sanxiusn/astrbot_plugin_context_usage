// 暗色模式与布局自检：解析 style.css，确认不写死浅色、不依赖外部资源
import fs from "node:fs";

const css = fs.readFileSync("views/context-usage/style.css", "utf8");
const html = fs.readFileSync("views/context-usage/index.html", "utf8");

const problems = [];
const ok = (label, pass, detail = "") => {
  console.log(`${pass ? "PASS" : "FAIL"}  ${label}${detail ? "  -> " + detail : ""}`);
  if (!pass) problems.push(label);
};

// 1. 颜色一律走变量或宿主变量，不能出现裸浅色
const hardColors = [
  ...css.matchAll(/#[0-9a-fA-F]{3,8}\b/g),
  ...css.matchAll(/\brgba?\([^)]+\)/g),
  ...css.matchAll(/\bhsla?\([^)]+\)/g),
].map((m) => m[0]);

// 允许出现在 var() 的兜底值里；这里检查「属性值直接写死颜色」的位置
const bareColorProps = [];
for (const line of css.split("\n")) {
  const trimmed = line.trim();
  if (trimmed.startsWith("--")) continue; // 变量定义行（含兜底）允许
  if (/^\/\*|\*\//.test(trimmed)) continue;
  if (/(^|[\s:])(#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\()/.test(trimmed)) {
    // 排除写在 var(--x, 兜底) 内部的
    const withoutFallbacks = trimmed.replace(/var\([^)]*\)/g, "VAR");
    if (/(^|[\s:])(#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\()/.test(withoutFallbacks)) {
      bareColorProps.push(trimmed.slice(0, 90));
    }
  }
}
ok("属性值不直接写死颜色（都走变量）", bareColorProps.length === 0, bareColorProps.slice(0, 4).join(" | "));
console.log("      出现的颜色字面量总数（含变量兜底）:", hardColors.length);

// 2. 宿主变量都有兜底
const varUses = [...css.matchAll(/var\((--astrbot-color-[a-z-]+)\s*,\s*([^)]+)\)/g)];
ok(
  "宿主变量都带兜底值",
  varUses.length > 0 && varUses.every((m) => m[2].trim().length > 0),
  `${varUses.length} 处`,
);
const bareVars = [...css.matchAll(/var\((--astrbot-color-[a-z-]+)\)/g)].map((m) => m[1]);
ok("没有无兜底的宿主变量引用", bareVars.length === 0, bareVars.join(", "));

// 3. 8 个宿主变量都用了
const names = [...new Set([...css.matchAll(/--astrbot-color-([a-z-]+)/g)].map((m) => m[1]))];
ok(
  "宿主配色变量覆盖齐全",
  names.length >= 8,
  names.join(", "),
);

// 4. 不依赖外部字体 / 图标库
ok("无外部字体引用", !/@import|url\(\s*['"]?https?:/i.test(css));
ok("无 CDN 引用", !/(cdn|unpkg|jsdelivr|googleapis|fontawesome)/i.test(css + html));

// 5. 响应式断点
ok("有手机断点", /@media\s*\(max-width:\s*640px\)/.test(css));
ok("窄屏有布局调整", /@media\s*\(max-width:\s*(1000|640)px\)\s*\{[^}]*\.(scope-select|filter-controls|table)/s.test(css));
ok("宽表格容器可滚动", /\.table-wrap\s*\{[^}]*overflow:\s*auto/s.test(css));

// 6. 表格不撑破
ok("表格容器可滚动", /\.table-wrap\s*\{[^}]*overflow:\s*auto/s.test(css));
ok("长文本截断", /\.clip\s*\{[^}]*text-overflow:\s*ellipsis/s.test(css));

// 7. 无障碍
ok("有 reduced-motion 支持", /prefers-reduced-motion/.test(css));
ok("焦点可见样式", /:focus-visible/.test(css));
ok("canvas 有 aria-label", /aria-label="[^"]*趋势图/.test(html));
ok("表格表头带 scope", /<th scope="col"/.test(html));
ok("弹层是 dialog 角色", /role="dialog"/.test(html) && /aria-modal="true"/.test(html));
ok("toast 有 live region", /aria-live="polite"/.test(html));

// 8. 暗色跟随：宿主注入 data-theme，页面用 color-scheme
ok("声明 color-scheme", /color-scheme:\s*light dark/.test(css));
ok("没有硬编码 isDark 判断", !/isDark/.test(fs.readFileSync("views/context-usage/app.js", "utf8")));

// 9. 图表在高分屏下的上限（避免内存爆炸）
const appJs = fs.readFileSync("views/context-usage/app.js", "utf8");
ok("canvas 有 DPR 上限", /Math\.min\(window\.devicePixelRatio \|\| 1,\s*2\)/.test(appJs));

console.log("\n" + (problems.length ? `失败 ${problems.length} 项` : "全部通过。"));
if (problems.length) process.exitCode = 1;
