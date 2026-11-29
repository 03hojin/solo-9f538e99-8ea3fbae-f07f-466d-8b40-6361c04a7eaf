// UI smoke for the interruption-drill feature: drives the real page in jsdom
// against live services.  The hard-exit path cannot run inside one jsdom
// process (os._exit kills the gunicorn worker, not the browser), so this
// script:
//   1. prepares an interrupted round through the API (the worker respawns
//      itself, exactly like the button flow would), then
//   2. loads the page fresh and verifies the restored round renders with the
//      resume control and works end-to-end;
//   3. separately verifies the view-only (detached round) UI.
// Run with: JSDOM_PATH=... node powerdrill/tests/ui_interrupt.mjs <web_url>
const jsdomPath = process.env.JSDOM_PATH || "jsdom";
const { JSDOM } = await import(jsdomPath);

const base = process.argv[2] || "http://127.0.0.1:8200";
// The simulator URL is only needed for the out-of-band PDU reset scenario;
// default to the web URL's host on port 8201, override with PDU_URL.
const simBase = process.env.PDU_URL
  || base.replace(/:\d+\/?$/, (m) => ":" + (process.env.SIM_PORT || "8201"));
const results = [];
const ok = (name) => { results.push(`PASS ${name}`); console.log(`PASS ${name}`); };
const fail = (name, detail) => { results.push(`FAIL ${name}: ${detail}`); console.log(`FAIL ${name}: ${detail}`); };
const assert = (cond, name, detail = "") => cond ? ok(name) : fail(name, detail);
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const post = (path, body) => fetch(new URL(path, base), {
  method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
}).then(r => r.json());
const getState = () => fetch(new URL("/api/state", base)).then(r => r.json());
process.on("unhandledRejection", (e) => console.log("UNHANDLED:", e && e.message || e));

const CFG = {
  hosts: [
    { name: "a", start_w: 600, start_s: 5, steady_w: 100 },
    { name: "b", start_w: 600, start_s: 5, steady_w: 100 },
    { name: "c", start_w: 600, start_s: 5, steady_w: 100 },
  ],
  cap_w: 1100, deadline: 30,
};

async function waitFor(pred, tries = 60) {
  for (let i = 0; i < tries; i++) {
    if (await pred()) return true;
    await sleep(250);
  }
  return false;
}

function loadPage() {
  return (async () => {
    const html = await (await fetch(new URL("/", base))).text();
    const dom = new JSDOM(html.replace(/<script>[\s\S]*?<\/script>/, "<script>window.__deferred=1</script>"), {
      url: base + "/", runScripts: "dangerously", pretendToBeVisual: true,
    });
    const { window } = dom;
    window.fetch = (url, opt) => fetch(new URL(url, base), opt);
    window.alert = () => {};
    const scriptBody = html.match(/<script>([\s\S]*?)<\/script>/)[1];
    window.eval(scriptBody);
    await sleep(800);
    const doc = window.document;
    return { window, doc, $: (id) => doc.getElementById(id),
             click: (el) => el.dispatchEvent(new window.MouseEvent("click", { bubbles: true })) };
  })();
}

// ---------------- scenario 1: interrupted round renders and resumes ----------------
await post("/api/reset", {});
await post("/api/config", CFG);
await post("/api/start", {});
for (let i = 0; i < 9; i++) await post("/api/tick", { seconds: 1 });
// before_close crash: the fetch rejects when the worker exits; ignore it.
try { await post("/api/tick", { seconds: 5, interrupt: "before_close" }); } catch (e) { /* expected */ }
await waitFor(async () => (await fetch(new URL("/healthz", base))).ok);
await sleep(500);
const crashed = await getState();
assert(crashed.now === 10, "中断后服务重启，时钟停在已走完的 10s", `now=${crashed.now}`);
assert(crashed.pending_tick && crashed.pending_tick.target_now === 14, "状态含未完成的推进（目标 14s）");
assert(crashed.round_status === "live", "配电端未重启，轮次仍为 live");

let page = await loadPage();
let { doc, $, click } = page;
assert($("roundPill").textContent.includes(crashed.sim_round_id), "页头显示轮次标识");
assert($("resumeRow").style.display !== "none", "显示接续按钮行");
assert($("resumeHint").textContent.includes("14"), "接续提示含原目标秒 14", $("resumeHint").textContent);
assert($("interruptMode").value === "none", "中断下拉默认不中断");
const opts = [...$("interruptMode").options].map(o => o.value);
assert(opts.join(",") === "none,before_close,after_close", "中断下拉含两个退出点", opts.join(","));

click($("resumeBtn"));
await waitFor(() => getState().then(s => s.pending_tick === null && s.now === 14));
const resumed = await getState();
assert(resumed.now === 14 && resumed.pending_tick === null, "点击接续后到达原目标 14s 且清空中断标记");
const cHost = resumed.hosts.find(h => h.name === "c");
assert(cHost.on_at === 10, "未发出的合闸按原排程在 10s 办理", JSON.stringify(cHost));
assert(resumed.sim.refused === 0, "接续过程配电端 0 次拒绝");

// reload: everything still there, no resume row any more
page = await loadPage();
({ doc, $, click } = page);
assert($("resumeRow").style.display === "none", "接续完成后接续行隐藏");
assert($("clockPill").textContent.includes("14"), "重开网页仍显示 t=14s");

// ---------------- scenario 2: point B back-fill is visible on the page ----------------
await post("/api/reset", {});
await post("/api/config", CFG);
await post("/api/start", {});
for (let i = 0; i < 9; i++) await post("/api/tick", { seconds: 1 });
try { await post("/api/tick", { seconds: 5, interrupt: "after_close" }); } catch (e) { /* expected */ }
await waitFor(async () => (await fetch(new URL("/healthz", base))).ok);
await sleep(500);
page = await loadPage();
({ doc, $, click } = page);
const bodyText = $("hostState").textContent;
assert(bodyText.includes("恢复补记"), "页面显示合闸补记说明", bodyText.slice(0, 120));
assert($("resumeRow").style.display !== "none", "点 B 中断后同样可接续");
click($("resumeBtn"));
await waitFor(() => getState().then(s => s.pending_tick === null));
const s2 = await getState();
assert(s2.now === 14, "点 B 接续到 14s");
assert(s2.sim.refused === 0, "补记未重发合闸（配电端拒绝数为 0）");
const c2 = s2.hosts.find(h => h.name === "c");
assert(c2.on_at === 10, "补记的实际合闸时刻为 10s");

// ---------------- scenario 3: PDU wipe -> old round view-only ----------------
for (let i = 0; i < 3; i++) await post("/api/tick", { seconds: 1 });
const oldRound = (await getState()).sim_round_id;
await fetch(new URL("/api/reset", simBase), {
  method: "POST", headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ cap_w: 1100, hosts: [] }),
});
// The read-path reconciliation is throttled; wait until the API reports it.
await waitFor(() => getState().then(s => s.round_status === "detached"));
page = await loadPage();
({ doc, $, click } = page);
await sleep(300);
const s3 = await getState();
assert(s3.round_status === "detached" && s3.view_only === true, "配电端重置后旧轮 detached/只读");
assert($("roundPill").textContent.includes("旧轮只读"), "页头显示旧轮只读标识");
assert($("banner").textContent.includes("不能再拨钟"), "横幅说明旧轮只供查看", $("banner").textContent);
assert($("stepBtn").disabled === true, "只读时前进按钮禁用");
assert($("step5Btn").disabled === true, "只读时前进 5 秒按钮禁用");
assert($("interruptMode").disabled === true, "只读时中断下拉禁用");
assert($("resumeRow").style.display === "none", "只读时不显示接续");
assert($("clockPill").textContent.includes(String(s3.now)), "旧轮已走秒数仍可查看");

const fatal = results.filter(r => r.startsWith("FAIL"));
console.log(`\n${results.length - fatal.length}/${results.length} UI interruption checks passed`);
try { page.window.close(); } catch (e) {}
process.exit(fatal.length ? 1 : 0);
