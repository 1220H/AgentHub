const $ = s => document.querySelector(s);
const NAMES = { claude: "Claude", chatgpt: "ChatGPT", hub: "AgentHub" };
$("#ver").textContent = "v" + chrome.runtime.getManifest().version;
function ago(t) { const s = (Date.now() - t) / 1000; return s < 60 ? "刚刚" : s < 3600 ? Math.round(s / 60) + " 分钟前" : s < 86400 ? Math.round(s / 3600) + " 小时前" : new Date(t).toLocaleString(); }
async function draw() {
  const { status = {}, hub = "" } = await chrome.storage.local.get(["status", "hub"]);
  $("#hub").value = hub;
  const keys = Object.keys(status);
  $("#st").innerHTML = keys.length ? keys.map(k => { const s = status[k]; const x = s.stats || {};
    return `<div class="row"><b>${NAMES[k] || k} <span class="${s.ok ? "ok" : "bad"}">${s.ok ? "✓ 正常" : "✗ 失败"}</span></b>
      <span class="mute">${ago(s.t)}${s.ok ? ` · 共 ${x.listed ?? "?"} 个对话，这次更新 ${x.updated ?? 0} 个${x.pending ? `，还有 ${x.pending} 个排队中` : ""}${x.projects ? " · 项目：" + x.projects.join("、") : ""}` : ""}</span>
      ${s.ok ? "" : `<div class="bad">${(s.error || "").replace(/</g, "&lt;")}</div>`}</div>`; }).join("") : `<div class="mute">还没同步过。点“立即同步”。</div>`;
}
$("#go").onclick = async () => { $("#go").disabled = true; $("#go").textContent = "同步中…（第一次会比较久）"; await chrome.runtime.sendMessage({ cmd: "sync" }); $("#go").disabled = false; $("#go").textContent = "立即同步"; draw(); };
$("#rs").onclick = async () => { if (!confirm("清掉同步进度，下次把所有对话重新传一遍？")) return; await chrome.runtime.sendMessage({ cmd: "reset" }); $("#go").click(); };
$("#hub").onchange = e => chrome.storage.local.set({ hub: e.target.value.trim().replace(/\/$/, "") });
draw(); setInterval(draw, 3000);
