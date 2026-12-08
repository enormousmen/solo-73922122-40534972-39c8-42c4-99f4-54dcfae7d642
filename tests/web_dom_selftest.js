// 网页 DOM 自测: 用 jsdom 执行 /congestion 与 / 的真实内联 JS,
// 把页面里的 fetch 桥接到对运行中 Flask 服务的真实 HTTP 调用,
// 然后模拟点击: 载入剧本 -> 逐拍推进 -> 核对发帧顺序/等待拍/请求三态 ->
// 收敛后 HA#6 应答排队 -> 清空重开 -> 自动推进 -> 原演练入口。
//
// 用法(需要 Node 18+ 与 jsdom):
//   mkdir -p /tmp/web-dom && cd /tmp/web-dom && npm install jsdom
//   NODE_PATH=/tmp/web-dom/node_modules node /workspace/tests/web_dom_selftest.js \
//       http://127.0.0.1:8080
// 也可把本文件放进已 `npm install jsdom` 的目录直接 `node web_dom_selftest.js`。
const { JSDOM, VirtualConsole } = require("jsdom");

const BASE = (process.argv[2] || "http://127.0.0.1:8080").replace(/\/$/, "");
let pass = 0, fail = 0;
const failures = [];
function check(name, cond, extra = "") {
  if (cond) { pass++; console.log("  ✔ " + name); }
  else { fail++; failures.push(name); console.log("  ✘ " + name + "  " + extra); }
}
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
async function waitUntil(fn, timeout = 6000, label = "") {
  const t0 = Date.now();
  while (Date.now() - t0 < timeout) {
    let v;
    try { v = fn(); } catch (e) { v = undefined; }
    if (v) return v;
    await sleep(40);
  }
  throw new Error("waitUntil 超时: " + label);
}

async function loadPage(path) {
  const html = await (await fetch(BASE + path)).text();
  const vc = new VirtualConsole();
  const jsErrors = [];
  vc.on("jsdomError", (e) => {
    const msg = (e && e.message) || String(e);
    // jsdom 不实现跨页导航, 点击"回到原演练"时的 navigation 报错是预期的
    if (/Not implemented: navigation/.test(msg)) return;
    jsErrors.push(msg);
  });
  const dom = new JSDOM(html, { runScripts: "dangerously", pretendToBeVisual: true,
                                virtualConsole: vc, url: BASE + path });
  const { window } = dom;
  window.addEventListener("error", (e) => jsErrors.push(String(e.error || e.message)));
  // 桥接 fetch 到 Node 全局 fetch(页面使用相对 URL)
  window.fetch = (url, opt) => globalThis.fetch(new URL(String(url), BASE).href, opt);
  await sleep(100); // 让首屏 render() 完成
  return { dom, window, document: window.document, jsErrors };
}

function cellText(row, i) { return row.cells[i] ? row.cells[i].textContent.trim() : ""; }

(async () => {
  // 可重复执行: 先用 Node 侧 fetch 把两套引擎都重置到初始空状态
  for (const p of ["/api/cong/reset", "/api/reset"]) {
    try { await fetch(BASE + p, { method: "POST" }); } catch (e) { /* 服务未起则后续报错 */ }
  }

  console.log("== A. 拥塞页首屏(空状态) ==");
  const page = await loadPage("/congestion");
  const { document: doc, window: win, jsErrors } = page;
  check("首屏无 JS 错误", jsErrors.length === 0, jsErrors.join(" | "));
  check("拍号徽标=第 0 拍", doc.getElementById("beat-pill").textContent.trim() === "第 0 拍",
        doc.getElementById("beat-pill").textContent);
  check("队列徽标=积压 0", /积压\s*0/.test(doc.getElementById("queue-badge").textContent));
  check("发帧表空态文案", doc.getElementById("send-body").textContent.includes("尚未有帧发出"));
  check("请求台账空态文案", doc.getElementById("req-box").textContent.includes("暂无请求"));
  check("公平面板提示未形成窗口", doc.getElementById("fairness-box").textContent.includes("尚未形成"));
  check("存在推进一拍按钮", !!doc.getElementById("btn-step"));
  check("存在一键剧本按钮", !!doc.querySelector('button[onclick="loadScenario()"]'));
  check("存在重置并回原演练按钮", !!doc.querySelector('button[onclick="resetCong(true)"]'));
  check("返回原演练链接 href=/", !!doc.querySelector('a.nav[href="/"]'));

  console.log("== B. 点击'一键载入争用自测剧本' ==");
  doc.querySelector('button[onclick="loadScenario()"]').click();
  await waitUntil(() => doc.getElementById("beat-pill").textContent.includes("第 1 拍"), 6000, "scenario beat");
  check("载入后拍号=第 1 拍", doc.getElementById("beat-pill").textContent.trim() === "第 1 拍");
  check("队列徽标=积压 5", /积压\s*5/.test(doc.getElementById("queue-badge").textContent),
        doc.getElementById("queue-badge").textContent);
  check("轨道渲染 5 个队列芯片", doc.querySelectorAll("#cong-track .qchip").length === 5,
        String(doc.querySelectorAll("#cong-track .qchip").length));
  let rows = doc.querySelectorAll("#send-body tr");
  check("发帧顺序表已有 1 行(Q1 预热)", rows.length === 1, String(rows.length));
  check("首行次序=1 且等待=1", cellText(rows[0], 0) === "#1" && cellText(rows[0], 6) === "1",
        Array.from(rows[0].cells).map(c => c.textContent.trim()).join(" | "));
  const sumN = () => doc.querySelector(".status-summary .box.q .n").textContent.trim();
  const sumA = () => doc.querySelector(".status-summary .box.a .n").textContent.trim();
  const sumX = () => doc.querySelector(".status-summary .box.x .n").textContent.trim();
  check("台账汇总: 排队3 / 已答2(含#1#2? 此时#1#2已答) / 无答0",
        sumN() === "3" && sumA() === "2" && sumX() === "0",
        `q=${sumN()} a=${sumA()} x=${sumX()}`);
  check("请求卡片 5 张", doc.querySelectorAll(".req-card").length === 5);
  check("顶部主徽标=当前主 GW2", doc.getElementById("master-pill").textContent.includes("GW2"));
  check("切主按钮已禁用", doc.getElementById("btn-switch").disabled === true);

  console.log("== C. 连续点击'推进一拍' 5 次, 核对次序/等待/公平 ==");
  const perBeat = [
    { beat: 2, qid: "Q5", wait: "1", cls: "免费 ARP" },
    { beat: 3, qid: "Q2", wait: "2", cls: "普通帧" },
    { beat: 4, qid: "Q6", wait: "3", cls: "免费 ARP" },
    { beat: 5, qid: "Q3", wait: "4", cls: "普通帧" },
    { beat: 6, qid: "Q4", wait: "5", cls: "普通帧" },
  ];
  for (const exp of perBeat) {
    doc.getElementById("btn-step").click();
    await waitUntil(() => doc.getElementById("beat-pill").textContent.includes(`第 ${exp.beat} 拍`),
                    6000, "beat " + exp.beat);
    const box = doc.getElementById("step-box").textContent;
    check(`第${exp.beat}拍本拍框含 ${exp.qid} / ${exp.cls} / 等待${exp.wait}拍`,
          box.includes(exp.qid) && box.includes(exp.cls) && box.includes(`等待 ${exp.wait} 拍`),
          box.replace(/\s+/g, " ").slice(0, 220));
  }
  rows = doc.querySelectorAll("#send-body tr");
  check("发帧顺序表共 6 行", rows.length === 6, String(rows.length));
  const waits = Array.from(rows).map(r => cellText(r, 6));
  check("等待拍数列 = 1,1,2,3,4,5", waits.join(",") === "1,1,2,3,4,5", waits.join(","));
  const orders = Array.from(rows).map(r => cellText(r, 0));
  check("次序列 = #1..#6", orders.join(",") === "#1,#2,#3,#4,#5,#6", orders.join(","));
  check("等待速览含 GARP Q5 等1 / Q6 等3",
        doc.getElementById("wait-strip").textContent.includes("Q5") &&
        doc.getElementById("wait-strip").textContent.includes("Q6"));
  const fw = doc.querySelector("#fairness-box .fw");
  check("公平窗口卡片为 ok 且含'满足公平约束'",
        fw && fw.classList.contains("ok") && fw.textContent.includes("满足公平约束"),
        fw ? fw.textContent.slice(0, 200) : "无窗口");
  check("公平违反次数=0", doc.getElementById("fairness-summary").textContent.includes("违反次数: 0"));
  check("台账汇总终态: 排队0 / 已答2 / 无答3",
        sumN() === "0" && sumA() === "2" && sumX() === "3",
        `q=${sumN()} a=${sumA()} x=${sumX()}`);
  const tags = Array.from(doc.querySelectorAll(".req-card .tag")).map(t => t.textContent.trim());
  check("请求状态标签含 2 个'终端已收到应答'与 3 个'最终无应答'",
        tags.filter(t => t === "终端已收到应答").length === 2 &&
        tags.filter(t => t === "最终无应答").length === 3, tags.join("|"));
  check("无应答卡片展示具体原因(GW1/防环)",
        doc.getElementById("req-box").textContent.includes("防环丢弃") ||
        doc.getElementById("req-box").textContent.includes("GW1"));
  check("事件时间线有 beat-send 记录", doc.querySelectorAll("#events .ev.k-beat-send").length >= 5);
  check("页面全程无 JS 错误", page.jsErrors.length === 0, page.jsErrors.join(" | "));

  console.log("== D. 收敛后从 HA 试发 #6: 应答帧排队, 再一拍获答 ==");
  doc.querySelector('button[onclick="sendReq(\'HA\')"]').click();
  await waitUntil(() => sumN() === "1", 6000, "HA#6 queued");
  check("HA#6 后汇总 排队1/已答2", sumN() === "1" && sumA() === "2", `q=${sumN()} a=${sumA()}`);
  check("请求卡片出现'应答帧在 SW2→SW1 队列'", doc.getElementById("req-box").textContent.includes("应答帧"));
  doc.getElementById("btn-step").click();
  await waitUntil(() => doc.getElementById("beat-pill").textContent.includes("第 7 拍"), 6000, "beat7");
  check("第7拍后汇总 排队0/已答3/无答3",
        sumN() === "0" && sumA() === "3" && sumX() === "3",
        `q=${sumN()} a=${sumA()} x=${sumX()}`);
  const cards = Array.from(doc.querySelectorAll(".req-card"));
  const card6 = cards.find(c => c.textContent.includes("请求 #6"));
  check("#6 卡片状态=终端已收到应答且落点拍 7",
        card6 && card6.textContent.includes("终端已收到应答") && card6.textContent.includes("落点拍 7"),
        card6 ? card6.textContent.replace(/\s+/g, " ").slice(0, 200) : "无#6");

  console.log("== E. 清空重开(留在本页) ==");
  doc.querySelector('button[onclick="resetCong(false)"]').click();
  await waitUntil(() => doc.getElementById("beat-pill").textContent.trim() === "第 0 拍", 6000, "reset");
  check("重置后拍号=0", doc.getElementById("beat-pill").textContent.trim() === "第 0 拍");
  check("重置后发帧表回空态", doc.getElementById("send-body").textContent.includes("尚未有帧发出"));
  check("重置后请求台账回空态", doc.getElementById("req-box").textContent.includes("暂无请求"));

  console.log("== F. 自动推进开关(空队列首拍后自动停) ==");
  doc.getElementById("btn-auto").click();
  await sleep(1400);
  check("自动按钮恢复为'⏩ 自动推进'(已自动停止)",
        doc.getElementById("btn-auto").textContent.trim() === "⏩ 自动推进",
        doc.getElementById("btn-auto").textContent);
  check("空队列自动推进了 1 个空转拍(第 1 拍)",
        doc.getElementById("beat-pill").textContent.trim() === "第 1 拍",
        doc.getElementById("beat-pill").textContent);
  check("拥塞页全程无 JS 错误", page.jsErrors.length === 0, page.jsErrors.join(" | "));
  win.close();

  console.log("== G. 原演练首页与拥塞入口 ==");
  const home = await loadPage("/");
  const hdoc = home.document;
  const recoveryText = hdoc.getElementById("recovery-box").textContent;
  check("原演练首页渲染恢复状态框(三态之一)",
        /初始状态|收敛中|已恢复/.test(recoveryText), recoveryText.replace(/\s+/g, " ").slice(0, 120));
  const entryBtns = hdoc.querySelectorAll('button[onclick="enterCong()"]');
  check("原演练页有 enterCong 入口按钮(>=2)", entryBtns.length >= 2, String(entryBtns.length));
  let resetCalled = false;
  const origFetch = home.window.fetch;
  home.window.fetch = async (url, opt) => {
    if (String(url).includes("/api/cong/reset")) resetCalled = true;
    return origFetch(url, opt);
  };
  entryBtns[0].click();
  await sleep(500);
  check("点击入口先调用 /api/cong/reset(从空状态进入)", resetCalled);
  check("原演练首页无 JS 错误(navigation 未实现除外)", home.jsErrors.length === 0,
        home.jsErrors.join(" | "));
  home.window.close();

  console.log("\n结果(网页 DOM 自测): " + pass + " 通过, " + fail + " 失败");
  process.exit(fail ? 1 : 0);
})().catch((e) => { console.error("runner 异常:", e); process.exit(2); });
