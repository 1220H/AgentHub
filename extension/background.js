// AgentHub 记录同步：定时读取 Claude / ChatGPT 网页里的聊天记录，发给本机的 AgentHub。
// 只读你自己的记录；不会发消息、不会删除；数据只发往本机 AgentHub。
const VERSION = chrome.runtime.getManifest().version;
const DEFAULT_HUB = "http://127.0.0.1:8790";
const PER_RUN = 120;          // 每轮最多拉多少个对话，剩下的 1 分钟后接着拉
const GAP_MS = 700;           // 每个对话之间停一下，别给网站太大压力

class SyncError extends Error { constructor(kind, msg) { super(msg); this.kind = kind; } }
const sleep = ms => new Promise(r => setTimeout(r, ms));
const get = async k => (await chrome.storage.local.get(k))[k];
const set = (k, v) => chrome.storage.local.set({ [k]: v });
const toSec = v => typeof v === "number" ? (v > 1e12 ? v / 1000 : v) : (v ? Date.parse(v) / 1000 || 0 : 0);

// ---------------- 和 AgentHub 通信
let HUB = null;
async function hubBase() { return (await get("hub")) || DEFAULT_HUB; }
async function pair() {
  const base = await hubBase();
  let r;
  try { r = await fetch(base + "/api/ext/pair"); } catch (e) { throw new SyncError("hub", "连不上本机的 AgentHub（" + base + "），它在运行吗？"); }
  if (!r.ok) throw new SyncError("hub", "AgentHub 拒绝了配对（" + r.status + "）");
  const j = await r.json();
  HUB = { base, token: j.token, settings: j.settings || {} };
  // AgentHub 一键更新时会把新版扩展文件放到同一个文件夹：发现版本变了就重新加载自己
  if (j.ext_version && j.ext_version !== VERSION && (await get("reloadedFor")) !== j.ext_version) {
    await set("reloadedFor", j.ext_version);
    setTimeout(() => chrome.runtime.reload(), 500);
    throw new SyncError("reload", "扩展有新版本，正在重新加载");
  }
  return HUB;
}
async function hub(path, body) {
  if (!HUB) await pair();
  let r;
  try {
    r = await fetch(HUB.base + path, { method: body ? "POST" : "GET", headers: { "Content-Type": "application/json", "X-Token": HUB.token }, body: body ? JSON.stringify(body) : undefined });
  } catch (e) { throw new SyncError("hub", "连不上本机的 AgentHub"); }
  if (r.status === 401) { HUB = null; throw new SyncError("hub", "AgentHub 口令变了，下次会重新配对"); }
  if (!r.ok) throw new SyncError("hub", "AgentHub 出错：" + r.status);
  return r.json();
}
async function report(source, ok, extra) {
  const rec = Object.assign({ t: Date.now(), ok }, extra || {});
  const st = (await get("status")) || {}; st[source] = rec; await set("status", st);
  try { await hub("/api/import/status", Object.assign({ source, ok, ext_version: VERSION }, extra || {})); } catch (e) {}
}

// ---------------- 读网站（先直接请求；被拦就在网站自己的标签页里请求）
const viaTab = {};
const tabsWeMade = {};
async function siteTab(origin) {
  const tabs = await chrome.tabs.query({ url: origin + "/*" });
  if (tabs.length) return tabs[0].id;
  const t = await chrome.tabs.create({ url: origin + "/", active: false });
  tabsWeMade[origin] = t.id;
  for (let i = 0; i < 60; i++) { await sleep(500); const x = await chrome.tabs.get(t.id); if (x.status === "complete") break; }
  await sleep(1500);
  return t.id;
}
async function closeOurTabs() { for (const [o, id] of Object.entries(tabsWeMade)) { try { await chrome.tabs.remove(id); } catch (e) {} delete tabsWeMade[o]; } }
async function siteFetch(url, headers) {
  const origin = new URL(url).origin;
  if (!viaTab[origin]) {
    try {
      const r = await fetch(url, { credentials: "include", headers: Object.assign({ Accept: "application/json" }, headers || {}) });
      const text = await r.text();
      if (r.status === 403 && /cloudflare|challenge|<html/i.test(text)) { viaTab[origin] = true; }
      else return { status: r.status, text };
    } catch (e) { viaTab[origin] = true; }
  }
  const tabId = await siteTab(origin);
  const [res] = await chrome.scripting.executeScript({
    target: { tabId },
    func: async (u, h) => { try { const r = await fetch(u, { credentials: "include", headers: Object.assign({ Accept: "application/json" }, h || {}) }); return { status: r.status, text: await r.text() }; } catch (e) { return { status: 0, text: String(e) }; } },
    args: [url, headers || {}],
  });
  return res.result;
}
async function siteJSON(url, headers, what) {
  const r = await siteFetch(url, headers);
  if (r.status === 401 || r.status === 403) throw new SyncError("login", "没有登录（" + what + " 返回 " + r.status + "）");
  if (r.status === 429) throw new SyncError("rate", "请求太频繁，下次再试");
  if (r.status === 0) throw new SyncError("network", "网络错误：" + r.text);
  if (r.status >= 400) throw new SyncError("changed", what + " 返回 " + r.status + "，网页接口可能变了");
  try { return JSON.parse(r.text); } catch (e) { throw new SyncError("changed", what + " 返回的不是数据（网页接口可能变了）"); }
}

// ---------------- Claude
async function syncClaude() {
  const orgs = await siteJSON("https://claude.ai/api/organizations", null, "organizations");
  if (!Array.isArray(orgs)) throw new SyncError(orgs && orgs.type === "error" ? "login" : "changed", "读不到 Claude 账号信息");
  const use = orgs.filter(o => !o.capabilities || o.capabilities.includes("chat"));
  const seen = (await get("seen_claude")) || {};
  let listed = 0; const todo = [];
  for (const o of use) {
    const all = [];
    for (let off = 0; off < 5000; off += 100) {
      const d = await siteJSON(`https://claude.ai/api/organizations/${o.uuid}/chat_conversations?limit=100&offset=${off}`, null, "对话列表");
      const items = Array.isArray(d) ? d : (d && Array.isArray(d.data) ? d.data : null);
      if (!items) throw new SyncError("changed", "对话列表的格式变了");
      const before = all.length;
      for (const c of items) if (c && c.uuid && !all.some(x => x.uuid === c.uuid)) all.push(c);
      if (items.length !== 100 || all.length === before) break;
    }
    listed += all.length;
    for (const c of all) {
      if (!c.uuid) continue;
      const upd = c.updated_at || "";
      if (seen[c.uuid] !== upd) todo.push({ org: o.uuid, c, upd });
    }
  }
  todo.sort((a, b) => toSec(b.upd) - toSec(a.upd));
  const batch = []; let done = 0;
  for (const it of todo.slice(0, PER_RUN)) {
    const d = await siteJSON(`https://claude.ai/api/organizations/${it.org}/chat_conversations/${it.c.uuid}?tree=True&rendering_mode=messages&render_all_tools=true`, null, "对话内容");
    if (!d || !Array.isArray(d.chat_messages)) throw new SyncError("changed", "对话内容的格式变了");
    let msgs = d.chat_messages;
    if (d.current_leaf_message_uuid && msgs.some(m => m.parent_message_uuid)) {
      const by = Object.fromEntries(msgs.map(m => [m.uuid, m])); const path = [];
      for (let u = d.current_leaf_message_uuid, k = 0; u && by[u] && k < 5000; u = by[u].parent_message_uuid, k++) path.unshift(by[u]);
      if (path.length) msgs = path;
    } else msgs = msgs.slice().sort((a, b) => (a.index ?? 0) - (b.index ?? 0));
    const out = msgs.map(m => {
      let text = m.text || (Array.isArray(m.content) ? m.content.filter(c => c.type === "text").map(c => c.text).join("\n") : "");
      const files = [...(m.attachments || []), ...(m.files || []), ...(m.files_v2 || [])].map(f => f.file_name || f.name).filter(Boolean);
      if (files.length) text = (text ? text + "\n\n" : "") + "[附件] " + files.join("、");
      return { role: m.sender === "human" ? "user" : "assistant", text, t: toSec(m.created_at) };
    });
    batch.push({ id: it.c.uuid, title: d.name || it.c.name || "", updated: toSec(it.upd), created: toSec(d.created_at || it.c.created_at),
      project: (d.project && d.project.name) || (it.c.project && it.c.project.name) || "", url: "https://claude.ai/chat/" + it.c.uuid, messages: out });
    seen[it.c.uuid] = it.upd;
    if (batch.length >= 5) { await hub("/api/import", { source: "claude", convs: batch.splice(0) }); await set("seen_claude", seen); }
    done++; await sleep(GAP_MS);
  }
  if (batch.length) await hub("/api/import", { source: "claude", convs: batch }); await set("seen_claude", seen);
  return { listed, updated: done, pending: Math.max(0, todo.length - done) };
}

// ---------------- ChatGPT（只同步指定项目里的对话）
function gptMessages(d) {
  const map = d.mapping || {}; const path = [];
  for (let id = d.current_node, k = 0; id && map[id] && k < 10000; id = map[id].parent, k++) path.unshift(map[id]);
  const out = [];
  for (const n of path) {
    const m = n.message; if (!m || !m.author) continue;
    const role = m.author.role; if (role !== "user" && role !== "assistant") continue;
    if (m.metadata && (m.metadata.is_visually_hidden_from_conversation || m.metadata.is_user_system_message)) continue;
    if (m.recipient && m.recipient !== "all") continue;
    const c = m.content || {};
    if (!["text", "multimodal_text"].includes(c.content_type)) continue;
    const parts = (c.parts || []).map(p => typeof p === "string" ? p : (p && p.content_type && p.content_type.includes("image") ? "[图片]" : "")).filter(Boolean);
    const text = parts.join("\n").trim(); if (!text) continue;
    out.push({ role: role === "user" ? "user" : "assistant", text, t: toSec(m.create_time) });
  }
  return out;
}
async function syncChatGPT(projects) {
  const sess = await siteJSON("https://chatgpt.com/api/auth/session", null, "登录信息");
  if (!sess || !sess.accessToken) throw new SyncError("login", "ChatGPT 没有登录");
  const H = { Authorization: "Bearer " + sess.accessToken };
  const wantIds = {}, wantNames = [];
  for (const p of projects) { const m = String(p).match(/g-p-[0-9a-z]+/i); if (m) wantIds[m[0]] = p; else wantNames.push(String(p).trim()); }
  if (wantNames.length) {
    let cursor = null; const found = {};
    for (let k = 0; k < 20; k++) {
      const d = await siteJSON("https://chatgpt.com/backend-api/gizmos/snorlax/sidebar?conversations_per_gizmo=0" + (cursor ? "&cursor=" + encodeURIComponent(cursor) : ""), H, "项目列表");
      const items = d && Array.isArray(d.items) ? d.items : null;
      if (!items) throw new SyncError("changed", "项目列表的格式变了");
      for (const it of items) { const g = (it.gizmo && it.gizmo.gizmo) || it.gizmo || {}; const name = (g.display && g.display.name) || g.name || ""; if (g.id) found[name.trim().toLowerCase()] = { id: g.id, name }; }
      cursor = d.cursor; if (!cursor) break;
    }
    const missing = [];
    for (const n of wantNames) { const f = found[n.toLowerCase()]; if (f) wantIds[f.id] = f.name; else missing.push(n); }
    if (missing.length && !Object.keys(wantIds).length) throw new SyncError("config", "ChatGPT 里找不到项目：" + missing.join("、"));
  }
  const seen = (await get("seen_chatgpt")) || {};
  let listed = 0; const todo = [];
  for (const [gid, pname] of Object.entries(wantIds)) {
    let cursor = 0;
    for (let k = 0; k < 50; k++) {
      const d = await siteJSON(`https://chatgpt.com/backend-api/gizmos/${gid}/conversations?cursor=${encodeURIComponent(cursor)}`, H, "项目对话列表");
      const items = d && Array.isArray(d.items) ? d.items : null;
      if (!items) throw new SyncError("changed", "项目对话列表的格式变了");
      for (const c of items) { listed++; const upd = String(c.update_time || ""); if (c.id && seen[c.id] !== upd) todo.push({ c, upd, pname }); }
      if (!d.cursor || !items.length) break; cursor = d.cursor;
    }
  }
  todo.sort((a, b) => toSec(b.upd) - toSec(a.upd));
  const batch = []; let done = 0;
  for (const it of todo.slice(0, PER_RUN)) {
    const d = await siteJSON(`https://chatgpt.com/backend-api/conversation/${it.c.id}`, H, "对话内容");
    if (!d || !d.mapping) throw new SyncError("changed", "对话内容的格式变了");
    batch.push({ id: it.c.id, title: d.title || it.c.title || "", updated: toSec(it.c.update_time || d.update_time), created: toSec(d.create_time),
      project: it.pname, url: "https://chatgpt.com/c/" + it.c.id, messages: gptMessages(d) });
    seen[it.c.id] = it.upd;
    if (batch.length >= 5) { await hub("/api/import", { source: "chatgpt", convs: batch.splice(0) }); await set("seen_chatgpt", seen); }
    done++; await sleep(GAP_MS);
  }
  if (batch.length) await hub("/api/import", { source: "chatgpt", convs: batch }); await set("seen_chatgpt", seen);
  return { listed, updated: done, pending: Math.max(0, todo.length - done), projects: Object.values(wantIds) };
}

// ---------------- 调度
let running = false;
async function syncAll(reason) {
  if (running) return { busy: true };
  running = true; let more = false;
  try {
    let st;
    try { st = (await pair()).settings; } catch (e) { const s = (await get("status")) || {}; s.hub = { t: Date.now(), ok: false, error: e.message }; await set("status", s); return; }
    const s0 = (await get("status")) || {}; delete s0.hub; await set("status", s0);
    const jobs = [];
    if (st.claude !== false) jobs.push(["claude", () => syncClaude()]);
    if (st.chatgpt !== false) jobs.push(["chatgpt", () => syncChatGPT(st.chatgpt_projects || ["UEA", "UEA2"])]);
    for (const [src, fn] of jobs) {
      try {
        const stats = await fn();
        if (stats.pending) more = true;
        await report(src, true, { stats });
      } catch (e) {
        const kind = e.kind || "changed";
        // 偶尔的网络问题 / 请求太频繁不算失效，下次再试
        await report(src, false, { kind, error: e.message, skipped: kind === "rate" || kind === "network" || kind === "reload", note: e.message });
      }
    }
    await chrome.alarms.create("sync", { periodInMinutes: Math.max(10, st.interval_min || 30) });
  } finally {
    running = false;
    await closeOurTabs();
    for (const k in viaTab) delete viaTab[k];
    if (more) chrome.alarms.create("more", { delayInMinutes: 1 });
  }
}

chrome.runtime.onInstalled.addListener(() => { chrome.alarms.create("sync", { periodInMinutes: 30 }); chrome.alarms.create("more", { delayInMinutes: 0.2 }); });
chrome.runtime.onStartup.addListener(() => chrome.alarms.create("more", { delayInMinutes: 1 }));
chrome.alarms.onAlarm.addListener(a => { if (a.name === "sync" || a.name === "more") syncAll(a.name); });
chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (msg && msg.cmd === "sync") { syncAll("manual").then(() => reply({ ok: true })); return true; }
  if (msg && msg.cmd === "reset") { chrome.storage.local.remove(["seen_claude", "seen_chatgpt"]).then(() => reply({ ok: true })); return true; }
});
