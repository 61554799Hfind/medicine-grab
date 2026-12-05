// ============================================================
// 用途：Cloudflare Workers 定时调用 GitHub Actions 的 workflow_dispatch 接口，
//       让每天几条抓取线在**早上的准点**跑起来（GitHub 自己的 cron 在本仓库长期迟到 5~8 小时）。
//
// 七条 workflow 挂在五条 cron 上（北京时间）—— 一个时点可以 dispatch 多条线：
//   08:05 供应商  ──▶ supplier-daily.yml（药通网+康美+中香+天地网供货，6~8 分钟）
//   08:15 康美价格 ──▶ spice-daily.yml（阿里云 07:30 已抓完，这里只推表）
//   08:35 求购    ──▶ purchase-daily.yml + ymt-daily.yml（一亩田求购+价格，3~5 分钟）
//   08:45 药材价格 ──▶ daily-crawl.yml（约 1 小时）
//   09:50 中香价格 ──▶ zx-price-daily.yml + zyctd-daily.yml（天地网价格+走势，约 20 分钟）
//
// ⚠️ Cloudflare 免费版每个账户最多 5 条 Cron Trigger，正好用完；账户里别的 Worker 别再占 cron。
// 所以新增的两条线（天地网价格、一亩田）**没有占新 cron**，而是复用 08:35 / 09:50 两个时点，
// 由 scheduled 处理器一次 dispatch 两条 workflow。
//
// ⚠️ 2026-11-18 修的坑：原来按 event.cron 的**原始字符串**查表，Cloudflare 触发器里若写成
//    "05 0 * * *"（带前导零）或多余空格，就匹配不上 → 兜底 daily-crawl.yml，
//    表现就是「不管配了几条，只有药通网那条准时跑」。现在 norm() 先压空格、再去前导零。
//    v3 起：直接打开 Worker 网址只做自检、不再误触发任何 workflow；要测试必须带 /?wf=xxx。
//
// 部署：浏览器里把整段粘到 Cloudflare Workers 的编辑器，点 Deploy。
// 然后在 Worker「设置 → 触发器 → Cron 触发器」里加下面 ROUTES 里的五条（UTC），表达式必须一模一样。
// 令牌不写代码里，存在「变量和密钥」，名字固定 GH_DISPATCH_TOKEN。
// ============================================================

const REPO = "61554799Hfind/medicine-grab";
const BUILD = "v5 2026-12-05 加天地网+一亩田（5 条 cron 触发 7 条 workflow）";

// 键是 UTC 表达式；注释是北京时间。改时间要同时改这里和 Cloudflare 触发器，两边必须一致。
// 值可以是**一个 workflow 数组**：同一个时点触发多条线（免费版只有 5 条 cron，靠这个扩容）。
const ROUTES = {
  "5 0 * * *":  { wfs: ["supplier-daily.yml"], label: "供应商 药通网+康美+中香+天地网（北京 08:05，6~8 分钟）" },
  "15 0 * * *": { wfs: ["spice-daily.yml"],    label: "康美药材价格推表（北京 08:15，数据阿里云 07:30 已备好）" },
  "35 0 * * *": { wfs: ["purchase-daily.yml", "ymt-daily.yml"],
                  label: "个人求购 药通网+中香 + 一亩田求购与价格（北京 08:35，3~5 分钟）" },
  "45 0 * * *": { wfs: ["daily-crawl.yml"],    label: "药通网药材价格（北京 08:45，约 1 小时）" },
  "50 1 * * *": { wfs: ["zx-price-daily.yml", "zyctd-daily.yml"],
                  label: "中香香料价格 + 天地网价格走势（北京 09:50，排最后避开 Google 配额）" },
};

// 匹配不上时的兜底（宁可多跑一次价格线，也不要静默什么都不做）
const FALLBACK_WF = "daily-crawl.yml";

// 手动测试用：/ ?wf=xxx
const ALIAS = {
  supplier: "supplier-daily.yml",
  purchase: "purchase-daily.yml",
  price: "daily-crawl.yml",
  spice: "spice-daily.yml",
  zx: "zx-price-daily.yml",
  zyctd: "zyctd-daily.yml",
  ymt: "ymt-daily.yml",
};

// Cloudflare 可能把 "5 0 * * *" 传成 "05 0 * * *" 或多空格，统一压空格 + 去分/时前导零再比
const norm = (s) => String(s || "").trim().split(/\s+/).map((x, i) => {
  if (i < 2 && /^0\d$/.test(x)) return String(parseInt(x, 10));  // "05" → "5"
  return x;
}).join(" ");

async function dispatch(env, workflow) {
  const url = `https://api.github.com/repos/${REPO}/actions/workflows/${workflow}/dispatches`;
  const res = await fetch(url, {
    method: "POST",
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${env.GH_DISPATCH_TOKEN}`,
      "Content-Type": "application/json",
      "User-Agent": "medicine-cron-trigger",
    },
    body: JSON.stringify({ ref: "main" }),
  });
  const text = await res.text();
  return { status: res.status, body: text.slice(0, 300) };
}

export default {
  // 到点自动触发（时间在 Cloudflare 的 Cron Triggers 里配）
  async scheduled(event, env, ctx) {
    const cron = norm(event.cron);
    const hit = ROUTES[cron];
    if (!hit) {
      console.log(
        `[定时] ⚠️ 未匹配 cron="${cron}"（原始 "${event.cron}"）→ 走兜底 ${FALLBACK_WF}。` +
        `请核对 Cloudflare 触发器里的表达式，应与 ROUTES 的键完全一致：${Object.keys(ROUTES).join(" / ")}`
      );
    } else {
      console.log(`[定时] cron="${cron}" → ${hit.wfs.join(" + ")}（${hit.label}）`);
    }
    const wfs = hit ? hit.wfs : [FALLBACK_WF];
    for (const wf of wfs) {
      const r = await dispatch(env, wf);
      console.log(`[定时] ${wf} status=${r.status} body=${r.body}`);
    }
  },

  // 浏览器打开 Worker 网址：
  //   /                 → 配置自检（列出应有 5 条触发器，不触发任何 workflow）
  //   /routes           → 同上
  //   /?wf=supplier     → 立即触发供应商线
  //   /?wf=spice        → 康美价格推表
  //   /?wf=purchase     → 求购线
  //   /?wf=price        → 药通网药材价格线
  //   /?wf=zx           → 中香香料价格线
  //   /?wf=zyctd        → 中药材天地网价格 + 走势（09:50 那一档）
  //   /?wf=ymt          → 一亩田求购 + 价格（08:35 那一档）
  async fetch(request, env, ctx) {
    const u = new URL(request.url);

    if (u.pathname === "/routes" || u.pathname === "/") {
      const lines = Object.entries(ROUTES).map(
        ([cron, v]) => `${cron}\t${v.wfs.join(" + ")}\t${v.label}`
      );
      const isRoot = u.pathname === "/";
      return new Response(
        `BUILD: ${BUILD}\n` +
        (isRoot ? `（本页只是自检，没有触发任何 workflow；要测试请加 /?wf=supplier 等参数）\n` : "") +
        `\n在 Cloudflare「触发器 → Cron 触发器」里必须有下面这 ${lines.length} 条（UTC，写 05 或 5 都能匹配）：\n\n` +
        lines.join("\n") +
        `\n\n可手动测试的入口：\n` +
        Object.entries(ALIAS).map(([k, v]) => `  /?wf=${k}\t→ ${v}`).join("\n") +
        `\n`,
        { headers: { "content-type": "text/plain; charset=utf-8" } }
      );
    }

    const q = (u.searchParams.get("wf") || "").toLowerCase();
    const wf = ALIAS[q] || FALLBACK_WF;
    const r = await dispatch(env, wf);
    const tip =
      r.status === 204
        ? `✅ 成功！已触发 ${wf}，去 GitHub Actions 页面看新运行。`
        : r.status === 401 || r.status === 403
          ? "❌ 令牌不对，或没给 Actions: Read and write 权限。"
          : r.status === 404
            ? `❌ 仓库名或 workflow 文件名写错了（${wf}）。`
            : "⚠️ 没见过的返回码，把下面内容发出来看看。";
    return new Response(`${tip}\nworkflow: ${wf}\ncron(应有): ${Object.keys(ROUTES).join(" / ")}\nstatus: ${r.status}\n${r.body}\n`, {
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  },
};
