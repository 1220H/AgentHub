# -*- coding: utf-8 -*-
"""
AgentHub —— 在手机上把任务发给宿舍电脑，让 Claude Code / Codex 去干活。

只用 Python 标准库，不需要 pip 安装任何东西。
  启动：python server.py
  数据：data/ 目录（config.json 配置和口令、tasks/ 任务记录、agenthub.log 日志）
"""
import glob
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import mimetypes
import webpush
import urllib.request
from urllib.parse import parse_qs, quote, unquote, urlparse

VERSION = "3.9.2"
IS_WIN = os.name == "nt"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("AGENTHUB_DATA") or os.path.join(APP_DIR, "data")
MIGRATE_MARK = os.path.join(APP_DIR, "migrate_data.json")


def _is_link(p):
    try:
        if hasattr(os.path, "isjunction") and os.path.isjunction(p):
            return True
        return os.path.islink(p) or bool(getattr(os.lstat(p), "st_file_attributes", 0) & 0x400)
    except OSError:
        return False


def _rmtree(p):
    import stat

    def onerr(func, path, exc):
        try:
            os.chmod(path, stat.S_IWRITE)
            func(path)
        except Exception:
            pass
    shutil.rmtree(p, onerror=onerr)


def _robocopy(src, dst):
    os.makedirs(dst, exist_ok=True)
    if IS_WIN:
        r = subprocess.run(["robocopy", src, dst, "/E", "/COPY:DAT", "/R:1", "/W:1", "/NFL", "/NDL", "/NJH", "/NJS", "/NP"],
                           capture_output=True, creationflags=0x08000000)
        return r.returncode < 8, r.stdout.decode("mbcs", "replace")[-500:]
    shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=True)
    return True, ""


def _junction(link, target):
    if IS_WIN:
        r = subprocess.run(["cmd", "/c", "mklink", "/J", link, target], capture_output=True, creationflags=0x08000000)
        return r.returncode == 0, r.stdout.decode("mbcs", "replace") + r.stderr.decode("mbcs", "replace")
    os.symlink(target, link, target_is_directory=True)
    return True, ""


def move_dir_to(src, dst):
    """把文件夹搬到 dst，原位置留一个链接（程序照常能找到）。返回 (ok, 说明)。"""
    if not os.path.exists(src):
        return True, "不存在，跳过"
    if _is_link(src):
        return True, "已经在 " + os.path.realpath(src)
    tmp = src + ".ah-moving"
    if os.path.exists(tmp):
        _rmtree(tmp)
    try:
        os.rename(src, tmp)
    except OSError as e:
        return False, "被占用，没法搬（先关掉正在用它的程序）：%s" % e
    ok, out = _robocopy(tmp, dst)
    if not ok:
        os.rename(tmp, src)
        return False, "复制失败：" + out
    ok, out = _junction(src, dst)
    if not ok:
        os.rename(tmp, src)
        return False, "建链接失败：" + out.strip()
    _rmtree(tmp)
    left = os.path.exists(tmp)
    return True, "已搬到 " + dst + ("（旧文件夹有些文件没删掉：%s）" % tmp if left else "")


if os.path.exists(MIGRATE_MARK) and not os.environ.get("AGENTHUB_DATA"):
    try:
        with open(MIGRATE_MARK, encoding="utf-8") as _f:
            _to = json.load(_f).get("to")
        time.sleep(4)  # 等旧进程退出
        _res = move_dir_to(DATA_DIR, _to) if _to else (False, "没有目标")
        os.remove(MIGRATE_MARK)
        try:
            with open(os.path.join(DATA_DIR, "migrate_result.json"), "w", encoding="utf-8") as _f:
                json.dump({"ok": _res[0], "text": _res[1], "t": time.time()}, _f, ensure_ascii=False)
        except Exception:
            pass
    except Exception as _e:
        try:
            os.remove(MIGRATE_MARK)
        except Exception:
            pass
TASK_DIR = os.path.join(DATA_DIR, "tasks")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
LOG_PATH = os.path.join(DATA_DIR, "agenthub.log")
HOOK_SETTINGS_PATH = os.path.join(DATA_DIR, "claude_hook_settings.json")
WEB_DIR = os.path.join(APP_DIR, "web")
HOOK_SCRIPT = os.path.join(APP_DIR, "hook_permission.py")
CHAT_PROMPT_PATH = os.path.join(DATA_DIR, "chat_system_prompt.txt")
MEMORY_PROMPT_PATH = os.path.join(DATA_DIR, "memory_prompt.txt")
CHAT_SYSTEM_PROMPT = """你是一个乐于助人、说话自然的 AI 助手。用户正在通过自己搭建的手机网页（AgentHub）和你聊天，网页会把 Markdown 渲染出来。
- 用用户使用的语言回答；简单问题简短回答，复杂问题再展开。
- 用户附上图片时，消息里会给出图片在电脑上的路径：先用 Read 工具打开每张图片看清楚，再回答。不要在回答里提路径或工具。
- 需要最新信息时可以用 WebSearch / WebFetch 查，并说明来源。
- 这是聊天模式：不要创建、修改或删除任何文件，也不要运行命令。用户想让你动手做事时，提醒他新建一个“项目”对话。
"""
AUTO_MEMORY_HINT = ("如果用户明确告诉你一件希望你长期记住的个人信息或偏好（比如“记住我……”“以后都……”），"
                    "在回复的最后单独写一行：[[记住：用一句话概括]]。没有这种情况就不要写这一行。")
MEMORY_MARK = re.compile(r"\[\[\s*记住\s*[:：]\s*(.+?)\s*\]\]")
DOC_EXTS = {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt", ".txt", ".md", ".csv", ".tsv", ".json", ".xml",
            ".html", ".htm", ".css", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".py", ".java", ".c", ".cpp", ".h", ".cs", ".go",
            ".rs", ".rb", ".php", ".sh", ".bat", ".ps1", ".yml", ".yaml", ".toml", ".ini", ".log", ".sql", ".tex", ".rtf"}
IMAGE_EXTS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp", ".heic": "image/heic"}

MAX_EVENTS = 4000
MAX_OUTPUT = 6000

DEFAULT_CONFIG = {
    "port": 8790,
    "host": "0.0.0.0",
    "token": "",
    "projects_root": "",
    "extra_projects": {},
    "claude_path": "",
    "codex_path": "",
    "agy_path": "",
    "agy_models": [""],
    "claude_models": ["", "opus", "sonnet", "haiku"],
    "codex_models": ["", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-luna"],
    "approval_timeout_sec": 580,
    "memory": "",
    "auto_memory": True,
    "auto_failover": True,
    "checkpoints": True,
    "siri_agent": "codex",
    "wake": {"url": "", "no_sleep": False},
    "schedules": [],
    "fallback_order": ["claude", "codex", "agy"],
    "asr_url": "http://127.0.0.1:8770",
    "asr_token": "",
    "notify": {"type": "", "ntfy_server": "https://ntfy.sh", "ntfy_topic": "", "bark_server": "https://api.day.app",
               "bark_key": "", "always": False, "base_url": "", "webpush": False},
}

# ---------------------------------------------------------------- 基础工具

_log_lock = threading.Lock()


def log(*parts):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(p) for p in parts)
    with _log_lock:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def trunc(s, n=MAX_OUTPUT):
    if s is None:
        return ""
    if not isinstance(s, str):
        s = json.dumps(s, ensure_ascii=False)
    if len(s) <= n:
        return s
    half = n // 2
    return s[:half] + f"\n…（中间省略 {len(s) - n} 个字符）…\n" + s[-half:]


def atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def make_token():
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(10))


def load_config():
    os.makedirs(TASK_DIR, exist_ok=True)
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8-sig") as f:
                cfg.update(json.load(f))
        except Exception as e:
            log("配置文件读取失败，使用默认值：", e)
    changed = False
    if not cfg.get("token"):
        cfg["token"] = make_token()
        changed = True
    for key in ("claude_models", "codex_models"):
        if not [m for m in (cfg.get(key) or []) if m]:
            cfg[key] = list(DEFAULT_CONFIG[key])
            changed = True
    if not cfg.get("projects_root"):
        cfg["projects_root"] = os.path.join(os.path.expanduser("~"), "AgentProjects")
        changed = True
    os.makedirs(cfg["projects_root"], exist_ok=True)
    if changed or not os.path.exists(CONFIG_PATH):
        atomic_write_json(CONFIG_PATH, cfg)
    return cfg


def save_config():
    atomic_write_json(CONFIG_PATH, CFG)


# ---------------------------------------------------------------- 找到命令行工具


def _first_existing(paths):
    for p in paths:
        if p and os.path.isfile(p):
            return p
    return ""


def find_claude():
    if CFG.get("claude_path") and os.path.isfile(CFG["claude_path"]):
        return CFG["claude_path"]
    home = os.path.expanduser("~")
    cands = [shutil.which("claude")]
    if IS_WIN:
        appdata = os.environ.get("APPDATA", "")
        cands += [
            os.path.join(home, ".local", "bin", "claude.exe"),
            os.path.join(appdata, "npm", "claude.cmd"),
        ]
    else:
        cands += [os.path.join(home, ".local", "bin", "claude"), os.path.join(home, ".claude", "local", "claude")]
    return _first_existing(cands)


def find_codex():
    if CFG.get("codex_path") and os.path.isfile(CFG["codex_path"]):
        return CFG["codex_path"]
    cands = [shutil.which("codex")]
    if IS_WIN:
        appdata = os.environ.get("APPDATA", "")
        cands += [os.path.join(appdata, "npm", "codex.cmd")]
    else:
        cands += glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/codex"))
    return _first_existing(cands)


def find_agy():
    if CFG.get("agy_path") and os.path.isfile(CFG["agy_path"]):
        return CFG["agy_path"]
    home = os.path.expanduser("~")
    cands = [shutil.which("agy")]
    if IS_WIN:
        cands += [os.path.join(os.environ.get("LOCALAPPDATA", ""), "agy", "bin", "agy.exe")]
    else:
        cands += [os.path.join(home, ".local", "bin", "agy")]
    return _first_existing(cands)


AGY_MODELS = []


def detect_agy_models(path):
    """运行 agy models，从输出里挑出模型 id（形如 gemini-4-hydrogen-medium）。"""
    try:
        r = subprocess.run([path, "models"], capture_output=True, timeout=90,
                           stdin=subprocess.DEVNULL, **popen_kwargs())
        text = (r.stdout or b"").decode("utf-8", "replace")
    except Exception as e:
        log("读取 agy 模型列表失败", e)
        return
    found = []
    for m in re.finditer(r"(?<![\w./-])([a-z][a-z0-9]*(?:[-.][a-z0-9]+){1,8})(?![\w/-])", text):
        mid = m.group(1)
        if any(ch.isdigit() for ch in mid) and mid not in found and len(mid) <= 60:
            found.append(mid)
    AGY_MODELS[:] = found[:30]
    log("agy 模型：", ", ".join(AGY_MODELS) or "（没读到）")


def find_python_console():
    """钩子要用有控制台输出的 python.exe，而不是 pythonw.exe。"""
    exe = sys.executable
    if IS_WIN and exe.lower().endswith("pythonw.exe"):
        alt = exe[:-len("pythonw.exe")] + "python.exe"
        if os.path.isfile(alt):
            return alt
    return exe


def popen_kwargs():
    kw = {}
    if IS_WIN:
        kw["creationflags"] = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    return kw


TOOLS = {"claude": {"path": "", "version": ""}, "codex": {"path": "", "version": ""}, "agy": {"path": "", "version": ""}}


def detect_tools():
    for name, finder in (("claude", find_claude), ("codex", find_codex), ("agy", find_agy)):
        path = finder()
        ver = ""
        if path:
            try:
                r = subprocess.run([path, "--version"], capture_output=True, timeout=30,
                                   stdin=subprocess.DEVNULL, **popen_kwargs())
                ver = (r.stdout or r.stderr).decode("utf-8", "replace").strip().splitlines()[0][:80]
            except Exception as e:
                ver = f"（读取版本失败：{e}）"
        TOOLS[name] = {"path": path, "version": ver}
        log(f"{name}: {path or '没找到'} {ver}")
    if TOOLS["agy"]["path"]:
        threading.Thread(target=detect_agy_models, args=(TOOLS["agy"]["path"],), daemon=True).start()


def write_hook_settings():
    settings = {
        "hooks": {
            "PermissionRequest": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": find_python_console(),
                            "args": [HOOK_SCRIPT],
                            "timeout": int(CFG.get("approval_timeout_sec", 580)) + 15,
                        }
                    ],
                }
            ]
        }
    }
    atomic_write_json(HOOK_SETTINGS_PATH, settings)


# ---------------------------------------------------------------- 任务与事件

LOCK = threading.RLock()
TASKS = {}          # id -> task dict
PROCS = {}          # id -> Popen
APPROVALS = {}      # req_id -> {"task":..., "event": threading.Event, "decision": None, "ref":...}
CLIENTS = set()     # SSE 队列
_dirty = set()


LEAD_EMOJI = re.compile("^[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2300-\u23FF\uFE0F\\s]+")


def public_task(t, full=False):
    keys = ["id", "title", "kind", "agent", "model", "effort", "project", "cwd", "mode", "status",
            "created", "updated", "session_id", "turns", "pending", "group", "parent", "imported"]
    d = {k: t.get(k) for k in keys}
    d["title"] = LEAD_EMOJI.sub("", d.get("title") or "") or d.get("title")
    if t.get("flow"):
        d["agent"] = "multi"
        d["kind"] = t["flow"].get("base_kind", "chat")
        d["flow"] = {k: v for k, v in t["flow"].items() if k != "transcript"}
    if full:
        d["events"] = t["events"]
        d["import_n"] = t.get("import_n", 0)
        d["handback_upto"] = t.get("handback_upto", 0)
    return d


def broadcast(msg):
    data = json.dumps(msg, ensure_ascii=False)
    with LOCK:
        clients = list(CLIENTS)
    for q in clients:
        try:
            q.put_nowait(data)
        except Exception:
            pass


def mark_dirty(t):
    _dirty.add(t["id"])


def saver_loop():
    while True:
        time.sleep(1.5)
        with LOCK:
            ids = list(_dirty)
            _dirty.clear()
            snaps = []
            for i in ids:
                t = TASKS.get(i)
                if t:
                    snaps.append((i, {k: v for k, v in t.items() if not k.startswith("_")}))
        for i, snap in snaps:
            try:
                atomic_write_json(os.path.join(TASK_DIR, i + ".json"), snap)
            except Exception as e:
                log("保存任务失败", i, e)


def emit(t, ev):
    with LOCK:
        ev.setdefault("t", time.time())
        if "agent" not in ev and ev.get("kind") in ("text", "result", "thinking", "tool", "step", "images", "error"):
            ev["agent"] = t["agent"]
        ref = ev.get("ref")
        idx_map = t.setdefault("_refidx", {})
        if ref is not None and ref in idx_map:
            i = idx_map[ref]
            merged = dict(t["events"][i])
            merged.update(ev)
            merged["i"] = i
            merged["t"] = t["events"][i].get("t", ev["t"])
            t["events"][i] = merged
            ev, op = merged, "update"
        else:
            if len(t["events"]) >= MAX_EVENTS:
                return
            ev["i"] = len(t["events"])
            t["events"].append(ev)
            if ref is not None:
                idx_map[ref] = ev["i"]
            op = "add"
        t["updated"] = time.time()
        mark_dirty(t)
    broadcast({"type": "event", "task": t["id"], "op": op, "ev": ev})


def has_ref(t, ref):
    with LOCK:
        return ref in t.get("_refidx", {})


def set_status(t, status):
    with LOCK:
        t["status"] = status
        t["updated"] = time.time()
        mark_dirty(t)
        summary = public_task(t)
    broadcast({"type": "task", "task": summary})


def new_task(agent, model, effort, project, cwd, mode, prompt, kind="work"):
    tid = time.strftime("%m%d%H%M%S") + "-" + uuid.uuid4().hex[:4]
    if kind == "chat" and os.path.realpath(cwd) == os.path.realpath(chat_dir()):
        cwd = os.path.join(chat_dir(), tid)      # 每个聊天一个小文件夹，免得同时进行的对话互相串图片
        os.makedirs(cwd, exist_ok=True)
    title = " ".join(prompt.strip().split())[:60] or "（空任务）"
    t = {
        "id": tid, "title": title, "kind": kind, "agent": agent, "model": model, "effort": effort,
        "project": project, "cwd": cwd, "mode": mode, "status": "idle",
        "created": time.time(), "updated": time.time(), "session_id": "",
        "turns": 0, "pending": 0, "always_allow": [], "events": [], "_refidx": {},
    }
    with LOCK:
        TASKS[tid] = t
        mark_dirty(t)
    broadcast({"type": "task", "task": public_task(t)})
    return t


def load_tasks():
    for path in glob.glob(os.path.join(TASK_DIR, "*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                t = json.load(f)
            t["_refidx"] = {ev["ref"]: ev["i"] for ev in t.get("events", []) if ev.get("ref") is not None}
            t["pending"] = 0
            for ev in t.get("events", []):
                if ev.get("kind") == "approval" and ev.get("status") == "pending":
                    ev["status"] = "timeout"
            TASKS[t["id"]] = t
            if t.get("status") in ("running", "waiting", "starting"):
                t["status"] = "interrupted"
                emit(t, {"kind": "info", "text": "服务重启了（可能是电脑重启或更新），这一轮被中断。发一条消息就能接着做。"})
        except Exception as e:
            log("读取任务失败", path, e)
    log(f"载入了 {len(TASKS)} 个历史任务")


# ---------------------------------------------------------------- 项目文件夹


def chat_dir():
    p = os.path.join(CFG["projects_root"], ".chat")
    os.makedirs(p, exist_ok=True)
    return p


def uploads_dir():
    p = os.path.join(CFG["projects_root"], ".uploads")
    os.makedirs(p, exist_ok=True)
    return p


def upload_path(img_id):
    m = re.fullmatch(r"[0-9a-f]{16}(\.[a-z0-9]{1,5})", img_id or "")
    if not m or (m.group(1) not in IMAGE_EXTS and m.group(1) not in DOC_EXTS):
        return ""
    p = os.path.join(uploads_dir(), img_id)
    return p if os.path.isfile(p) else ""


def save_upload(name, b64, kind="image"):
    import base64
    ext = os.path.splitext(name or "")[1].lower()
    if kind == "file":
        if ext not in DOC_EXTS and ext not in IMAGE_EXTS:
            raise ValueError("暂时不支持这种文件：" + (ext or "没有扩展名"))
    elif ext not in IMAGE_EXTS:
        ext = ".jpg"
    data = base64.b64decode(b64.split(",", 1)[-1])
    if len(data) > 30_000_000:
        raise ValueError("文件太大（超过 30MB）")
    img_id = uuid.uuid4().hex[:16] + ext
    with open(os.path.join(uploads_dir(), img_id), "wb") as f:
        f.write(data)
    return img_id


def _xml_text(xml, para_tag, text_tag):
    out = []
    for para in re.findall(r"<%s[ >].*?</%s>" % (para_tag, para_tag), xml, re.S):
        para = re.sub(r"<w:tab/>|<a:tab/>", "\t", para)
        para = re.sub(r"<w:br/>|<a:br/>", "\n", para)
        out.append("".join(re.findall(r"<%s(?: [^>]*)?>(.*?)</%s>" % (text_tag, text_tag), para, re.S)))
    import html as _h
    return _h.unescape("\n".join(out))


def extract_office_text(path):
    """不靠第三方库，从 docx / xlsx / pptx 里抽出文字。"""
    import zipfile, html as _h
    ext = os.path.splitext(path)[1].lower()
    try:
        z = zipfile.ZipFile(path)
    except Exception:
        return ""
    names = z.namelist()
    if ext == ".docx":
        parts = ["word/document.xml"] + sorted(n for n in names if re.match(r"word/(header|footer|footnotes)\d*\.xml", n))
        return "\n".join(_xml_text(z.read(n).decode("utf-8", "replace"), "w:p", "w:t") for n in parts if n in names)
    if ext == ".pptx":
        slides = sorted((n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                        key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[1]).group(1)))
        return "\n\n".join(f"--- 第 {i} 页 ---\n" + _xml_text(z.read(n).decode("utf-8", "replace"), "a:p", "a:t")
                             for i, n in enumerate(slides, 1))
    if ext == ".xlsx":
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in re.findall(r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode("utf-8", "replace"), re.S):
                shared.append(_h.unescape("".join(re.findall(r"<t(?: [^>]*)?>(.*?)</t>", si, re.S))))
        sheet_names = re.findall(r'<sheet [^>]*name="([^"]+)"', z.read("xl/workbook.xml").decode("utf-8", "replace")) if "xl/workbook.xml" in names else []
        sheets = sorted((n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)),
                        key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[1]).group(1)))
        out = []
        for si, n in enumerate(sheets):
            out.append(f"=== 工作表：{sheet_names[si] if si < len(sheet_names) else n} ===")
            xml = z.read(n).decode("utf-8", "replace")
            for ri, row in enumerate(re.findall(r"<row[ >].*?</row>", xml, re.S)):
                if ri >= 3000:
                    out.append("…（后面的行省略）")
                    break
                cells = []
                for attrs, inner in re.findall(r"<c([^>]*)>(.*?)</c>", row, re.S):
                    v = re.search(r"<v>(.*?)</v>", inner, re.S)
                    tval = re.search(r"<t(?: [^>]*)?>(.*?)</t>", inner, re.S)
                    if 't="s"' in attrs and v:
                        try:
                            cells.append(shared[int(v.group(1))])
                        except Exception:
                            cells.append("")
                    elif tval:
                        cells.append(_h.unescape(tval.group(1)))
                    else:
                        cells.append(_h.unescape(v.group(1)) if v else "")
                out.append("\t".join(cells))
        return "\n".join(out)
    return ""


def attach_files(t, images, files):
    """把图片和文件复制进对话的 .attachments，返回 (图片路径, 文件说明列表)。"""
    adir = os.path.join(t["cwd"], ".attachments")
    img_paths, file_lines = [], []
    if images or files:
        os.makedirs(adir, exist_ok=True)
    for i in images:
        dst = os.path.join(adir, i)
        shutil.copyfile(upload_path(i), dst)
        img_paths.append(dst)
    for f in files:
        src = upload_path(f["id"])
        safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", f.get("name") or f["id"])[:80] or f["id"]
        if not safe.lower().endswith(os.path.splitext(src)[1]):
            safe += os.path.splitext(src)[1]
        dst = os.path.join(adir, f["id"][:6] + "_" + safe)
        shutil.copyfile(src, dst)
        line = f"- 《{f.get('name') or safe}》：{dst}"
        if os.path.splitext(dst)[1].lower() in (".docx", ".xlsx", ".pptx"):
            try:
                txt = extract_office_text(dst)
                if txt.strip():
                    tp = dst + ".txt"
                    with open(tp, "w", encoding="utf-8") as fh:
                        fh.write(txt[:400_000])
                    line += f"（已提取的文字版：{tp}）"
            except Exception as e:
                log("提取文字失败", dst, e)
        file_lines.append(line)
    return img_paths, file_lines


BACKUP_ZIP = os.path.join(APP_DIR, "_previous_version.zip")


def backup_current():
    import zipfile
    tmp = BACKUP_ZIP + ".tmp"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for rootd, dirs, files in os.walk(APP_DIR):
            rel = os.path.relpath(rootd, APP_DIR)
            if rel.split(os.sep)[0] in ("data", "__pycache__") or "__pycache__" in rel:
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if d not in ("data", "__pycache__") and not _is_link(os.path.join(rootd, d))]
            for f in files:
                if f.startswith("_previous_version") or f.endswith((".pyc", ".new")) or f == "migrate_data.json":
                    continue
                fp = os.path.join(rootd, f)
                z.write(fp, "AgentHub/app/" + os.path.relpath(fp, APP_DIR).replace(os.sep, "/"))
    os.replace(tmp, BACKUP_ZIP)


def self_update(b64):
    import base64
    return self_update_bytes(base64.b64decode(b64.split(",", 1)[-1]))


def self_update_bytes(data, backup=True):
    """新版安装包：解压 AgentHub/app/ 下的文件覆盖当前程序，然后重启服务。"""
    import io, zipfile
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    root = next((n[:-len("app/server.py")] for n in names if n.endswith("app/server.py")), None)
    if root is None:
        raise ValueError("这不是 AgentHub 的安装包（里面没有 app/server.py）")
    src = root + "app/"
    files = [n for n in names if n.startswith(src) and not n.endswith("/")]
    if backup:
        try:
            backup_current()
        except Exception as e:
            log("备份当前版本失败", e)
    new_ver = ""
    try:
        m = re.search(r'VERSION = "([^"]+)"', z.read(root + "app/server.py").decode("utf-8"))
        new_ver = m.group(1) if m else ""
    except Exception:
        pass
    for n in files:
        rel = n[len(src):]
        if rel.startswith("data/") or ".." in rel.replace("\\", "/").split("/"):
            continue
        dst = os.path.join(APP_DIR, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst + ".new", "wb") as f:
            f.write(z.read(n))
        os.replace(dst + ".new", dst)
    # 浏览器同步扩展：放到安装目录的 extension 文件夹（扩展会自己发现新版本并重新加载）
    ext_src = root + "extension/"
    for n in names:
        if n.startswith(ext_src) and not n.endswith("/"):
            rel = n[len(ext_src):]
            if ".." in rel.split("/"):
                continue
            dst = os.path.join(ext_dir(), *rel.split("/"))
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "wb") as f:
                    f.write(z.read(n))
            except Exception as e:
                log("更新扩展文件失败", n, e)
    # 也更新安装包里的 .bat / .ps1 到 data 旁边，方便以后在电脑上用
    for n in names:
        if n.startswith(root) and not n.startswith(src) and not n.endswith("/") and "/" not in n[len(root):]:
            try:
                with open(os.path.join(APP_DIR, n[len(root):]), "wb") as f:
                    f.write(z.read(n))
            except Exception:
                pass
    log(f"自我更新：写入 {len(files)} 个文件，新版本 {new_ver or '?'}，准备重启")

    def restart():
        time.sleep(1.5)
        try:
            subprocess.Popen([sys.executable, os.path.join(APP_DIR, "server.py")], cwd=APP_DIR,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             close_fds=True, **({"creationflags": 0x00000008 | 0x00000200 | 0x08000000} if IS_WIN else {"start_new_session": True}))
        finally:
            os._exit(0)

    threading.Thread(target=restart, daemon=True).start()
    return {"ok": True, "version": new_ver, "files": len(files)}


# ---------------------------------------------------------------- 项目文件

for _ext, _mt in ((".js", "text/javascript"), (".mjs", "text/javascript"), (".css", "text/css"), (".json", "application/json"),
                  (".wasm", "application/wasm"), (".glb", "model/gltf-binary"), (".gltf", "model/gltf+json"),
                  (".svg", "image/svg+xml"), (".webp", "image/webp"), (".md", "text/markdown"), (".ts", "text/plain"),
                  (".py", "text/plain"), (".txt", "text/plain")):
    mimetypes.add_type(_mt, _ext)

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".attachments"}


def project_root(name):
    if name.startswith("__chat__"):
        sub = re.sub(r"[^0-9A-Za-z-]", "", name[8:])
        return os.path.realpath(os.path.join(chat_dir(), sub)) if sub else chat_dir()
    p = resolve_project(name)
    if not p:
        raise ValueError("找不到这个项目：" + name)
    return os.path.realpath(p)


def safe_join(root, rel):
    rel = (rel or "").replace("\\", "/").lstrip("/")
    full = os.path.realpath(os.path.join(root, *[x for x in rel.split("/") if x not in ("", ".")]))
    rootr = os.path.realpath(root)
    if full != rootr and not full.startswith(rootr + os.sep):
        raise ValueError("路径不在项目里")
    return full


def list_files(name, rel):
    root = project_root(name)
    d = safe_join(root, rel)
    if not os.path.isdir(d):
        raise ValueError("不是文件夹")
    out = []
    with os.scandir(d) as it:
        for e in it:
            try:
                isdir = e.is_dir()
                st = e.stat()
            except OSError:
                continue
            out.append({"name": e.name, "dir": isdir, "size": 0 if isdir else st.st_size, "mtime": st.st_mtime})
    out.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    relp = os.path.relpath(d, root).replace("\\", "/")
    return {"project": name, "path": "" if relp == "." else relp, "entries": out[:2000],
            "has_index": os.path.isfile(os.path.join(d, "index.html"))}


def find_index(name):
    root = project_root(name)
    for c in ("index.html", "dist/index.html", "build/index.html", "public/index.html", "web/index.html", "site/index.html"):
        if os.path.isfile(safe_join(root, c)):
            return c
    return ""


# ---------------------------------------------------------------- 生成的图片

IMG_RE = re.compile(r"([A-Za-z]:[\\/][^\s\"'<>|*?]+?\.(?:png|jpe?g|webp|gif)|/[^\s\"'<>|*?]+?\.(?:png|jpe?g|webp|gif))", re.I)


def _walk_new_images(base, since, max_depth=5, limit=4000):
    found, n = [], 0
    if not base or not os.path.isdir(base):
        return found
    base_depth = base.rstrip("\\/").count(os.sep)
    for root, dirs, files in os.walk(base):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not x.startswith(".uploads")]
        if root.count(os.sep) - base_depth >= max_depth:
            dirs[:] = []
        for fn in files:
            n += 1
            if n > limit:
                return found
            if os.path.splitext(fn)[1].lower() in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                fp = os.path.join(root, fn)
                try:
                    if os.path.getmtime(fp) >= since - 2 and os.path.getsize(fp) > 1000:
                        found.append(fp)
                except OSError:
                    pass
    return found


def collect_images(t, since):
    cands = []
    cands += _walk_new_images(t["cwd"], since)
    if t["agent"] == "codex":
        cands += _walk_new_images(os.path.join(codex_home(), "generated_images"), since)
    if t["agent"] == "agy":
        cands += _walk_new_images(os.path.join(os.path.expanduser("~"), ".gemini"), since, max_depth=7, limit=8000)
    with LOCK:
        texts = [str(ev.get("text", "")) + " " + str(ev.get("output", "")) + " " + str(ev.get("summary", ""))
                 for ev in t["events"] if ev.get("t", 0) >= since - 1]
    for m in IMG_RE.finditer(" ".join(texts)):
        fp = m.group(1)
        try:
            if os.path.isfile(fp) and os.path.getmtime(fp) >= since - 2:
                cands.append(fp)
        except OSError:
            pass
    seen, ids = set(), []
    up = os.path.realpath(uploads_dir())
    for fp in cands:
        rp = os.path.realpath(fp)
        if rp in seen or rp.startswith(up) or ".attachments" in rp:
            continue
        seen.add(rp)
        try:
            if os.path.getsize(rp) > 20_000_000:
                continue
            ext = os.path.splitext(rp)[1].lower()
            img_id = uuid.uuid4().hex[:16] + (".jpg" if ext == ".jpeg" else ext)
            shutil.copyfile(rp, os.path.join(up, img_id))
            ids.append({"id": img_id, "name": os.path.basename(rp), "path": rp})
        except OSError:
            continue
        if len(ids) >= 8:
            break
    if ids:
        emit(t, {"kind": "images", "images": ids})


# ---------------------------------------------------------------- HTTPS（tailscale serve）


def tailscale_exe():
    cands = [shutil.which("tailscale")]
    if IS_WIN:
        cands += [os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Tailscale", "tailscale.exe")]
    else:
        cands += ["/usr/bin/tailscale", "/usr/local/bin/tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"]
    return _first_existing(cands)


def _ts(args, timeout=40):
    exe = tailscale_exe()
    if not exe:
        raise ValueError("这台电脑上没找到 tailscale 命令")
    r = subprocess.run([exe] + args, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, **popen_kwargs())
    return r.returncode, (r.stdout or b"").decode("utf-8", "replace"), (r.stderr or b"").decode("utf-8", "replace")


def https_status():
    try:
        rc, out, err = _ts(["status", "--json"])
        dns = (json.loads(out).get("Self") or {}).get("DNSName", "").rstrip(".") if rc == 0 else ""
    except Exception as e:
        return {"ok": False, "error": str(e)}
    url = f"https://{dns}/" if dns else ""
    try:
        rc, out, err = _ts(["serve", "status", "--json"])
        on = rc == 0 and str(CFG["port"]) in out
    except Exception:
        on = False
    return {"ok": True, "enabled": on, "url": url, "dns": dns}


def https_enable():
    rc, out, err = _ts(["serve", "--bg", str(CFG["port"])], timeout=90)
    msg = (out + "\n" + err).strip()
    if rc != 0:
        hint = ""
        if "HTTPS" in msg or "https" in msg or "cert" in msg.lower():
            hint = "\n\n多半是 Tailscale 后台还没打开 HTTPS 证书：在电脑浏览器打开 https://login.tailscale.com/admin/dns ，在 HTTPS Certificates 那里点 Enable，然后再试一次。"
        if "access denied" in msg.lower() or "permission" in msg.lower():
            hint = "\n\n需要管理员权限：在宿舍电脑上用管理员身份打开 PowerShell，运行：tailscale serve --bg " + str(CFG["port"])
        raise ValueError("开启失败：" + msg[-600:] + hint)
    st = https_status()
    st["msg"] = msg[-400:]
    return st


def https_disable():
    rc, out, err = _ts(["serve", "--https=443", "off"])
    if rc != 0:
        rc, out, err = _ts(["serve", "reset"])
    return https_status()


# ---------------------------------------------------------------- 语音识别（转给 LiveCaption 的 Qwen 服务）


def find_asr_dir():
    """LiveCaption 识别服务装在哪（里面有 asr_server.py）。"""
    if CFG.get("asr_dir") and os.path.isfile(os.path.join(CFG["asr_dir"], "asr_server.py")):
        return CFG["asr_dir"]
    home = os.path.expanduser("~")
    dirs = [os.path.join(home, x) for x in ("LiveCaptionASR", "Desktop/LiveCaptionASR", "Documents/LiveCaptionASR", "LiveCaption")]
    if IS_WIN:
        for d in "CDEF":
            dirs += [f"{d}:\\LiveCaptionASR", f"{d}:\\LiveCaptionASR\\LiveCaptionASR"] + glob.glob(f"{d}:\\LiveCaptionASR\\*")
    dirs += glob.glob(os.path.join(home, "*")) + glob.glob(os.path.join(home, "Desktop", "*"))
    for d in dirs:
        if os.path.isfile(os.path.join(d, "asr_server.py")):
            CFG["asr_dir"] = d
            return d
    return ""


def find_asr_token():
    if CFG.get("asr_token"):
        return CFG["asr_token"]
    d = find_asr_dir()
    tf = os.path.join(d, "token.txt") if d else ""
    if tf and os.path.isfile(tf):
        try:
            with open(tf, encoding="utf-8-sig") as f:
                return f.read().strip()
        except Exception:
            pass
    return ""


_NOPROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def asr_call(path, data=None, timeout=200):
    tok = find_asr_token()
    if not tok:
        raise ValueError("没找到语音识别服务的口令（LiveCaptionASR 文件夹里的 token.txt）。可以在设置 → 语音 里手动填。")
    req = urllib.request.Request((CFG.get("asr_url") or "http://127.0.0.1:8770").rstrip("/") + path, data=data,
                                 headers={"X-Token": tok, "Content-Type": "application/octet-stream"},
                                 method="POST" if data is not None else "GET")
    try:
        with _NOPROXY.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8"))
        except Exception:
            raise ValueError(f"识别服务出错（{e.code}）")
    except Exception as e:
        raise ValueError("连不上语音识别服务（Qwen，端口 8770）：" + str(e))


_asr_start_lock = threading.Lock()
_ASR = {"started": 0}


def asr_health(load=False, hold=0):
    try:
        return asr_call("/health" + ("?load=1" + ("&hold=%d" % hold if hold else "") if load else ""), None, timeout=4)
    except Exception:
        return None


def asr_start():
    """识别服务没在跑：先试开机任务（LiveCaption-Qwen），不行就直接在后台运行 start-qwen-service.bat。"""
    with _asr_start_lock:
        if time.time() - _ASR["started"] < 90:
            return "已在启动中"
        _ASR["started"] = time.time()
        if not IS_WIN:
            return "只支持 Windows"
        r = subprocess.run(["schtasks", "/run", "/tn", "LiveCaption-Qwen"], capture_output=True, timeout=20, **popen_kwargs())
        if r.returncode == 0:
            log("语音识别：启动了开机任务 LiveCaption-Qwen")
            for _ in range(10):
                time.sleep(1.5)
                if asr_health():
                    return "已通过开机任务启动"
        d = find_asr_dir()
        bat = os.path.join(d, "start-qwen-service.bat") if d else ""
        if not bat or not os.path.isfile(bat):
            raise ValueError("找不到识别服务（start-qwen-service.bat）。可以在 设置 → 语音输入 里看看路径。")
        subprocess.Popen(["cmd.exe", "/c", bat], cwd=d, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True, creationflags=0x00000008 | 0x00000200 | 0x08000000)
        log("语音识别：在后台运行了", bat)
        return "已在后台启动"


def asr_warm(hold=20):
    """手机点麦克风时调用：服务没开就开起来，并让它马上加载模型。"""
    if not find_asr_token():
        return {"state": "error", "msg": "没找到识别服务（LiveCaptionASR 文件夹里的 token.txt）"}
    h = asr_health(load=True, hold=hold)
    if h is None:
        how = asr_start()
        for _ in range(20):
            time.sleep(1.5)
            h = asr_health(load=True, hold=hold)
            if h is not None:
                break
        if h is None:
            return {"state": "starting", "msg": "识别服务正在启动（%s）" % how}
    return {"state": h.get("state") or "?", "msg": h.get("msg") or ""}


def asr_wait_ready(limit=150):
    if not find_asr_token():
        raise ValueError("没找到语音识别服务的口令（LiveCaptionASR 文件夹里的 token.txt）。可以在设置 → 语音输入 里手动填。")
    t0 = time.time()
    while time.time() - t0 < limit:
        h = asr_health(load=True, hold=20)
        if h is None:
            try:
                asr_start()
            except ValueError:
                raise
        elif h.get("state") == "ready":
            return
        elif h.get("state") == "error":
            raise ValueError("识别模型加载失败：" + str(h.get("msg") or ""))
        time.sleep(2)
    raise ValueError("识别服务还没准备好（模型加载超过 %d 秒），稍后再试" % limit)


def asr_transcribe(b64, lang=""):
    import base64
    raw = base64.b64decode(b64.split(",", 1)[-1])
    if len(raw) < 1600:
        raise ValueError("录音太短")
    asr_wait_ready()
    hint = {"zh": "中文普通话。", "en": "English."}.get(lang, "")
    r = asr_call("/transcribe?p=" + quote(hint), raw)
    if r.get("error"):
        raise ValueError("识别失败：" + str(r["error"]))
    return (r.get("text") or "").strip()


# ---------------------------------------------------------------- 原生推送（Web Push）

VAPID_PATH = os.path.join(DATA_DIR, "vapid.json")
SUBS_PATH = os.path.join(DATA_DIR, "push_subs.json")
LAST_NOTE = {"title": "AgentHub", "body": "", "url": "/", "t": 0}


def push_subs():
    try:
        with open(SUBS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_push_subs(subs):
    atomic_write_json(SUBS_PATH, subs)


def webpush_send_all(title, body, url):
    LAST_NOTE.update({"title": title, "body": body, "url": url or "/", "t": time.time()})
    key = webpush.load_or_create(VAPID_PATH)
    subs, keep, sent = push_subs(), [], 0
    LAST_NOTE["err"] = ""
    for sub in subs:
        code, msg = webpush.send(key, sub)
        if code in (404, 410):
            LAST_NOTE["err"] = "订阅已失效（%s），请在通知设置里重新打开原生推送" % code
            continue
        keep.append(sub)
        if 200 <= code < 300:
            sent += 1
        else:
            log("推送失败", code, msg)
            LAST_NOTE["err"] = "%s %s" % (code, (msg or "").strip()[:160])
    if len(keep) != len(subs):
        save_push_subs(keep)
    return sent, len(subs)


# ---------------------------------------------------------------- 推送通知


def notify_cfg():
    n = dict(DEFAULT_CONFIG["notify"])
    n.update(CFG.get("notify") or {})
    return n


def send_notify(title, body, task_id="", force=False):
    n = notify_cfg()
    if not n.get("type") and not n.get("webpush"):
        return "还没开启任何通知方式：要先开 HTTPS，再在 设置 → 通知 里打开原生推送"
    if not force and not n.get("always"):
        with LOCK:
            if CLIENTS:
                return "手机正开着页面，不推送"
    url = (n.get("base_url") or "").rstrip("/")
    if url and task_id:
        url += "/#c=" + task_id
    if n.get("webpush"):
        try:
            sent, total = webpush_send_all(title, body, ("/#c=" + task_id) if task_id else "/")
            if not n.get("type"):
                return "ok" if sent else ("这台手机还没打开原生推送（设置 → 通知）" if not total else
                                          "推送失败：" + (LAST_NOTE.get("err") or "未知原因"))
        except Exception as e:
            log("原生推送出错", e)
            if not n.get("type"):
                return f"推送失败：{e}"
    if not n.get("type"):
        return "ok"
    try:
        if n["type"] == "ntfy":
            if not n.get("ntfy_topic"):
                return "没填 ntfy 主题"
            payload = {"topic": n["ntfy_topic"], "title": title, "message": body or title, "tags": ["robot"]}
            if url:
                payload["click"] = url
            req = urllib.request.Request((n.get("ntfy_server") or "https://ntfy.sh").rstrip("/"),
                                         data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
        elif n["type"] == "bark":
            if not n.get("bark_key"):
                return "没填 Bark key"
            payload = {"device_key": n["bark_key"], "title": title, "body": body or title, "group": "AgentHub"}
            if url:
                payload["url"] = url
            req = urllib.request.Request((n.get("bark_server") or "https://api.day.app").rstrip("/") + "/push",
                                         data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json; charset=utf-8"})
        else:
            return "不认识的通知方式"
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
        return "ok"
    except Exception as e:
        log("推送失败", e)
        return f"推送失败：{e}"


def notify_async(*a, **k):
    threading.Thread(target=send_notify, args=a, kwargs=k, daemon=True).start()


def last_text(t):
    with LOCK:
        for ev in reversed(t["events"]):
            if ev.get("kind") == "text" and not ev.get("sub"):
                return " ".join(str(ev.get("text", "")).split())[:120]
            if ev.get("kind") == "user":
                break
    return ""


def list_projects():
    root = CFG["projects_root"]
    items = []
    try:
        for name in sorted(os.listdir(root), key=str.lower):
            p = os.path.join(root, name)
            if os.path.isdir(p) and not name.startswith("."):
                items.append({"name": name, "path": p})
    except Exception:
        pass
    for name, p in (CFG.get("extra_projects") or {}).items():
        if os.path.isdir(p):
            items.append({"name": name, "path": p})
    return items


def resolve_project(name):
    for p in list_projects():
        if p["name"] == name:
            return p["path"]
    return ""


def memory_block():
    m = (CFG.get("memory") or "").strip()
    out = ("关于用户（用户在 AgentHub 里写下、希望你一直记住的信息）：\n" + m) if m else ""
    if CFG.get("auto_memory", True):
        out = (out + "\n\n" if out else "") + AUTO_MEMORY_HINT
    return out


def process_memory_marks(t, since):
    if not CFG.get("auto_memory", True):
        return
    with LOCK:
        texts = [str(ev.get("text") or "") for ev in t["events"] if ev.get("kind") == "text" and ev.get("t", 0) >= since - 1]
    new = []
    cur = CFG.get("memory") or ""
    for txt in texts:
        for m in MEMORY_MARK.finditer(txt):
            item = " ".join(m.group(1).split())[:300]
            if item and item not in cur and item not in new:
                new.append(item)
    if not new:
        return
    CFG["memory"] = (cur.rstrip() + "\n" if cur.strip() else "") + "\n".join("- " + x for x in new)
    save_config()
    write_prompt_files()
    for x in new:
        emit(t, {"kind": "memory", "text": x})


def write_prompt_files():
    mem = memory_block()
    with open(CHAT_PROMPT_PATH, "w", encoding="utf-8") as f:
        f.write(CHAT_SYSTEM_PROMPT + ("\n" + mem + "\n" if mem else ""))
    with open(MEMORY_PROMPT_PATH, "w", encoding="utf-8") as f:
        f.write(mem)


def project_memory_path(name):
    p = resolve_project(name)
    if not p:
        raise ValueError("找不到这个项目：" + name)
    return p, os.path.join(p, "AGENTS.md")


def read_project_memory(name):
    p, f = project_memory_path(name)
    try:
        with open(f, encoding="utf-8-sig") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def write_project_memory(name, text):
    p, f = project_memory_path(name)
    with open(f, "w", encoding="utf-8") as fh:
        fh.write(text)
    cl = os.path.join(p, "CLAUDE.md")
    if text.strip() and not os.path.exists(cl):
        with open(cl, "w", encoding="utf-8") as fh:
            fh.write("@AGENTS.md\n")


def delete_project(name, with_folder):
    p = resolve_project(name)
    if not p:
        raise ValueError("找不到这个项目：" + name)
    with LOCK:
        ts = [t for t in TASKS.values() if t.get("kind") != "chat" and t.get("project") == name]
        if any(t["status"] in ("running", "waiting", "starting") for t in ts):
            raise ValueError("这个项目里还有对话在运行，先停止")
        for t in ts:
            TASKS.pop(t["id"], None)
            _dirty.discard(t["id"])
    for t in ts:
        try:
            os.remove(os.path.join(TASK_DIR, t["id"] + ".json"))
        except FileNotFoundError:
            pass
        broadcast({"type": "deleted", "task": t["id"]})
    extra = CFG.get("extra_projects") or {}
    removed_folder = False
    if name in extra:
        extra.pop(name, None)
        save_config()
    elif with_folder:
        root = os.path.abspath(CFG["projects_root"])
        if os.path.dirname(os.path.abspath(p)) != root:
            raise ValueError("只能删除项目文件夹里的项目")
        if IS_WIN:
            ps = ("Add-Type -AssemblyName Microsoft.VisualBasic; "
                  "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory($env:AH_DEL, 'OnlyErrorDialogs', 'SendToRecycleBin')")
            env = dict(os.environ, AH_DEL=p)
            r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], env=env, capture_output=True, timeout=120,
                               stdin=subprocess.DEVNULL, **popen_kwargs())
            if os.path.exists(p):
                raise ValueError("移到回收站失败：" + (r.stderr or b"").decode("utf-8", "replace")[:300])
        else:
            shutil.rmtree(p)
        removed_folder = True
    broadcast({"type": "projects"})
    return {"ok": True, "deleted_tasks": len(ts), "removed_folder": removed_folder}


def create_project(name, path=""):
    name = (name or "").strip()
    bad = '<>:"/\\|?*'
    if path:
        path = os.path.abspath(os.path.expanduser(path.strip()))
        if not os.path.isdir(path):
            raise ValueError("这个文件夹不存在：" + path)
        name = name or os.path.basename(path.rstrip("\\/")) or path
        CFG.setdefault("extra_projects", {})[name] = path
        save_config()
        return {"name": name, "path": path}
    if not name or any(c in bad for c in name) or name in (".", ".."):
        raise ValueError("项目名不能为空，也不能有这些字符：" + bad)
    p = os.path.join(CFG["projects_root"], name)
    os.makedirs(p, exist_ok=True)
    git = shutil.which("git")
    if git and not os.path.exists(os.path.join(p, ".git")):
        try:
            subprocess.run([git, "init", "-q"], cwd=p, timeout=20, capture_output=True,
                           stdin=subprocess.DEVNULL, **popen_kwargs())
        except Exception:
            pass
    return {"name": name, "path": p}


# ---------------------------------------------------------------- 工具调用的简短描述


def summarize_tool(name, inp):
    if not isinstance(inp, dict):
        return trunc(inp, 200)
    for key in ("command", "CommandLine", "file_path", "AbsolutePath", "TargetFile", "notebook_path", "path",
                "DirectoryPath", "SearchPath", "pattern", "Query", "url", "Url", "query", "description", "prompt"):
        v = inp.get(key)
        if isinstance(v, str) and v.strip():
            s = v.strip()
            if key == "pattern" and inp.get("path"):
                s += "  （在 " + str(inp["path"]) + "）"
            return trunc(s, 400)
    for v in inp.values():
        if isinstance(v, str) and v.strip() and len(v) < 400:
            return v.strip()
    return trunc(json.dumps(inp, ensure_ascii=False), 300)


def flatten_content(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        out = []
        for b in c:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    out.append(b.get("text", ""))
                elif b.get("type") == "image":
                    out.append("[图片]")
                else:
                    out.append(json.dumps(b, ensure_ascii=False))
            else:
                out.append(str(b))
        return "\n".join(out)
    if c is None:
        return ""
    return json.dumps(c, ensure_ascii=False)


# ---------------------------------------------------------------- 解析 Claude Code 输出


def _stream_emit(t, st, key, force=False):
    b = st["blocks"].get(key)
    if not b:
        return
    now = time.time()
    if not force and now - b["last"] < 0.12:
        return
    b["last"] = now
    emit(t, {"kind": b["kind"], "ref": b["ref"], "text": b["text"], "streaming": not force})


def parse_claude(t, o, st):
    typ = o.get("type")
    if o.get("session_id"):
        t["session_id"] = o["session_id"]
    if typ == "rate_limit_event":
        info = o.get("rate_limit_info") or {}
        note_claude_rate_limit(info)
        if info.get("status") == "rejected":
            st["quota_hit"] = True
        if info.get("status") in ("allowed_warning", "rejected"):
            emit(t, {"kind": "info", "text": "Claude 额度提醒：" + ("快用完了" if info.get("status") == "allowed_warning" else "已用完") +
                     "（" + CLAUDE_LIMIT_NAMES.get(info.get("rateLimitType"), info.get("rateLimitType") or "") + "）"})
        broadcast({"type": "quota", "quota": quota_snapshot()})
        return
    if typ == "stream_event":
        ev = o.get("event") or {}
        et = ev.get("type")
        if o.get("parent_tool_use_id"):
            return
        if et == "message_start":
            st["msg_id"] = (ev.get("message") or {}).get("id") or uuid.uuid4().hex
        elif et == "content_block_start":
            cb = ev.get("content_block") or {}
            kind = {"text": "text", "thinking": "thinking"}.get(cb.get("type"))
            if kind:
                key = (st.get("msg_id"), ev.get("index"))
                ref = f"s{t['turns']}:{st.get('msg_id')}:{ev.get('index')}"
                st["blocks"][key] = {"kind": kind, "ref": ref, "text": "", "last": 0}
                st["queue"].setdefault((st.get("msg_id"), kind), []).append(ref)
        elif et == "content_block_delta":
            key = (st.get("msg_id"), ev.get("index"))
            b = st["blocks"].get(key)
            d = ev.get("delta") or {}
            if b:
                b["text"] += d.get("text") or d.get("thinking") or ""
                _stream_emit(t, st, key)
        elif et == "content_block_stop":
            _stream_emit(t, st, (st.get("msg_id"), ev.get("index")), force=True)
        return
    if typ == "system":
        sub = o.get("subtype")
        if sub == "init":
            emit(t, {"kind": "info", "sys": True, "text": f"Claude Code 已启动 · 模型 {o.get('model', '?')} · 权限 {o.get('permissionMode', '?')}"})
        elif sub == "api_retry":
            emit(t, {"kind": "info", "text": f"接口重试中（第 {o.get('attempt')} 次，原因 {o.get('error')}）"})
        elif sub == "permission_denied":
            emit(t, {"kind": "info", "text": "一个操作没被批准，Claude 会换别的办法。"})
        return
    if typ == "assistant":
        sub = bool(o.get("parent_tool_use_id"))
        mid = (o.get("message") or {}).get("id")
        for b in (o.get("message") or {}).get("content") or []:
            bt = b.get("type")
            if bt in ("text", "thinking"):
                text = b.get("text") if bt == "text" else b.get("thinking")
                q = st["queue"].get((mid, bt)) if not sub else None
                ref = q.pop(0) if q else None
                if not (text or "").strip():
                    continue
                ev = {"kind": bt, "text": text, "streaming": False}
                if bt == "text":
                    ev["sub"] = sub
                if ref:
                    ev["ref"] = ref
                emit(t, ev)
            elif bt == "tool_use":
                name = b.get("name", "?")
                inp = b.get("input") or {}
                if name == "TodoWrite":
                    items = [{"text": x.get("content") or x.get("activeForm") or "", "status": x.get("status", "pending")}
                             for x in inp.get("todos", []) if isinstance(x, dict)]
                    emit(t, {"kind": "plan", "items": items})
                    st["silent_refs"].add(b.get("id"))
                else:
                    emit(t, {"kind": "tool", "ref": b.get("id"), "name": name,
                             "summary": summarize_tool(name, inp), "input": trunc(inp, 3000),
                             "status": "running", "sub": sub})
        return
    if typ == "user":
        content = (o.get("message") or {}).get("content")
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    ref = b.get("tool_use_id")
                    if ref in st["silent_refs"] or not has_ref(t, ref):
                        continue
                    emit(t, {"kind": "tool", "ref": ref, "status": "error" if b.get("is_error") else "ok",
                             "output": trunc(flatten_content(b.get("content")))})
        return
    if typ == "result":
        st["got_result"] = True
        is_err = bool(o.get("is_error")) or (o.get("subtype") not in (None, "success"))
        st["is_error"] = is_err
        ev = {"kind": "result", "ok": not is_err, "duration_ms": o.get("duration_ms"),
              "turns": o.get("num_turns"), "cost": o.get("total_cost_usd"),
              "denials": len(o.get("permission_denials") or [])}
        if is_err:
            ev["text"] = trunc(o.get("result") or o.get("subtype") or "出错了", 3000)
        st["result_ev"] = ev
        return


# ---------------------------------------------------------------- 解析 Codex 输出


def parse_codex(t, o, st):
    typ = o.get("type", "")
    if typ == "thread.started":
        t["session_id"] = o.get("thread_id") or t.get("session_id", "")
        emit(t, {"kind": "info", "sys": True, "text": "Codex 已启动"})
        return
    if typ.startswith("item."):
        it = o.get("item") or {}
        itype = it.get("type")
        done = typ == "item.completed"
        ref = f"cx{t['turns']}:{it.get('id')}"
        if itype == "agent_message":
            if done and (it.get("text") or "").strip():
                emit(t, {"kind": "text", "text": it["text"]})
        elif itype == "reasoning":
            if done and (it.get("text") or "").strip():
                emit(t, {"kind": "thinking", "text": it["text"]})
        elif itype == "command_execution":
            status = "running"
            if done or it.get("status") in ("completed", "failed", "declined"):
                ok = it.get("status") == "completed" and it.get("exit_code") in (0, None)
                status = "ok" if ok else "error"
            ev = {"kind": "tool", "ref": ref, "name": "Shell", "summary": trunc(it.get("command", ""), 400),
                  "status": status}
            if it.get("aggregated_output"):
                out = it["aggregated_output"]
                if it.get("exit_code") not in (0, None):
                    out += f"\n（退出码 {it.get('exit_code')}）"
                ev["output"] = trunc(out)
            emit(t, ev)
        elif itype == "file_change":
            changes = [{"path": c.get("path", ""), "kind": c.get("kind", "")} for c in it.get("changes", []) if isinstance(c, dict)]
            emit(t, {"kind": "files", "ref": ref, "changes": changes, "status": it.get("status", "")})
        elif itype == "mcp_tool_call":
            status = "running" if not done else ("error" if it.get("status") == "failed" else "ok")
            emit(t, {"kind": "tool", "ref": ref, "name": f"MCP {it.get('server', '')}.{it.get('tool', '')}",
                     "summary": trunc(it.get("arguments", ""), 300), "status": status})
        elif itype == "web_search":
            emit(t, {"kind": "tool", "ref": ref, "name": "WebSearch", "summary": it.get("query", ""),
                     "status": "ok" if done else "running"})
        elif itype == "todo_list":
            items = [{"text": x.get("text", ""), "status": "completed" if x.get("completed") else "pending"}
                     for x in it.get("items", []) if isinstance(x, dict)]
            emit(t, {"kind": "plan", "ref": ref, "items": items})
        elif itype == "error":
            emit(t, {"kind": "error", "text": it.get("message", "出错了")})
        elif done:
            emit(t, {"kind": "info", "text": f"[{itype}]"})
        return
    if typ == "turn.completed":
        st["got_result"] = True
        u = o.get("usage") or {}
        st["result_ev"] = {"kind": "result", "ok": True, "usage": u,
                           "duration_ms": int((time.time() - st["start"]) * 1000)}
        return
    if typ == "turn.failed":
        st["got_result"] = True
        st["is_error"] = True
        err = (o.get("error") or {}).get("message") or "这一轮失败了"
        st["result_ev"] = {"kind": "result", "ok": False, "text": trunc(err, 3000),
                           "duration_ms": int((time.time() - st["start"]) * 1000)}
        return
    if typ == "error":
        emit(t, {"kind": "error", "text": trunc(o.get("message") or json.dumps(o, ensure_ascii=False), 3000)})
        return


# ---------------------------------------------------------------- 额度

QUOTA = {"claude": {}, "codex": {}, "agy": {}}
QUOTA_PATH = os.path.join(DATA_DIR, "quota.json")
_quota_lock = threading.Lock()


def save_quota():
    try:
        atomic_write_json(QUOTA_PATH, QUOTA)
    except Exception as e:
        log("保存额度失败", e)


def load_quota():
    try:
        with open(QUOTA_PATH, encoding="utf-8") as f:
            QUOTA.update(json.load(f))
    except Exception:
        pass


def _epoch(v):
    try:
        v = float(v)
        return v / 1000 if v > 1e12 else v
    except Exception:
        return None


CLAUDE_LIMIT_NAMES = {"five_hour": "5 小时", "seven_day": "每周", "seven_day_opus": "每周（Opus）",
                      "seven_day_sonnet": "每周（Sonnet）", "overage": "额外用量"}


QUOTA_WORDS = re.compile(r"usage limit|rate.?limit|quota|resource.?exhausted|limit (?:has been )?reached|reached your|hit your|"
                         r"too many requests|\b429\b|out of credits|额度|限额|用完|上限", re.I)


def retry_time_from(text):
    m = re.search(r"(?:try again|retry|resets?|available again)\s*(?:in|after)\s*(?:about\s*)?(\d+(?:\.\d+)?)\s*(second|sec|minute|min|hour|hr|day)", text or "", re.I)
    if m:
        k = m.group(2).lower()
        mult = 86400 if k.startswith("d") else 3600 if k.startswith("h") else 60 if k.startswith("m") else 1
        return time.time() + float(m.group(1)) * mult
    m = re.search(r"(\d+)\s*(小时|分钟|天)后", text or "")
    if m:
        return time.time() + int(m.group(1)) * {"小时": 3600, "分钟": 60, "天": 86400}[m.group(2)]
    return None


def mark_exhausted(agent, until=None, why=""):
    until = until or (time.time() + 30 * 60)
    with _quota_lock:
        ex = QUOTA.setdefault("exhausted", {})
        old = ex.get(agent) or {}
        if old.get("until", 0) >= until and old.get("why"):
            return
        ex[agent] = {"until": until, "why": why or old.get("why", "")}
    save_quota()
    log("额度用完：", agent, "到", time.strftime("%m-%d %H:%M", time.localtime(until)), why)


def clear_exhausted(agent):
    with _quota_lock:
        if (QUOTA.get("exhausted") or {}).pop(agent, None) is not None:
            save_quota()


def is_exhausted(agent):
    with _quota_lock:
        x = (QUOTA.get("exhausted") or {}).get(agent)
    return bool(x and x.get("until", 0) > time.time())


def exhausted_until(agent):
    with _quota_lock:
        x = (QUOTA.get("exhausted") or {}).get(agent) or {}
    return x.get("until", 0)


def quota_score(agent):
    """0~100，越大越宽裕；不知道的时候给 50。"""
    if is_exhausted(agent):
        return 0
    with _quota_lock:
        wins = list(((QUOTA.get(agent) or {}).get("windows") or {}).values())
    nums = [w["remaining"] for w in wins if w.get("remaining") is not None]
    if nums:
        return min(nums)
    st = [w.get("status") for w in wins]
    if "rejected" in st:
        return 0
    if "allowed_warning" in st:
        return 20
    return 70 if st else 50


def pick_fallback(cur, exclude=()):
    order = [a for a in (CFG.get("fallback_order") or ["claude", "codex", "agy"]) if a in ("claude", "codex", "agy")]
    order += [a for a in ("claude", "codex", "agy") if a not in order]
    for a in order:
        if a != cur and a not in exclude and a in installed_agents() and not is_exhausted(a):
            return a
    return None


def fmt_until(ts):
    if not ts:
        return ""
    return time.strftime("%H:%M", time.localtime(ts)) if ts - time.time() < 86400 else time.strftime("%m月%d日 %H:%M", time.localtime(ts))


def note_claude_rate_limit(info):
    """Claude 后台模式只给状态和重置时间，没有百分比。"""
    if not isinstance(info, dict):
        return
    typ = info.get("rateLimitType") or info.get("rate_limit_type") or "five_hour"
    util = info.get("utilization")
    with _quota_lock:
        q = QUOTA.setdefault("claude", {})
        w = q.setdefault("windows", {})
        w[typ] = {"label": CLAUDE_LIMIT_NAMES.get(typ, typ), "status": info.get("status", ""),
                  "resets_at": _epoch(info.get("resetsAt") or info.get("resets_at")),
                  "remaining": (round(100 - float(util) * (100 if float(util) <= 1 else 1), 1) if util is not None else None)}
        q["updated"] = time.time()
    save_quota()
    if info.get("status") == "rejected":
        mark_exhausted("claude", _epoch(info.get("resetsAt") or info.get("resets_at")), "Claude " + CLAUDE_LIMIT_NAMES.get(typ, typ) + "额度用完")
    elif info.get("status") == "allowed" and typ == "five_hour" and exhausted_until("claude") and not any(
            w.get("status") == "rejected" for w in (QUOTA.get("claude") or {}).get("windows", {}).values()):
        clear_exhausted("claude")


def codex_home():
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def refresh_codex_quota():
    files = glob.glob(os.path.join(codex_home(), "sessions", "*", "*", "*", "*.jsonl"))
    files += glob.glob(os.path.join(codex_home(), "sessions", "*.jsonl"))
    if not files:
        return
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    for fp in files[:5]:
        try:
            with open(fp, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 400_000))
                tail = f.read().decode("utf-8", "replace").splitlines()
        except Exception:
            continue
        for line in reversed(tail):
            if '"rate_limits"' not in line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            p = o.get("payload") or o
            rl = p.get("rate_limits") or (p.get("info") or {}).get("rate_limits")
            if not isinstance(rl, dict):
                continue
            wins = {}
            for key in ("primary", "secondary"):
                x = rl.get(key)
                if isinstance(x, dict) and x.get("used_percent") is not None:
                    mins = x.get("window_minutes") or 0
                    label = "5 小时" if mins and mins <= 360 else ("每周" if mins and mins >= 10000 else f"{mins} 分钟")
                    wins[key] = {"label": label, "remaining": round(100 - float(x["used_percent"]), 1),
                                 "resets_at": _epoch(x.get("resets_at"))}
            if not wins:
                continue
            ts = o.get("timestamp")
            try:
                import datetime
                upd = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() if ts else os.path.getmtime(fp)
            except Exception:
                upd = os.path.getmtime(fp)
            with _quota_lock:
                QUOTA["codex"] = {"windows": wins, "updated": upd, "plan": rl.get("plan_type") or "",
                                  "reached": rl.get("rate_limit_reached_type")}
            save_quota()
            empty = [w for w in wins.values() if w["remaining"] <= 0.5]
            if empty or rl.get("rate_limit_reached_type"):
                until = max((w.get("resets_at") or 0) for w in (empty or wins.values())) or None
                mark_exhausted("codex", until, "Codex 额度用完")
            elif exhausted_until("codex") and exhausted_until("codex") < time.time() + 1:
                clear_exhausted("codex")
            return


_agy_quota_last = [0.0]


def refresh_agy_quota(force=False):
    path = TOOLS["agy"]["path"]
    if not path:
        return
    if not force and time.time() - _agy_quota_last[0] < 120:
        return
    _agy_quota_last[0] = time.time()
    try:
        r = subprocess.run([path, "-p", "/usage"], capture_output=True, timeout=90,
                           stdin=subprocess.DEVNULL, cwd=chat_dir(), **popen_kwargs())
        text = ((r.stdout or b"") + b"\n" + (r.stderr or b"")).decode("utf-8", "replace")
    except Exception as e:
        log("读取 Gemini 额度失败", e)
        return
    wins = {}
    for line in text.splitlines():
        m = re.search(r"^\s*(.*?)\s+(Weekly|Five Hour|Daily)\s+Limit Remaining\s+(\d+(?:\.\d+)?)%\s*(.*)$", line, re.I)
        if not m:
            continue
        group, kind, pct, reset = m.group(1).strip(), m.group(2), float(m.group(3)), m.group(4).strip()
        label = {"weekly": "每周", "five hour": "5 小时", "daily": "每天"}[kind.lower()]
        if group and group.lower() != "gemini models":
            label = group + " · " + label
        wins[group + kind] = {"label": label, "remaining": pct, "resets_text": reset}
    with _quota_lock:
        QUOTA["agy"] = {"windows": wins, "updated": time.time(), "raw": "" if wins else trunc(text.strip(), 800)}
    save_quota()
    empty = [w for w in wins.values() if w["remaining"] <= 0.5]
    if empty:
        import datetime
        until = None
        for w in empty:
            try:
                ts = datetime.datetime.strptime(w["resets_text"].replace("GMT", "").replace("UTC", "").strip(), "%Y-%m-%d %H:%M") \
                    .replace(tzinfo=datetime.timezone.utc).timestamp()
                until = max(until or 0, ts)
            except Exception:
                pass
        mark_exhausted("agy", until, "Gemini 额度用完")
    elif wins and is_exhausted("agy"):
        clear_exhausted("agy")


def quota_snapshot(refresh=False):
    if refresh:
        try:
            refresh_codex_quota()
        except Exception as e:
            log("读取 Codex 额度失败", e)
        refresh_agy_quota(force=False)
    with _quota_lock:
        q = json.loads(json.dumps(QUOTA))
    now = time.time()
    q["exhausted"] = {a: x for a, x in (q.get("exhausted") or {}).items() if x.get("until", 0) > now}
    q["failover"] = {"auto": CFG.get("auto_failover", True), "order": CFG.get("fallback_order") or ["claude", "codex", "agy"],
                     "installed": installed_agents()}
    return q


def after_turn_quota(agent):
    def job():
        try:
            if agent == "codex":
                time.sleep(1)
                refresh_codex_quota()
            elif agent == "agy":
                refresh_agy_quota(force=True)
            broadcast({"type": "quota", "quota": quota_snapshot()})
        except Exception as e:
            log("刷新额度出错", e)
    threading.Thread(target=job, daemon=True).start()


# ---------------------------------------------------------------- 解析 Antigravity (agy) 输出


def parse_agy(t, o, st):
    ev = o.get("event")
    if o.get("conversation_id"):
        t["session_id"] = o["conversation_id"]
    if ev == "init":
        ini = o.get("init") or {}
        emit(t, {"kind": "info", "sys": True,
                 "text": f"Gemini (Antigravity) 已启动 · 模型 {ini.get('model', '默认')} · 权限 {ini.get('permission_mode', '?')}"})
        return
    if ev == "step_update":
        su = o.get("step_update") or {}
        if su.get("conversation_id"):
            t["session_id"] = su["conversation_id"]
        stype = su.get("step_type")
        state = su.get("state")
        sub = bool(su.get("subagent_info"))
        ref = f"ag{t['turns']}:{su.get('step_index')}"
        if stype == "agent_response":
            b = st["blocks"].setdefault(ref, {"kind": "text", "ref": ref, "text": "", "last": 0})
            full = su.get("text") or su.get("response") or su.get("content")
            delta = su.get("text_delta") or su.get("delta") or ""
            if isinstance(full, str) and full:
                b["text"] = full
            elif isinstance(delta, str) and delta:
                b["text"] += delta
            th = su.get("thinking_delta") or su.get("thinking")
            if isinstance(th, str) and th:
                tb = st["blocks"].setdefault(ref + "t", {"kind": "thinking", "ref": ref + "t", "text": "", "last": 0})
                if su.get("thinking"):
                    tb["text"] = th
                else:
                    tb["text"] += th
                _stream_emit(t, st, ref + "t", force=(state == "DONE"))
            if b["text"]:
                if not sub:
                    st["agy_text"] = True
                _stream_emit(t, st, ref, force=(state == "DONE"))
            return
        if stype == "tool" or su.get("tool_name") or su.get("tool_info"):
            info = su.get("tool_info") or {}
            name = su.get("tool_name") or info.get("name") or "tool"
            params = info.get("parameters") or {}
            err = info.get("error")
            status = "running" if state == "ACTIVE" else ("error" if err else "ok")
            evd = {"kind": "tool", "ref": ref, "name": name, "summary": summarize_tool(name, params),
                   "input": trunc(params, 3000), "status": status, "sub": sub}
            out = info.get("output")
            if out not in (None, ""):
                evd["output"] = trunc(flatten_content(out))
            if err:
                msg = err.get("message") if isinstance(err, dict) else str(err)
                evd["output"] = (evd.get("output", "") + "\n" + (msg or "")).strip()
            emit(t, evd)
            return
        return
    if ev == "result":
        r = o.get("result") or {}
        st["got_result"] = True
        ok = (r.get("status") or "SUCCESS").upper() == "SUCCESS"
        st["is_error"] = not ok
        if not st.get("agy_text") and isinstance(r.get("response"), str) and r["response"].strip():
            emit(t, {"kind": "text", "text": r["response"]})
        u = r.get("usage") or {}
        evd = {"kind": "result", "ok": ok, "usage": {"input_tokens": u.get("input_tokens"), "output_tokens": u.get("output_tokens")},
               "duration_ms": int(float(r.get("duration_seconds") or (time.time() - st["start"])) * 1000),
               "turns": r.get("num_turns")}
        if not ok:
            evd["text"] = trunc(r.get("error") if isinstance(r.get("error"), str) else
                                json.dumps(r.get("error") or r.get("status"), ensure_ascii=False), 3000)
        st["result_ev"] = evd
        return
    if ev == "error" or o.get("type") == "error":
        emit(t, {"kind": "error", "text": trunc(o.get("message") or json.dumps(o, ensure_ascii=False), 3000)})


# ---------------------------------------------------------------- 运行一轮

AGENT_NAMES = {"claude": "Claude", "codex": "Codex", "agy": "Gemini"}
CLAUDE_MODES = {"plan": "plan", "ask": "default", "edits": "acceptEdits", "full": "bypassPermissions"}
CODEX_MODES = {"plan": "read-only", "ask": "read-only", "edits": "workspace-write", "full": "danger-full-access"}


def safe_arg(v):
    """模型名之类只允许安全字符，避免在 Windows 的 .cmd 里出问题。"""
    v = (v or "").strip()
    if v and not re.fullmatch(r"[A-Za-z0-9._:\-\[\]]{1,80}", v):
        raise ValueError("模型名只能包含字母、数字和 . _ - : 这些符号")
    return v


def build_command(t, resume, images=()):
    agent = t["agent"]
    if agent == "claude":
        exe = TOOLS["claude"]["path"] or find_claude()
        if not exe:
            raise RuntimeError("这台电脑上没找到 Claude Code。先运行“安装.bat”或手动安装。")
        cmd = [exe, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        if t.get("kind") == "chat":
            cmd += ["--system-prompt-file", CHAT_PROMPT_PATH,
                    "--tools", "Read,WebSearch,WebFetch", "--allowedTools", "Read,WebSearch,WebFetch",
                    "--disallowedTools", "mcp__*", "--permission-mode", "default", "--settings", HOOK_SETTINGS_PATH]
        else:
            cmd += ["--permission-mode", CLAUDE_MODES.get(t["mode"], "acceptEdits"), "--settings", HOOK_SETTINGS_PATH]
            if memory_block():
                cmd += ["--append-system-prompt-file", MEMORY_PROMPT_PATH]
        if t.get("model"):
            cmd += ["--model", t["model"]]
        if t.get("effort"):
            cmd += ["--effort", t["effort"]]
        if resume and t.get("session_id"):
            cmd += ["--resume", t["session_id"]]
        return cmd
    if agent == "codex":
        exe = TOOLS["codex"]["path"] or find_codex()
        if not exe:
            raise RuntimeError("这台电脑上没找到 Codex。先运行“安装.bat”或手动安装。")
        # 工作目录通过进程的 cwd 传，不放在命令行里（Windows 上 codex.cmd 对特殊字符很敏感）
        cmd = [exe, "exec", "--json"]
        for p in images:
            cmd += ["--image", p]
        sandbox = "read-only" if t.get("kind") == "chat" else CODEX_MODES.get(t["mode"], "workspace-write")
        cmd += ["--skip-git-repo-check", "--sandbox", sandbox]
        if t.get("model"):
            cmd += ["-m", t["model"]]
        if t.get("effort"):
            cmd += ["-c", "model_reasoning_effort=" + t["effort"]]
        if resume and t.get("session_id"):
            cmd += ["resume", t["session_id"], "-"]
        else:
            cmd += ["-"]
        return cmd
    if agent == "agy":
        exe = TOOLS["agy"]["path"] or find_agy()
        if not exe:
            raise RuntimeError("这台电脑上没找到 Antigravity (agy)。")
        cmd = [exe, "--input-format", "stream-json", "--output-format", "stream-json"]
        if t["mode"] == "plan" and t.get("kind") != "chat":
            cmd += ["--mode", "plan"]
        elif t["mode"] == "full":
            cmd += ["--dangerously-skip-permissions"]
        else:
            cmd += ["--mode", "auto"]
        cmd += ["--print-timeout", "10m" if t.get("kind") == "chat" else "45m"]
        if t.get("model"):
            cmd += ["--model", t["model"]]
        if t.get("effort"):
            cmd += ["--effort", t["effort"]]
        if resume and t.get("session_id"):
            cmd += ["--conversation", t["session_id"]]
        return cmd
    raise RuntimeError("不认识的助手：" + str(agent))


def shape_prompt(t, prompt, resume, images=(), files=()):
    """给命令行用的完整提示：附件、记忆、聊天模式说明。返回 (提示, 图片路径)。"""
    if not os.path.isdir(t["cwd"]):
        raise RuntimeError("项目文件夹不存在了：" + t["cwd"])
    paths, file_lines = attach_files(t, images, files)
    full = prompt
    if t.get("kind") == "chat" and t["agent"] in ("codex", "agy") and not resume:
        full = ("（这是普通聊天：除非我明确要求，否则不要改动文件或运行命令。"
                "如果我让你画图或生成图片，直接用你的图片生成工具，并把图片保存在当前文件夹里。）\n\n") + full
    if t["agent"] in ("codex", "agy") and not resume:
        pre = []
        if memory_block():
            pre.append(memory_block())
        if t["agent"] == "agy" and t.get("kind") != "chat":
            try:
                pm = read_project_memory(t["project"]).strip()
                if pm:
                    pre.append("这个项目的说明（来自项目里的 AGENTS.md）：\n" + pm[:6000])
            except Exception:
                pass
        if pre:
            full = "【背景信息，不用回复这部分】\n" + "\n\n".join(pre) + "\n【背景信息结束】\n\n" + full
    if paths:
        if t["agent"] == "claude":
            full += "\n\n（我附上了 %d 张图片，先用 Read 工具逐一查看再回答：\n%s）" % (len(paths), "\n".join("- " + p for p in paths))
        elif t["agent"] == "agy":
            full += "\n\n（我附上了 %d 张图片，先用 view_file 逐一查看再回答：\n%s）" % (len(paths), "\n".join("- " + p for p in paths))
        else:
            full += "\n\n（我附上了 %d 张图片：%s）" % (len(paths), "、".join(os.path.basename(p) for p in paths))
    if file_lines:
        how = {"claude": "用 Read 工具", "agy": "用 view_file", "codex": "（可以用命令行或脚本）"}[t["agent"]]
        full += "\n\n（我附上了 %d 个文件，先%s读一下再回答。Word、Excel、PPT 已经帮你提取好文字版，读文字版就行：\n%s）" % (
            len(file_lines), how, "\n".join(file_lines))
    return full, paths


def clean_attachments(images, files):
    images = [i for i in (images or []) if isinstance(i, str) and upload_path(i)][:10]
    files = [{"id": f.get("id"), "name": str(f.get("name") or "")[:120]} for f in (files or [])
             if isinstance(f, dict) and upload_path(f.get("id"))][:10]
    return images, files


MODE_FOR = lambda agent, mode, kind: "plan" if kind == "chat" else ("edits" if (agent != "claude" and mode == "ask") else mode)


def ensure_sessions(t):
    t.setdefault("agent0", t["agent"])
    if "sessions" not in t:
        t["sessions"] = {t["agent"]: t["session_id"]} if t.get("session_id") else {}
        t["seen"] = {t["agent"]: len(t["events"])} if t.get("session_id") else {}
    t.setdefault("seen", {})
    t.setdefault("models", {})
    t.setdefault("efforts", {})


def switch_agent(t, new, text=""):
    old = t["agent"]
    if new == old:
        return
    with LOCK:
        t["models"][old] = t.get("model", "")
        t["efforts"][old] = t.get("effort", "")
        t["agent"] = new
        t["model"] = t["models"].get(new, "")
        t["effort"] = t["efforts"].get(new, "")
        t["mode"] = MODE_FOR(new, t["mode"], t.get("kind"))
        t["session_id"] = t["sessions"].get(new, "")
    emit(t, {"kind": "switch", "agent": new, "from": old, "text": text or ("换成 " + AGENT_NAMES[new] + " 接着聊")})
    set_status(t, t["status"])


def missed_context(t, agent, upto, limit=20000):
    """这个助手上次参与之后（或从没参与过时，从头开始），对话里发生了什么。"""
    start = t["seen"].get(agent, 0) if t["sessions"].get(agent) else 0
    lines = []
    with LOCK:
        evs = t["events"][start:upto]
    for ev in evs:
        if ev.get("hidden") or ev.get("sub"):
            continue
        if ev.get("kind") == "user":
            lines.append("我：" + str(ev.get("text") or ""))
        elif ev.get("kind") == "text":
            who = AGENT_NAMES.get(ev.get("agent") or t.get("agent0") or "", "另一个助手")
            lines.append(who + "：" + MEMORY_MARK.sub("", str(ev.get("text") or "")).strip())
    out = "\n\n".join(lines)
    return ("…（更早的省略）\n" + out[-limit:]) if len(out) > limit else out


def start_turn(t, prompt, mode=None, images=(), files=(), shown=None, agent=None):
    if t.get("flow"):
        return start_flow(t, prompt, images, files)
    with LOCK:
        if t["status"] in ("running", "waiting", "starting"):
            raise RuntimeError("这个任务还在运行，等它做完或先点停止。")
        if mode:
            t["mode"] = mode
        ensure_sessions(t)
        t["status"] = "starting"
        t.pop("_stop", None)
    if t.get("cwd"):
        os.makedirs(t["cwd"], exist_ok=True)
    if agent and agent in ("claude", "codex", "agy") and agent != t["agent"]:
        if agent not in installed_agents():
            set_status(t, "idle")
            raise RuntimeError("这台电脑上没装 " + AGENT_NAMES[agent])
        switch_agent(t, agent)
    if CFG.get("auto_failover", True) and is_exhausted(t["agent"]):
        nxt = pick_fallback(t["agent"])
        if nxt:
            switch_agent(t, nxt, "%s 额度用完了（%s 重置），这条由 %s 回答" % (
                AGENT_NAMES[t["agent"]], fmt_until(exhausted_until(t["agent"])), AGENT_NAMES[nxt]))
    images, files = clean_attachments(images, files)
    emit(t, {"kind": "user", "text": shown if shown is not None else prompt, "mode": t["mode"], "images": images, "files": files})
    t["_req"] = {"prompt": prompt, "images": images, "files": files, "ui": len(t["events"]) - 1, "tried": [t["agent"]]}
    threading.Thread(target=run_agent_turn, args=(t,), daemon=True).start()


def prepare_turn(t, prompt, images, files, upto):
    """按当前助手准备命令：续上它自己的会话，补上它不在时的对话。"""
    ag = t["agent"]
    with LOCK:
        t["session_id"] = t["sessions"].get(ag, "")
        t["turns"] += 1
    resume = bool(t["session_id"])
    missed = missed_context(t, ag, upto)
    if missed:
        if resume:
            prompt = "（你不在的时候，对话里多了这些内容：\n%s\n）\n\n%s" % (missed, prompt)
        elif t.get("imported"):
            src = SYNC_SRC.get(t["imported"].get("src"), {}).get("name", "网页")
            prompt = "下面是我之前在 %s 网页版上的一段对话记录，请接着这个上下文继续：\n<之前的对话>\n%s\n</之前的对话>\n\n%s" % (src, missed, prompt)
        else:
            prompt = "下面是这个对话之前的记录（之前由别的助手回答），请接着这个上下文继续：\n<之前的对话>\n%s\n</之前的对话>\n\n%s" % (missed, prompt)
    full, paths = shape_prompt(t, prompt, resume, images, files)
    return build_command(t, resume, paths if ag == "codex" else ()), full


def run_agent_turn(t):
    req = t["_req"]
    ok = False
    before = checkpoint_begin(t)
    try:
        while True:
            try:
                cmd, full = prepare_turn(t, req["prompt"], req["images"], req["files"], req["ui"])
            except Exception as e:
                emit(t, {"kind": "error", "text": str(e)})
                break
            ag = t["agent"]
            ok = run_turn(t, cmd, full, flow=True)
            with LOCK:
                if t.get("session_id"):
                    t["sessions"][ag] = t["session_id"]
                # 额度失败时，这条消息它多半没真正处理，下次补给它
                t["seen"][ag] = len(t["events"]) if (ok or not t.get("_quota_hit")) else req["ui"]
            if ok or t.get("_stop") or not t.get("_quota_hit"):
                break
            mark_exhausted(ag, t.get("_quota_until"), AGENT_NAMES[ag] + " 报告额度用完")
            nxt = pick_fallback(ag, req["tried"]) if CFG.get("auto_failover", True) else None
            if not nxt:
                if CFG.get("auto_failover", True):
                    emit(t, {"kind": "info", "text": "所有助手的额度都用完了，等额度恢复后再试。"})
                break
            req["tried"].append(nxt)
            switch_agent(t, nxt, "%s 额度用完了，自动换成 %s 继续" % (AGENT_NAMES[ag], AGENT_NAMES[nxt]))
    finally:
        checkpoint_end(t, before)
        if t.get("_stop"):
            emit(t, {"kind": "info", "text": "已停止。发一条消息可以接着做。"})
            set_status(t, "stopped")
        else:
            set_status(t, "done" if ok else "error")
            notify_async(("" if ok else "") + AGENT_NAMES.get(t["agent"], t["agent"]) + (" 回复好了" if ok else " 出错了"),
                         t["title"] + ("\n" + last_text(t) if ok and last_text(t) else ""), t["id"], force=bool(t.pop("force_notify", False)))


def run_turn(t, cmd, prompt, flow=False):
    st = {"got_result": False, "is_error": False, "silent_refs": set(), "start": time.time(),
          "blocks": {}, "queue": {}, "msg_id": None}
    env = dict(os.environ)
    if CFG.get("temp_dir") and os.path.isdir(CFG["temp_dir"]):
        env["TEMP"] = env["TMP"] = CFG["temp_dir"]
    env.update({
        "AGENTHUB_TASK": t["id"],
        "AGENTHUB_PORT": str(CFG["port"]),
        "AGENTHUB_SECRET": HOOK_SECRET,
        "AGENTHUB_TIMEOUT": str(CFG.get("approval_timeout_sec", 580)),
        "PYTHONIOENCODING": "utf-8",
        "NO_COLOR": "1",
    })
    log("启动", t["id"], " ".join(cmd))
    try:
        proc = subprocess.Popen(cmd, cwd=t["cwd"], env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen_kwargs())
    except Exception as e:
        emit(t, {"kind": "error", "text": f"启动失败：{e}"})
        if not flow:
            set_status(t, "error")
        return False
    with LOCK:
        PROCS[t["id"]] = proc
    if not flow or t["status"] != "running":
        set_status(t, "running")

    err_tail = []

    def read_err():
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                err_tail.append(line)
                del err_tail[:-40]

    threading.Thread(target=read_err, daemon=True).start()
    try:
        if t["agent"] == "agy":
            proc.stdin.write((json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n").encode("utf-8"))
        else:
            proc.stdin.write(prompt.encode("utf-8"))
        proc.stdin.close()
    except Exception as e:
        log("写入任务内容失败", e)

    parser = {"claude": parse_claude, "codex": parse_codex, "agy": parse_agy}[t["agent"]]
    for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        try:
            o = json.loads(line)
        except Exception:
            emit(t, {"kind": "log", "text": trunc(line, 2000)})
            continue
        try:
            parser(t, o, st)
        except Exception:
            log("解析出错", traceback.format_exc())
    rc = proc.wait()
    with LOCK:
        PROCS.pop(t["id"], None)
    deny_pending_for(t["id"], "任务已结束")
    ok = False
    if t.get("_stop"):
        if st.get("result_ev"):
            emit(t, st.pop("result_ev"))
        if not flow:
            emit(t, {"kind": "info", "text": "已停止。发一条消息可以接着做。"})
            set_status(t, "stopped")
    elif rc != 0 and not st["got_result"]:
        msg = "\n".join(err_tail[-15:]) or f"进程退出码 {rc}"
        emit(t, {"kind": "error", "text": trunc(msg, 3000)})
        if not flow:
            set_status(t, "error")
    else:
        try:
            collect_images(t, st["start"])
        except Exception:
            log("收集图片出错", traceback.format_exc())
        try:
            process_memory_marks(t, st["start"])
        except Exception:
            log("自动记忆出错", traceback.format_exc())
        if st.get("result_ev"):
            emit(t, st.pop("result_ev"))
        ok = not st["is_error"]
        if not flow:
            set_status(t, "done" if ok else "error")
    log("结束", t["id"], "rc=", rc)
    after_turn_quota(t["agent"])
    if flow:
        hit = st.get("quota_hit", False)
        blob = ""
        if not ok and not t.get("_stop"):
            with LOCK:
                recent = [str(ev.get("text") or "") + " " + str(ev.get("output") or "") for ev in t["events"]
                          if ev.get("t", 0) >= st["start"] - 1 and ev.get("kind") in ("error", "result", "info", "log")]
            blob = " ".join(recent) + " " + " ".join(err_tail[-15:])
            hit = hit or bool(QUOTA_WORDS.search(blob))
        t["_quota_hit"] = hit and not ok
        t["_quota_until"] = retry_time_from(blob) if t["_quota_hit"] else None
        return ok
    if not t.get("_stop"):
        ok = t["status"] == "done"
        notify_async(("" if ok else "") + AGENT_NAMES.get(t["agent"], t["agent"]) + (" 回复好了" if ok else " 出错了"),
                     t["title"] + ("\n" + last_text(t) if ok and last_text(t) else ""), t["id"])
    return ok


# ---------------------------------------------------------------- 三家联动


def installed_agents():
    return [a for a in ("claude", "codex", "agy") if TOOLS.get(a, {}).get("path")]


def transcript_of(t, upto=None, limit=30000):
    lines = []
    with LOCK:
        evs = list(t["events"])
    for ev in evs:
        if upto is not None and ev["i"] >= upto:
            break
        if ev.get("hidden") or ev.get("sub"):
            continue
        if ev.get("kind") == "user":
            lines.append("我：" + str(ev.get("text") or ""))
        elif ev.get("kind") == "text":
            who = AGENT_NAMES.get(ev.get("agent") or t["agent"], "AI")
            lines.append(who + "：" + MEMORY_MARK.sub("", str(ev.get("text") or "")).strip())
    hist = "\n\n".join(lines)
    return ("…（更早的省略）\n" + hist[-limit:]) if len(hist) > limit else hist


def create_compare(body, prompt):
    agents = [a for a in (body.get("compare") or []) if a in installed_agents()]
    skipped = [a for a in agents if is_exhausted(a)] if CFG.get("auto_failover", True) else []
    if skipped and len(agents) - len(skipped) >= 1:
        agents = [a for a in agents if a not in skipped]
    if len(agents) < 2 and not skipped:
        raise ValueError("至少要装好两个助手才能对比")
    kind = "chat" if body.get("kind") != "work" else "work"
    if kind == "chat":
        project, cwd = "聊天", chat_dir()
    else:
        project = body.get("project") or ""
        cwd = resolve_project(project)
        if not cwd:
            raise ValueError("找不到这个项目文件夹：" + project)
    gid = "g" + uuid.uuid4().hex[:8]
    cfg = body.get("agents_cfg") or {}
    out = []
    for a in agents:
        c = cfg.get(a) or {}
        eff = safe_arg(c.get("effort")) or ("low" if body.get("eco") else "")
        t = new_task(a, safe_arg(c.get("model")), eff, project, cwd,
                     "plan" if kind == "work" else "plan", prompt, kind)
        t["group"] = gid
        start_turn(t, prompt, None, body.get("images") or [], body.get("files") or [])
        if skipped and not out:
            emit(t, {"kind": "info", "text": "跳过了额度用完的：" + "、".join(AGENT_NAMES[x] for x in skipped)})
        out.append(public_task(t))
    return {"group": gid, "tasks": out, "skipped": skipped}


def switch_in_place(t, agent):
    if agent not in installed_agents():
        raise ValueError("这台电脑上没装 " + AGENT_NAMES.get(agent, agent))
    if t.get("flow"):
        raise ValueError("联动对话里不能换人")
    with LOCK:
        if t["status"] in ("running", "waiting", "starting"):
            raise ValueError("还在回复中，先停止再换人")
    ensure_sessions(t)
    switch_agent(t, agent)


def handoff(t, agent, prompt, images, files):
    """同一个对话里直接换人（不再新开对话）。新助手会自动拿到它没看过的聊天记录。"""
    switch_in_place(t, agent)
    start_turn(t, prompt or "请接着上面的内容继续。", None, images, files, shown=prompt or "接着做")
    return public_task(t)


ROLE_LABEL = {"write": "写代码", "review": "审查", "fix": "按审查意见修改", "test": "写测试并运行"}


def create_flow(body, prompt):
    typ = body.get("flow")
    inst = installed_agents()
    if typ == "pipeline":
        project = body.get("project") or ""
        cwd = resolve_project(project)
        if not cwd:
            raise ValueError("接力流水线要在一个项目里运行，先选项目")
        roles = body.get("roles") or {}
        writer = roles.get("writer") if (roles.get("writer") in inst or roles.get("writer") == "auto") else (inst[0] if inst else "")
        reviewer = roles.get("reviewer") if (roles.get("reviewer") in inst or roles.get("reviewer") == "auto") else \
            next((a for a in inst if a != writer), writer)
        tester = roles.get("tester") if roles.get("tester") in inst else ""
        if not writer:
            raise ValueError("没装任何助手")
        flow = {"type": "pipeline", "base_kind": "work", "roles": {"writer": writer, "reviewer": reviewer, "tester": tester},
                "mode": body.get("mode") if body.get("mode") in ("edits", "full") else "edits"}
        kind = "work"
        title_pre = ""
    elif typ == "roundtable":
        agents = [a for a in (body.get("agents") or inst) if a in inst]
        if len(agents) < 2:
            raise ValueError("圆桌讨论至少要两个助手")
        rounds = max(1, min(4, int(body.get("rounds") or 1)))
        summ = body.get("summarizer") if body.get("summarizer") in agents else "auto"
        flow = {"type": "roundtable", "base_kind": "chat", "agents": agents, "rounds": rounds, "summarizer": summ, "transcript": [],
                "seen": {}, "limit": max(60, min(600, int(body.get("limit") or 150)))}
        project, cwd, kind = "聊天", chat_dir(), "chat"
        title_pre = ""
    elif typ == "group":
        agents = [a for a in (body.get("agents") or inst) if a in inst]
        if not agents:
            raise ValueError("群里至少要有一个助手")
        if body.get("kind") == "work" and body.get("project"):
            project = body.get("project")
            cwd = resolve_project(project)
            if not cwd:
                raise ValueError("找不到这个项目")
            kind = "work"
        else:
            project, cwd, kind = "聊天", chat_dir(), "chat"
        flow = {"type": "group", "base_kind": kind, "agents": agents, "seen": {}, "max_hops": 3,
                "mode": body.get("mode") if body.get("mode") in ("plan", "edits", "full") else ("edits" if kind == "work" else "plan")}
        title_pre = ""
    else:
        raise ValueError("不认识的联动方式")
    t = new_task(inst[0] if inst else "claude", "", "", project, cwd, "plan", prompt, kind)
    t["title"] = title_pre + t["title"]
    flow["eco"] = bool(body.get("eco"))
    t["flow"] = flow
    t["sessions"] = {}
    t["models"] = {a: safe_arg(((body.get("agents_cfg") or {}).get(a) or {}).get("model")) for a in inst}
    t["efforts"] = {a: safe_arg(((body.get("agents_cfg") or {}).get(a) or {}).get("effort")) for a in inst}
    start_flow(t, prompt, body.get("images") or [], body.get("files") or [])
    return public_task(t)


def start_flow(t, prompt, images, files):
    with LOCK:
        if t["status"] in ("running", "waiting", "starting"):
            raise RuntimeError("还在进行中，等它结束或先点停止。")
        t["status"] = "starting"
        t.pop("_stop", None)
    images, files = clean_attachments(images, files)
    emit(t, {"kind": "user", "text": prompt, "images": images, "files": files})
    threading.Thread(target=run_flow, args=(t, prompt, images, files), daemon=True).start()


def _one_step(t, agent, prompt, kind, mode, fresh, images, files):
    with LOCK:
        save = {k: t.get(k) for k in ("agent", "session_id", "kind", "mode", "model", "effort")}
        sess = t.setdefault("sessions", {})
        t["agent"], t["kind"], t["mode"] = agent, kind, MODE_FOR(agent, mode, "work")
        t["session_id"] = "" if fresh else sess.get(agent, "")
        t["model"] = (t.get("models") or {}).get(agent, "")
        t["effort"] = (t.get("efforts") or {}).get(agent, "")
        if (t.get("flow") or {}).get("eco") and agent in ("codex", "agy", "claude") and not t["effort"]:
            t["effort"] = "low"
        t["turns"] += 1
        n0 = len(t["events"])
    resume = bool(t["session_id"])
    ok = False
    try:
        full, paths = shape_prompt(t, prompt(agent, resume) if callable(prompt) else prompt, resume, images, files)
        cmd = build_command(t, resume, paths if agent == "codex" else ())
        ok = run_turn(t, cmd, full, flow=True)
    except Exception as e:
        emit(t, {"kind": "error", "text": str(e)})
        t["_quota_hit"] = False
    with LOCK:
        texts = [str(ev.get("text") or "") for ev in t["events"][n0:] if ev.get("kind") == "text" and not ev.get("sub")]
        if not fresh and t.get("session_id"):
            sess[agent] = t["session_id"]
        for k, v in save.items():
            t[k] = v
    return ok, MEMORY_MARK.sub("", "\n\n".join(texts)).strip()


def run_step(t, agent, prompt, kind, mode, label, fresh=False, images=(), files=(), substitute=True):
    """跑一步；这个助手额度用完时自动换人重做这一步。prompt 可以是 fn(agent, 能否续上会话)。
    返回 (ok, 回答文字, 实际干活的助手)。"""
    tried = []
    auto = CFG.get("auto_failover", True)
    if auto and is_exhausted(agent):
        nxt = pick_fallback(agent)
        if nxt:
            emit(t, {"kind": "switch", "agent": nxt, "from": agent, "text": "%s 额度用完了（%s 重置），这一步换成 %s" % (
                AGENT_NAMES[agent], fmt_until(exhausted_until(agent)), AGENT_NAMES[nxt])})
            agent = nxt
    while True:
        tried.append(agent)
        emit(t, {"kind": "step", "label": label.replace("{who}", AGENT_NAMES[agent]), "agent": agent})
        ok, text = _one_step(t, agent, prompt, kind, mode, fresh, images, files)
        if ok or t.get("_stop") or not t.get("_quota_hit"):
            return ok, text, agent
        mark_exhausted(agent, t.get("_quota_until"), AGENT_NAMES[agent] + " 报告额度用完")
        if not substitute:
            emit(t, {"kind": "info", "text": "%s 额度用完了，这次先跳过它" % AGENT_NAMES[agent]})
            return ok, text, agent
        nxt = pick_fallback(agent, tried) if auto else None
        if not nxt:
            return ok, text, agent
        emit(t, {"kind": "switch", "agent": nxt, "from": agent, "text": "%s 额度用完了，这一步自动换成 %s 重做" % (AGENT_NAMES[agent], AGENT_NAMES[nxt])})
        agent = nxt


def richest(agents, exclude=()):
    c = [a for a in agents if a not in exclude] or list(agents)
    return max(c, key=lambda a: (quota_score(a), -list(agents).index(a)))


NO_FIX = re.compile(r"结论\s*[:：]\s*(无需修改|不需要修改|没有问题|通过)")


def run_flow(t, prompt, images, files):
    f = t["flow"]
    set_status(t, "running")
    ok_all = True
    before = checkpoint_begin(t) if f["type"] == "pipeline" else ""
    n = lambda a: AGENT_NAMES.get(a, a)
    try:
        if f["type"] == "group":
            ok_all = run_group(t, prompt, images, files)
        elif f["type"] == "pipeline":
            r = f["roles"]
            inst = installed_agents()
            W, R, T = r["writer"], r["reviewer"], r.get("tester")
            if W == "auto":
                W = richest(inst)
            if R == "auto":
                R = richest(inst, (W,))
            ok, wrote, W = run_step(t, W, prompt, "work", f["mode"], "① {who} · 写代码", images=images, files=files)
            ok_all &= ok
            if t.get("_stop") or not ok:
                return
            if R:
                if R == W:
                    R = next((a for a in inst if a != W and not is_exhausted(a)), W)
                ok, review, R = run_step(t, R, lambda ag, resumed: (
                    ("" if resumed else "你是这个项目的代码审查员。") +
                    "请只看这次的改动来审查（先运行 git diff；不是 git 仓库就只读这次改到的文件），不要通读整个项目，不要修改任何文件。"
                    "只列真正的问题（bug、遗漏、安全隐患），按严重程度排序，每条一两句话，不要客套和复述。\n"
                    "最后单独一行写结论，二选一：「结论：无需修改」或「结论：需要修改」。\n\n需求：%s\n\n写代码的同事的说明（节选）：\n%s"
                    % (prompt, wrote[:1500] or "（没有说明）")), "work", "plan", "② {who} · 审查")
                ok_all &= ok
                if t.get("_stop"):
                    return
                if review.strip() and not NO_FIX.search(review):
                    ok, fixed, _ = run_step(t, W, "下面是另一位同事的审查意见。合理的直接改，不合理的一句话说明理由。最后用几句话总结改了什么。\n\n"
                                            + review[:6000], "work", f["mode"], "③ {who} · 按审查意见修改")
                    ok_all &= ok
                    if t.get("_stop"):
                        return
                elif review.strip():
                    emit(t, {"kind": "info", "text": "审查结论：无需修改，跳过修改这一步（省额度）"})
            if T:
                ok, _, _ = run_step(t, T, "请为下面这个需求写少量关键测试或检查脚本，运行并简要报告结果；发现明显问题可以直接修，并说明改了什么。\n\n需求：" + prompt,
                                    "work", "edits", "④ {who} · 写测试并运行")
                ok_all &= ok
        else:
            agents, tr = f["agents"], f.setdefault("transcript", [])
            seen = f.setdefault("seen", {})          # 每个助手在 transcript 里看到第几条了
            names = "、".join(n(a) for a in agents)
            limit = int(f.get("limit") or 150)
            tr.append(("用户", prompt))
            first = True

            def speak_prompt(a):
                def make(ag, resumed):
                    start = seen.get(ag, 0) if resumed else 0
                    new = "\n\n".join(f"【{w}】{x}" for w, x in tr[start:])[-12000:]
                    if resumed:
                        return "（圆桌讨论继续）新的发言：\n%s\n\n轮到你（%s）了：只说新的观点或反驳，不要重复自己和别人说过的，%d 字以内。" % (new, n(ag), limit)
                    return ("我们在开一个圆桌讨论，参与者：%s，用户是主持人。\n\n到目前为止的讨论：\n%s\n\n"
                            "现在轮到你（%s）发言：给出你的观点，可以赞同、补充或反驳别人，具体一些，%d 字以内。不要替别人发言。"
                            % (names, new, n(ag), limit))
                return make

            for rnd in range(f["rounds"]):
                for a in agents:
                    if t.get("_stop"):
                        return
                    if CFG.get("auto_failover", True) and is_exhausted(a) and any(not is_exhausted(x) for x in agents if x != a):
                        if rnd == 0:
                            emit(t, {"kind": "info", "text": "%s 额度用完了（%s 恢复），这次讨论先不叫它" % (n(a), fmt_until(exhausted_until(a)))})
                        continue
                    ok, said, used = run_step(t, a, speak_prompt(a), "chat", "plan", f"第 {rnd + 1} 轮 · {{who}}",
                                              images=images if first else (), files=files if first else (), substitute=False)
                    if not ok and is_exhausted(a):
                        continue
                    ok_all &= ok
                    if said:
                        tr.append((n(used), said))
                    seen[used] = len(tr)
                    first = False
            if t.get("_stop"):
                return
            summ = f.get("summarizer") or "auto"
            if summ == "auto" or summ not in agents:
                summ = richest(agents)

            def summ_prompt(ag, resumed):
                start = seen.get(ag, 0) if resumed else 0
                new = "\n\n".join(f"【{w}】{x}" for w, x in tr[start:])[-12000:]
                head = ("讨论到此结束。你没看到的最后几条发言：\n%s\n\n" % new) if (resumed and new) else \
                       ("" if resumed else "下面是一场圆桌讨论的记录：\n%s\n\n" % new)
                return head + "请你当记录员写总结：共识、主要分歧、给用户的最终建议。简洁，分点，300 字以内。"
            ok, _, used = run_step(t, summ, summ_prompt, "chat", "plan", "总结 · {who}")
            seen[used] = len(tr)
            ok_all &= ok
            mark_dirty(t)
    except Exception:
        log("联动出错", traceback.format_exc())
        emit(t, {"kind": "error", "text": "联动过程出错了，详见日志"})
        ok_all = False
    finally:
        checkpoint_end(t, before)
        if t.get("_stop"):
            emit(t, {"kind": "info", "text": "已停止。"})
            set_status(t, "stopped")
        else:
            set_status(t, "done" if ok_all else "error")
            notify_async(("" if ok_all else "出错：") + {"pipeline": "接力完成", "group": "群聊有新回复"}.get(f["type"], "圆桌讨论结束"),
                         t["title"] + ("\n" + last_text(t) if f["type"] == "group" and last_text(t) else ""), t["id"])


# ---------------------------------------------------------------- 群聊：几个助手在同一个对话里，@ 谁谁回答

MENTION_NAMES = {"claude": "claude", "克劳德": "claude", "codex": "codex", "gpt": "codex", "chatgpt": "codex",
                 "gemini": "agy", "agy": "agy", "antigravity": "agy", "双子": "agy"}
MENTION_ALL = ("所有人", "大家", "all", "everyone", "全体")
MENTION_RE = re.compile(r"@\s*([A-Za-z一-鿿]+)")


def parse_mentions(text, members, exclude=()):
    out, everyone = [], False
    for m in MENTION_RE.finditer(text or ""):
        w = m.group(1).lower()
        if any(w.startswith(x) for x in MENTION_ALL):
            everyone = True
            continue
        for k, a in MENTION_NAMES.items():
            if w.startswith(k) and a in members and a not in exclude and a not in out:
                out.append(a)
                break
    return out, everyone


def group_history(t, agent, upto=None, limit=16000):
    """给 agent 看它没看过的群消息（它从没发过言就给全部）。"""
    f = t["flow"]
    start = f["seen"].get(agent, 0) if (t.get("sessions") or {}).get(agent) else 0
    lines = []
    with LOCK:
        evs = t["events"][start:upto]
    for ev in evs:
        if ev.get("hidden") or ev.get("sub"):
            continue
        if ev.get("kind") == "user":
            lines.append("【我】" + str(ev.get("text") or ""))
        elif ev.get("kind") == "text":
            lines.append("【%s】%s" % (AGENT_NAMES.get(ev.get("agent"), "?"), MEMORY_MARK.sub("", str(ev.get("text") or "")).strip()))
    out = "\n\n".join(lines)
    return ("…（更早的省略）\n" + out[-limit:]) if len(out) > limit else out


def group_prompt(t, agent, resumed, ask=""):
    f = t["flow"]
    names = "、".join(AGENT_NAMES[a] for a in f["agents"])
    others = "、".join("@" + AGENT_NAMES[a] for a in f["agents"] if a != agent)
    hist = group_history(t, agent)
    rules = ("你是群里的 %s。只代表你自己发言，不要替别人回答，也不要复述别人说过的话；回答简洁具体。"
             % AGENT_NAMES[agent])
    if others:
        rules += "需要别的成员帮忙时（比如检查、测试、补充），在回复最后单独一行写 @名字 和具体请求，一次最多点一个人；不需要就别 @。可以 @ 的成员：%s。" % others
    if t.get("kind") == "work":
        rules += "这是一个项目文件夹，需要时可以直接查看和修改文件。"
    if resumed:
        return "（群聊新消息）\n%s\n\n%s%s" % (hist, ("现在轮到你：" + ask + "\n") if ask else "", "（规则同前：" + rules + "）")
    return ("我们在一个群聊里，成员有：我（用户）、%s。\n%s\n\n到目前为止的群消息：\n%s\n\n%s请你回复。"
            % (names, rules, hist, ("现在轮到你：" + ask + "\n") if ask else ""))


def run_group(t, prompt, images, files):
    f = t["flow"]
    members = [a for a in f["agents"] if a in installed_agents()]
    named, everyone = parse_mentions(prompt, members)
    if everyone:   # @所有人：额度用完的直接跳过，不找人顶替（免得同一个人说两遍）
        skip = [a for a in members if is_exhausted(a)] if CFG.get("auto_failover", True) else []
        if skip and len(skip) < len(members):
            emit(t, {"kind": "info", "text": "额度用完了，这次跳过：" + "、".join(AGENT_NAMES[a] for a in skip)})
        queue = [(a, "") for a in members if a not in skip] or [(a, "") for a in members]
    elif named:
        queue = [(a, "") for a in named]
    else:
        avail = [a for a in members if not is_exhausted(a)] or members
        last = next((ev.get("agent") for ev in reversed(t["events"]) if ev.get("kind") == "text" and ev.get("agent") in avail), None)
        queue = [(last or richest(avail), "")]      # 没 @ 人：接着刚才说话的那位（没有就选额度最多的）
    hops, ok_all, first = 0, True, True
    while queue:
        if t.get("_stop"):
            break
        agent, ask = queue.pop(0)
        if CFG.get("auto_failover", True) and is_exhausted(agent):
            alt = next((a for a in members if not is_exhausted(a) and a != agent), None)
            emit(t, {"kind": "info", "text": "%s 额度用完了（%s 恢复）%s" % (
                AGENT_NAMES[agent], fmt_until(exhausted_until(agent)), "，这次由 %s 回答" % AGENT_NAMES[alt] if alt else "")})
            if not alt:
                ok_all = False
                break
            agent = alt
        ok, said, used = run_step(t, agent, lambda ag, resumed, _ask=ask: group_prompt(t, ag, resumed, _ask),
                                  f["base_kind"], f.get("mode", "plan"), "{who}",
                                  images=images if first else (), files=files if first else (), substitute=not everyone)
        first = False
        ok_all &= ok
        with LOCK:
            f["seen"][used] = len(t["events"])
        if not ok or not said:
            continue
        nxt, _ = parse_mentions(said, members, exclude=(used,))
        if nxt and hops < f.get("max_hops", 3):
            hops += 1
            tail = said[said.rfind("@"):][:300]
            for a in nxt[:1]:
                if a not in [q[0] for q in queue]:
                    queue.append((a, "%s 找你：%s" % (AGENT_NAMES[used], tail)))
        elif nxt:
            emit(t, {"kind": "info", "text": "助手之间已经连续交接 %d 次，先停下来等你发话" % hops})
    mark_dirty(t)
    return ok_all


def search_tasks(q, limit=60):
    q = (q or "").strip().lower()
    if not q:
        return []
    res = []
    with LOCK:
        tasks = sorted(TASKS.values(), key=lambda x: -x["updated"])
        for t in tasks:
            hit_title = q in (t.get("title") or "").lower()
            for ev in t["events"]:
                if ev.get("kind") not in ("user", "text") or ev.get("hidden") or ev.get("sub"):
                    continue
                txt = str(ev.get("text") or "")
                pos = txt.lower().find(q)
                if pos < 0:
                    continue
                a, b = max(0, pos - 30), min(len(txt), pos + len(q) + 50)
                snip = ("…" if a else "") + " ".join(txt[a:b].split()) + ("…" if b < len(txt) else "")
                res.append({"task": t["id"], "title": t["title"], "agent": t["agent"], "kind": t.get("kind"),
                            "project": t.get("project"), "i": ev.get("i"), "who": "我" if ev["kind"] == "user" else AGENT_NAMES.get(t["agent"], ""),
                            "snippet": snip, "updated": t["updated"]})
                if len(res) >= limit:
                    return res
            if hit_title and not any(r["task"] == t["id"] for r in res):
                res.append({"task": t["id"], "title": t["title"], "agent": t["agent"], "kind": t.get("kind"), "project": t.get("project"),
                            "i": None, "who": "", "snippet": "", "updated": t["updated"]})
    return res[:limit]


def edit_message(t, i, prompt, images, files):
    if t.get("flow"):
        raise ValueError("联动对话暂时不支持编辑，直接发新消息就行")
    with LOCK:
        if t["status"] in ("running", "waiting", "starting"):
            raise ValueError("还在回复中，先停止再编辑")
        users = [ev["i"] for ev in t["events"] if ev.get("kind") == "user" and not ev.get("hidden")]
        if i not in users:
            raise ValueError("找不到这条消息")
        last = i == users[-1]
        evs = list(t["events"])
    if last:
        for ev in evs:
            if ev["i"] >= i and not ev.get("hidden"):
                emit(t, {**ev, "hidden": True})
        note = "（我修改了上一条消息。请忽略你对旧消息的回答，按下面这条新消息重新回答。）\n\n"
        start_turn(t, note + prompt, None, images, files, shown=prompt)
        return {"task": public_task(t), "forked": False}
    lines = []
    for ev in evs:
        if ev["i"] >= i:
            break
        if ev.get("hidden") or ev.get("sub"):
            continue
        if ev.get("kind") == "user":
            lines.append("我：" + str(ev.get("text") or ""))
        elif ev.get("kind") == "text":
            lines.append(AGENT_NAMES.get(t["agent"], "你") + "：" + str(ev.get("text") or ""))
    hist = "\n\n".join(lines)
    if len(hist) > 30000:
        hist = "…（更早的省略）\n" + hist[-30000:]
    full = ("下面是我们之前一段对话的记录（这是从那段对话分出来的新分支），请接着这个上下文继续：\n<之前的对话>\n" + hist +
            "\n</之前的对话>\n\n" + prompt) if hist else prompt
    nt = new_task(t["agent"], t.get("model", ""), t.get("effort", ""), t.get("project", ""), t["cwd"], t["mode"], prompt, t.get("kind", "work"))
    nt["title"] = (t["title"][:50] + "（分支）")
    start_turn(nt, full, None, images, files, shown=prompt)
    return {"task": public_task(nt), "forked": True}


def kill_tree(proc):
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=20)
        else:
            os.killpg(proc.pid, signal.SIGTERM)
    except Exception as e:
        log("停止进程出错", e)
        try:
            proc.kill()
        except Exception:
            pass


def stop_task(t):
    with LOCK:
        t["_stop"] = True
        proc = PROCS.get(t["id"])
    deny_pending_for(t["id"], "任务被停止")
    if proc:
        kill_tree(proc)
    elif t["status"] in ("starting",):
        set_status(t, "stopped")


# ---------------------------------------------------------------- 手机批准


def deny_pending_for(task_id, why):
    with LOCK:
        items = [(rid, a) for rid, a in APPROVALS.items() if a["task"] == task_id and a["decision"] is None]
    for rid, a in items:
        a["decision"] = {"behavior": "deny", "message": why}
        a["event"].set()


def request_approval(task_id, payload):
    t = TASKS.get(task_id)
    if not t or t.get("_stop"):
        return {"behavior": "deny", "message": "任务不存在或已停止"}
    tool = payload.get("tool_name") or "?"
    inp = payload.get("tool_input") or {}
    if tool in t.get("always_allow", []):
        return {"behavior": "allow"}
    rid = uuid.uuid4().hex[:10]
    ref = "ap-" + rid
    a = {"task": task_id, "event": threading.Event(), "decision": None, "ref": ref, "tool": tool}
    with LOCK:
        APPROVALS[rid] = a
        t["pending"] = t.get("pending", 0) + 1
    emit(t, {"kind": "approval", "ref": ref, "req": rid, "tool": tool,
             "summary": summarize_tool(tool, inp), "input": trunc(inp, 3000), "status": "pending"})
    set_status(t, "waiting")
    notify_async("Claude 等你批准", t["title"] + "\n" + summarize_tool(tool, inp)[:100], t["id"])
    ok = a["event"].wait(float(CFG.get("approval_timeout_sec", 580)))
    dec = a["decision"] if ok and a["decision"] else {"behavior": "deny", "message": "手机上一直没人批准，已超时拒绝"}
    with LOCK:
        APPROVALS.pop(rid, None)
        t["pending"] = max(0, t.get("pending", 1) - 1)
        still = t["pending"]
    label = {"allow": "allowed", "deny": "denied"}.get(dec["behavior"], "denied")
    if not ok:
        label = "timeout"
    emit(t, {"kind": "approval", "ref": ref, "status": label})
    if t["id"] in PROCS and not t.get("_stop"):
        set_status(t, "waiting" if still else "running")
    return dec


def answer_approval(t, rid, allow, always=False):
    with LOCK:
        a = APPROVALS.get(rid)
        if not a or a["task"] != t["id"] or a["decision"] is not None:
            return False
        if allow and always and a["tool"] not in t.setdefault("always_allow", []):
            t["always_allow"].append(a["tool"])
        a["decision"] = {"behavior": "allow"} if allow else {"behavior": "deny", "message": "用户在手机上拒绝了这个操作"}
    a["event"].set()
    if allow and always:
        with LOCK:
            others = [(r, x) for r, x in APPROVALS.items()
                      if x["task"] == t["id"] and x["tool"] == a["tool"] and x["decision"] is None]
        for r, x in others:
            x["decision"] = {"behavior": "allow"}
            x["event"].set()
    return True


# ---------------------------------------------------------------- HTTP

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.png": ("icon.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
}


# ================================================================ v3.2：Siri / 分享 / 改动快照 / 定时任务 / 导出

VOICE_HINT = "（这是语音对话，回答会被朗读出来：请用口语、简短地回答，一般不超过 120 字；不要用 Markdown、表格、代码块、链接和表情。要快：能直接回答就直接回答，不要先说“我看看”之类的过渡话，除非确实需要，不要联网搜索、不要运行命令。）\n\n"


def speech_text(s, limit=700):
    s = str(s or "")
    s = MEMORY_MARK.sub("", s)
    s = re.sub(r"```[\s\S]*?```", "（代码略）", s)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"https?://\S+", "（链接）", s)
    s = re.sub(r"^\s*[-*+]\s+", "", s, flags=re.M)
    s = re.sub(r"^\s*#+\s*", "", s, flags=re.M)
    s = re.sub(r"[*_`>|#~]", "", s)
    s = re.sub(r"\n{2,}", "\n", s).strip()
    return s if len(s) <= limit else s[:limit] + "……后面还有，完整内容在 AgentHub 里。"


def full_last_text(t):
    with LOCK:
        out = []
        for ev in reversed(t["events"]):
            if ev.get("kind") == "user" and not ev.get("hidden"):
                break
            if ev.get("kind") == "text" and not ev.get("sub") and not ev.get("hidden"):
                out.append(str(ev.get("text") or ""))
    return "\n".join(reversed(out))


SIRI_EFFORT = "low"  # Siri 要快：最低思考强度


def final_text(t):
    with LOCK:
        for ev in reversed(t["events"]):
            if ev.get("kind") == "user" and not ev.get("hidden"):
                break
            if ev.get("kind") == "text" and not ev.get("sub") and not ev.get("hidden") and str(ev.get("text") or "").strip():
                return str(ev.get("text"))
    return ""


def pick_agent_name(v, default):
    v = (v or "").strip().lower()
    a = {"claude": "claude", "codex": "codex", "gpt": "codex", "chatgpt": "codex", "gemini": "agy", "agy": "agy",
         "antigravity": "agy"}.get(v, default)
    return a if a in installed_agents() else (installed_agents() or [default])[0]


def wait_task(t, seconds):
    end = time.time() + seconds
    time.sleep(0.3)
    while time.time() < end:
        if t["status"] not in ("running", "starting", "waiting"):
            return True
        time.sleep(0.4)
    return False


def siri_ask(body):
    text = str(body.get("text") or body.get("prompt") or "").strip()
    if not text:
        return {"speech": "我没听清，再说一次吧。", "done": True}
    agent = pick_agent_name(body.get("agent"), CFG.get("siri_agent") or "codex")
    wait = max(5, min(55, int(body.get("wait") or 20)))
    tid = CFG.get("siri_task") or ""
    t = TASKS.get(tid)
    fresh = bool(body.get("new")) or not t or t.get("flow") or (time.time() - t.get("updated", 0) > 30 * 60) \
        or t["status"] in ("running", "starting", "waiting")
    if fresh:
        t = new_task(agent, "", SIRI_EFFORT, "聊天", chat_dir(), "plan", text, "chat")
        t["title"] = "Siri：" + t["title"]
        t["voice"] = True
        CFG["siri_task"] = t["id"]
        save_config()
    elif agent != t["agent"]:
        switch_in_place(t, agent)
    t["effort"] = SIRI_EFFORT
    t["force_notify"] = True
    start_turn(t, VOICE_HINT + text, None, (), (), shown=text)
    done = wait_task(t, wait)
    if not done:
        return {"speech": "%s还在处理，好了会推送给你。" % AGENT_NAMES[t["agent"]], "done": False, "task": t["id"]}
    ans = speech_text(final_text(t) or full_last_text(t))
    if t["status"] != "done" and not ans:
        return {"speech": "出错了，打开 AgentHub 看看吧。", "done": True, "task": t["id"]}
    return {"speech": ans or "好了。", "done": True, "task": t["id"], "agent": t["agent"]}


def share_in(body):
    import base64
    text = str(body.get("text") or "").strip()
    url = str(body.get("url") or "").strip()
    note = str(body.get("note") or "").strip()
    images, files = [], []
    for it in (body.get("images") or [])[:6]:
        try:
            images.append(save_upload("share.jpg", it, "image"))
        except Exception as e:
            log("分享图片保存失败", e)
    for it in (body.get("files") or [])[:4]:
        try:
            files.append({"id": save_upload(it.get("name") or "file.txt", it.get("data") or "", "file"), "name": it.get("name") or "file"})
        except Exception as e:
            log("分享文件保存失败", e)
    if url and url in text:
        text = text.replace(url, "").strip()
    parts = [note or ("帮我看看这个" + ("链接" if url and not text else "") + "。")]
    if url:
        parts.append("链接：" + url)
    if text:
        parts.append("内容：\n" + text[:20000])
    prompt = "\n\n".join(parts)
    agent = pick_agent_name(body.get("agent"), CFG.get("siri_agent") or "codex")
    t = new_task(agent, "", "", "聊天", chat_dir(), "plan", note or (url or text or "分享的内容")[:60], "chat")
    t["title"] = "分享：" + t["title"]
    t["force_notify"] = True
    start_turn(t, prompt, None, images, files)
    if body.get("wait"):
        if wait_task(t, max(5, min(55, int(body.get("wait"))))):
            return {"speech": speech_text(full_last_text(t)), "done": True, "task": t["id"]}
    return {"speech": "已经发给 %s，好了会推送给你。" % AGENT_NAMES[agent], "done": False, "task": t["id"]}


# ---------------------------------------------------------------- 改动快照（不影响项目自己的 git）

GIT_EXCLUDE = """node_modules/
.venv/
venv/
__pycache__/
.next/
.nuxt/
dist/
build/
.cache/
*.zip
*.7z
*.rar
*.mp4
*.mov
*.mkv
*.iso
*.exe
*.dll
*.pyc
.DS_Store
"""


def git_exe():
    g = shutil.which("git")
    if not g and IS_WIN:
        for c in (r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files\Git\bin\git.exe",
                  os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\cmd\git.exe")):
            if os.path.isfile(c):
                return c
    return g


def run_git(args, cwd, gitdir=None, timeout=120, env_extra=None):
    g = git_exe()
    if not g:
        return 127, "电脑上没装 git"
    cmd = [g, "-c", "core.quotepath=false", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false"]
    if gitdir:
        cmd += ["--git-dir=" + gitdir, "--work-tree=" + cwd]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C.UTF-8")
    env.update(env_extra or {})
    try:
        p = subprocess.run(cmd + args, cwd=cwd, capture_output=True, timeout=timeout, env=env, **popen_kwargs())
        return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "git 超时"
    except Exception as e:
        return 1, str(e)


def cp_dir(cwd):
    h = hashlib.sha1(os.path.normcase(os.path.abspath(cwd)).encode("utf-8")).hexdigest()[:14]
    return os.path.join(CFG["projects_root"], ".checkpoints", h + ".git")  # 放在项目盘（E:），不占 C 盘


_cp_lock = threading.Lock()


def cp_snapshot(cwd, msg):
    """把项目文件夹现在的样子存一个快照，返回快照 id；失败返回空。"""
    if not CFG.get("checkpoints", True) or not os.path.isdir(cwd):
        return ""
    gd = cp_dir(cwd)
    with _cp_lock:
        if not os.path.isdir(gd):
            os.makedirs(os.path.dirname(gd), exist_ok=True)
            rc, out = run_git(["init", "--bare", "-q", gd], cwd)
            if rc:
                log("快照初始化失败", out)
                return ""
            os.makedirs(os.path.join(gd, "info"), exist_ok=True)
            with open(os.path.join(gd, "info", "exclude"), "w", encoding="utf-8") as f:
                f.write(GIT_EXCLUDE)
        rc, out = run_git(["add", "-A", "."], cwd, gd, timeout=180)
        if rc:
            log("快照 add 失败", trunc(out, 500))
            return ""
        rc, out = run_git(["-c", "user.name=AgentHub", "-c", "user.email=agenthub@local", "commit", "-q", "--allow-empty",
                           "--no-verify", "-m", msg[:200]], cwd, gd)
        if rc:
            log("快照 commit 失败", trunc(out, 500))
            return ""
        rc, out = run_git(["rev-parse", "HEAD"], cwd, gd)
        return out.strip() if rc == 0 else ""


def cp_changes(cwd, a, b):
    gd = cp_dir(cwd)
    rc, ns = run_git(["diff", "--name-status", "-M", a, b], cwd, gd)
    rc2, num = run_git(["diff", "--numstat", "-M", a, b], cwd, gd)
    if rc or rc2:
        return []
    stats = {}
    for line in num.splitlines():
        p = line.split("\t")
        if len(p) >= 3:
            stats[p[-1]] = (p[0], p[1])
    files = []
    for line in ns.splitlines():
        p = line.split("\t")
        if len(p) < 2:
            continue
        st = p[0][:1]
        path = p[-1]
        add, dele = stats.get(path, ("0", "0"))
        if "=>" in path:
            pass
        f = {"path": path, "st": st, "add": int(add) if add.isdigit() else 0, "del": int(dele) if dele.isdigit() else 0,
             "bin": add == "-"}
        if st == "R" and len(p) >= 3:
            f["old"] = p[1]
        files.append(f)
    return files[:400]


def checkpoint_begin(t):
    if t.get("kind") != "work" or not CFG.get("checkpoints", True):
        return ""
    try:
        return cp_snapshot(t["cwd"], "before " + t["id"])
    except Exception:
        log("快照出错", traceback.format_exc())
        return ""


def checkpoint_end(t, before):
    if not before:
        return
    try:
        after = cp_snapshot(t["cwd"], "after " + t["id"])
        if not after or after == before:
            return
        files = cp_changes(t["cwd"], before, after)
        if files:
            emit(t, {"kind": "changes", "files": files, "a": before, "b": after, "ref": "chg-" + after[:12]})
    except Exception:
        log("快照出错", traceback.format_exc())


HEX40 = re.compile(r"[0-9a-f]{40}")


def task_diff(t, a, b, path=""):
    if not (HEX40.fullmatch(a or "") and HEX40.fullmatch(b or "")):
        raise ValueError("快照编号不对")
    args = ["diff", "-M", "--no-color", "-U3", a, b]
    if path:
        args += ["--", path]
    rc, out = run_git(args, t["cwd"], cp_dir(t["cwd"]))
    if rc:
        raise ValueError("读取改动失败：" + trunc(out, 300))
    return out if len(out) < 400_000 else out[:400_000] + "\n…（太长了，后面省略）"


def safe_in(root, rel):
    p = os.path.abspath(os.path.join(root, rel))
    r = os.path.abspath(root)
    if not (p == r or p.startswith(r + os.sep)):
        raise ValueError("路径不对")
    return p


def task_undo(t, i):
    with LOCK:
        if t["status"] in ("running", "waiting", "starting"):
            raise ValueError("还在运行，先停止再撤销")
        ev = next((e for e in t["events"] if e.get("i") == i and e.get("kind") == "changes"), None)
    if not ev:
        raise ValueError("找不到这一轮的改动")
    if ev.get("undone"):
        raise ValueError("已经撤销过了")
    cwd, gd, a = t["cwd"], cp_dir(t["cwd"]), ev["a"]
    errors = []
    for f in ev["files"]:
        try:
            if f["st"] == "A":
                p = safe_in(cwd, f["path"])
                if os.path.isfile(p):
                    os.remove(p)
            elif f["st"] == "R":
                p = safe_in(cwd, f["path"])
                if os.path.isfile(p):
                    os.remove(p)
                rc, out = run_git(["checkout", a, "--", f["old"]], cwd, gd)
                if rc:
                    errors.append(f["old"])
            else:
                rc, out = run_git(["checkout", a, "--", f["path"]], cwd, gd)
                if rc:
                    errors.append(f["path"])
        except Exception as e:
            errors.append(f["path"] + "（" + str(e) + "）")
    # 删掉因为新增文件而留下的空文件夹
    for f in ev["files"]:
        if f["st"] in ("A", "R"):
            d = os.path.dirname(safe_in(cwd, f["path"]))
            while d and os.path.abspath(d) != os.path.abspath(cwd):
                try:
                    os.rmdir(d)
                except OSError:
                    break
                d = os.path.dirname(d)
    cp_snapshot(cwd, "undo " + t["id"])
    emit(t, {"ref": ev.get("ref") or ("chg-" + ev["b"][:12]), "kind": "changes", "undone": True})
    emit(t, {"kind": "info", "text": "已撤销这一轮的改动" + ("（有几个文件没能还原：" + "、".join(errors[:5]) + "）" if errors else "") +
             "。AI 还记得它做过这些改动，接着聊时可以告诉它“刚才的改动我撤销了”。"})
    return {"ok": True, "errors": errors}


def git_status(t):
    cwd = t["cwd"]
    if t.get("kind") != "work":
        raise ValueError("聊天对话没有项目文件夹")
    repo = os.path.isdir(os.path.join(cwd, ".git"))
    res = {"repo": repo, "git": bool(git_exe())}
    if not res["git"]:
        return res
    if repo:
        rc, out = run_git(["status", "--porcelain"], cwd)
        res["changes"] = [l for l in out.splitlines() if l.strip()][:200] if rc == 0 else []
        rc, br = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd)
        res["branch"] = br.strip() if rc == 0 else ""
        rc, rem = run_git(["remote"], cwd)
        res["remote"] = bool(rem.strip()) if rc == 0 else False
    with LOCK:
        users = [str(e.get("text") or "") for e in t["events"] if e.get("kind") == "user" and not e.get("hidden")]
    first = " ".join((users[-1] if users else t["title"]).split())
    res["suggest"] = first[:72]
    return res


def git_commit(t, message, push=False):
    cwd = t["cwd"]
    if t.get("kind") != "work":
        raise ValueError("聊天对话没有项目文件夹")
    message = (message or "").strip() or ("AgentHub: " + t["title"][:60])
    log_out = []
    if not os.path.isdir(os.path.join(cwd, ".git")):
        rc, out = run_git(["init", "-q"], cwd)
        log_out.append("新建了 git 仓库")
        if rc:
            raise ValueError("git init 失败：" + trunc(out, 300))
    rc, out = run_git(["add", "-A"], cwd, timeout=180)
    if rc:
        raise ValueError("git add 失败：" + trunc(out, 500))
    ident = []
    rc, who = run_git(["config", "user.email"], cwd)
    if rc or not who.strip():
        ident = ["-c", "user.name=AgentHub", "-c", "user.email=agenthub@local"]
    rc, out = run_git(ident + ["commit", "-q", "-m", message], cwd)
    if rc:
        if "nothing to commit" in out or "nothing added" in out:
            raise ValueError("没有需要提交的改动")
        raise ValueError("提交失败：" + trunc(out, 500))
    log_out.append("已提交：" + message)
    if push:
        rc, out = run_git(["push"], cwd, timeout=180)
        log_out.append(("已推送到远程" if rc == 0 else "推送失败：" + trunc(out, 400)))
    emit(t, {"kind": "info", "text": "；".join(log_out)})
    return {"ok": True, "text": "；".join(log_out)}


# ---------------------------------------------------------------- 定时任务

WEEK = "一二三四五六日"


def sched_next(s, after):
    import datetime
    w = s.get("when") or {}
    typ = w.get("type") or "daily"
    if typ == "once":
        try:
            ts = datetime.datetime.strptime(w.get("at", ""), "%Y-%m-%dT%H:%M").timestamp()
        except Exception:
            return 0
        return ts if ts > after else 0
    if typ == "hourly":
        every = max(1, int(w.get("every") or 1)) * 3600
        base = s.get("created") or after
        n = int((after - base) // every) + 1
        return base + n * every
    try:
        hh, mm = [int(x) for x in (w.get("time") or "08:00").split(":")[:2]]
    except Exception:
        hh, mm = 8, 0
    days = w.get("days")
    if typ == "daily" or not days:
        days = list(range(7))
    elif typ == "weekdays":
        days = [0, 1, 2, 3, 4]
    d0 = datetime.datetime.fromtimestamp(after)
    for k in range(0, 9):
        d = (d0 + datetime.timedelta(days=k)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        if d.timestamp() > after and d.weekday() in days:
            return d.timestamp()
    return 0


def sched_desc(s):
    w = s.get("when") or {}
    typ = w.get("type") or "daily"
    if typ == "once":
        return "只一次：" + (w.get("at") or "").replace("T", " ")
    if typ == "hourly":
        return "每 %s 小时" % (w.get("every") or 1)
    if typ == "weekdays":
        return "工作日 " + (w.get("time") or "08:00")
    if typ == "weekly":
        return "每周" + "、".join(WEEK[d] for d in sorted(w.get("days") or [])) + " " + (w.get("time") or "08:00")
    return "每天 " + (w.get("time") or "08:00")


def sched_list():
    out = []
    for s in CFG.get("schedules") or []:
        d = dict(s)
        d["desc"] = sched_desc(s)
        t = TASKS.get(s.get("task") or "")
        d["task_title"] = t["title"] if t else ""
        out.append(d)
    return out


def sched_save(item):
    item = dict(item or {})
    prompt = str(item.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("要让它做什么？内容不能为空")
    w = item.get("when") or {}
    typ = w.get("type") if w.get("type") in ("daily", "weekdays", "weekly", "once", "hourly") else "daily"
    when = {"type": typ}
    if typ in ("daily", "weekdays", "weekly"):
        if not re.fullmatch(r"\d{1,2}:\d{2}", str(w.get("time") or "")):
            raise ValueError("时间格式不对，比如 08:30")
        when["time"] = w["time"]
    if typ == "weekly":
        when["days"] = sorted({int(d) for d in (w.get("days") or []) if str(d).isdigit() and 0 <= int(d) <= 6})
        if not when["days"]:
            raise ValueError("选一下每周哪几天")
    if typ == "once":
        when["at"] = str(w.get("at") or "")[:16]
    if typ == "hourly":
        when["every"] = max(1, min(24, int(w.get("every") or 1)))
    kind = "work" if item.get("kind") == "work" else "chat"
    if kind == "work" and not resolve_project(item.get("project") or ""):
        raise ValueError("找不到这个项目：" + str(item.get("project") or ""))
    agent = item.get("agent") if item.get("agent") in ("claude", "codex", "agy") else "codex"
    lst = CFG.setdefault("schedules", [])
    old = next((s for s in lst if s.get("id") == item.get("id")), None)
    s = old or {"id": "s" + uuid.uuid4().hex[:8], "created": time.time(), "last": 0, "task": ""}
    s.update({"name": (str(item.get("name") or "").strip() or prompt[:20])[:40], "prompt": prompt[:20000], "when": when,
              "agent": agent, "kind": kind, "project": item.get("project") or "" if kind == "work" else "",
              "mode": item.get("mode") if item.get("mode") in ("plan", "edits", "full") else "edits",
              "reuse": bool(item.get("reuse")), "enabled": item.get("enabled", True) is not False})
    s["next"] = sched_next(s, time.time())
    if when["type"] == "once" and not s["next"]:
        raise ValueError("这个时间已经过了")
    if not old:
        lst.append(s)
    save_config()
    return s


def sched_run(s, manual=False):
    prompt = s["prompt"]
    t = TASKS.get(s.get("task") or "") if s.get("reuse") else None
    if t and t["status"] in ("running", "starting", "waiting"):
        log("定时任务上一轮还没结束，跳过", s["name"])
        return t
    if not t:
        if s["kind"] == "work":
            cwd = resolve_project(s["project"])
            if not cwd:
                raise ValueError("找不到项目：" + s["project"])
            t = new_task(s["agent"], "", "", s["project"], cwd, s["mode"], prompt, "work")
        else:
            t = new_task(s["agent"], "", "", "聊天", chat_dir(), "plan", prompt, "chat")
        t["title"] = "定时：" + s["name"]
    t["force_notify"] = True
    t["schedule"] = s["id"]
    s["task"] = t["id"]
    s["last"] = time.time()
    save_config()
    start_turn(t, prompt, None, (), (), shown=("定时任务「%s」：" % s["name"]) + prompt)
    return t


def scheduler_loop():
    # 开机时：错过不超过 3 小时的补跑一次，更早的直接跳到下一次
    now = time.time()
    for s in CFG.get("schedules") or []:
        if s.get("enabled", True) and s.get("next") and s["next"] < now - 3 * 3600:
            s["next"] = sched_next(s, now)
    save_config()
    while True:
        time.sleep(20)
        now = time.time()
        changed = False
        for s in list(CFG.get("schedules") or []):
            if not s.get("enabled", True) or not s.get("next") or s["next"] > now:
                continue
            try:
                log("定时任务开始", s["name"])
                sched_run(s)
            except Exception as e:
                log("定时任务失败", s.get("name"), e)
                notify_async("定时任务没能运行", s.get("name", "") + "：" + str(e), force=True)
            s["next"] = sched_next(s, now + 1)
            if (s.get("when") or {}).get("type") == "once":
                s["enabled"] = False
            changed = True
        if changed:
            save_config()
            broadcast({"type": "schedules"})


# ---------------------------------------------------------------- 导出

def export_markdown(t):
    lines = ["# " + t["title"], "",
             "> %s · %s · %s" % (AGENT_NAMES.get(t["agent"], "联动") if not t.get("flow") else "联动",
                                 t.get("project") or "", time.strftime("%Y-%m-%d %H:%M", time.localtime(t["created"]))), ""]
    with LOCK:
        evs = list(t["events"])
    for ev in evs:
        if ev.get("hidden") or ev.get("sub"):
            continue
        k = ev.get("kind")
        if k == "user":
            lines += ["## 我", "", str(ev.get("text") or ""), ""]
        elif k == "text":
            who = AGENT_NAMES.get(ev.get("agent") or t.get("agent0") or t["agent"], "AI")
            lines += ["## " + who, "", MEMORY_MARK.sub("", str(ev.get("text") or "")).strip(), ""]
        elif k == "step":
            lines += ["---", "**" + str(ev.get("label") or "") + "**", ""]
        elif k == "switch":
            lines += ["_" + str(ev.get("text") or "") + "_", ""]
        elif k == "changes":
            lines += ["_改动了 %d 个文件%s_" % (len(ev.get("files") or []), "（已撤销）" if ev.get("undone") else ""), ""]
            lines += ["- `%s` %s" % (f["path"], {"A": "新增", "D": "删除", "M": "修改", "R": "改名"}.get(f["st"], f["st"]))
                      for f in (ev.get("files") or [])[:50]] + [""]
    return "\n".join(lines)


def md_to_html(md):
    import html as H
    out, in_code, buf, in_list, in_table = [], False, [], False, False

    def inline(s):
        s = H.escape(s)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
        s = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?!\w)", r"<i>\1</i>", s)
        s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', s)
        return s
    for line in md.split("\n"):
        if line.startswith("```"):
            if in_code:
                out.append("<pre><code>" + H.escape("\n".join(buf)) + "</code></pre>")
                buf, in_code = [], False
            else:
                in_code = True
            continue
        if in_code:
            buf.append(line)
            continue
        is_li = re.match(r"^\s*([-*+]|\d+\.)\s+(.*)", line)
        if in_list and not is_li:
            out.append("</ul>")
            in_list = False
        is_tr = line.strip().startswith("|") and line.strip().endswith("|")
        if in_table and not is_tr:
            out.append("</table>")
            in_table = False
        if is_tr:
            cells = [c.strip() for c in line.strip()[1:-1].split("|")]
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                continue
            if not in_table:
                out.append("<table>")
                in_table = True
            out.append("<tr>" + "".join("<td>" + inline(c) + "</td>" for c in cells) + "</tr>")
            continue
        m = re.match(r"^(#{1,4})\s+(.*)", line)
        if m:
            n = len(m.group(1))
            out.append("<h%d>%s</h%d>" % (n, inline(m.group(2)), n))
        elif is_li:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append("<li>" + inline(is_li.group(2)) + "</li>")
        elif line.strip() == "---":
            out.append("<hr>")
        elif line.startswith("> "):
            out.append("<blockquote>" + inline(line[2:]) + "</blockquote>")
        elif line.strip():
            out.append("<p>" + inline(line) + "</p>")
    if in_code:
        out.append("<pre><code>" + H.escape("\n".join(buf)) + "</code></pre>")
    if in_list:
        out.append("</ul>")
    if in_table:
        out.append("</table>")
    return "\n".join(out)


def export_html(t):
    import html as H
    body = md_to_html(export_markdown(t))
    return ("""<!doctype html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>%s</title><style>
body{font:15px/1.65 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;max-width:760px;margin:24px auto;padding:0 18px;color:#1f1e1d}
h1{font-size:22px}h2{font-size:15px;margin:26px 0 6px;color:#6b6a68;border-top:1px solid #e5e3dc;padding-top:14px}
pre{background:#f5f4ef;padding:10px 12px;border-radius:8px;overflow:auto;font-size:12.5px;white-space:pre-wrap}
code{font-family:ui-monospace,Menlo,Consolas,monospace;background:#f5f4ef;padding:1px 4px;border-radius:4px}pre code{padding:0}
table{border-collapse:collapse;margin:8px 0}td{border:1px solid #ddd;padding:4px 8px}blockquote{color:#777;margin:0}
.bar{position:sticky;top:0;background:#fff;padding:8px 0;text-align:right}.bar button{font:inherit;padding:6px 14px;border-radius:8px;border:1px solid #ccc;background:#fafafa}
@media print{.bar{display:none}}
</style></head><body><div class="bar"><button onclick="print()">打印 / 存成 PDF</button></div>%s</body></html>""" % (H.escape(t["title"]), body))


# ---------------------------------------------------------------- 存储位置：尽量都放 E 盘

def ai_root():
    drive = os.path.splitdrive(CFG["projects_root"])[0]
    return os.path.join(drive + os.sep, "AIData") if drive else os.path.join(CFG["projects_root"], ".aidata")


def dir_size(p, budget=6.0):
    total, n, t0 = 0, 0, time.time()
    for root, dirs, files in os.walk(p):
        dirs[:] = [d for d in dirs if not _is_link(os.path.join(root, d))]
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
            n += 1
        if time.time() - t0 > budget:
            return total, True
    return total, False


def npm_cmd():
    return shutil.which("npm.cmd") or shutil.which("npm")


def npm_cache_dir():
    npm = npm_cmd()
    if npm:
        try:
            r = subprocess.run([npm, "config", "get", "cache"], capture_output=True, timeout=30, **popen_kwargs())
            v = r.stdout.decode("utf-8", "replace").strip()
            if v and v != "undefined":
                return v
        except Exception:
            pass
    return os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "npm-cache")


def storage_items():
    home = os.path.expanduser("~")
    la = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    root = ai_root()
    items = [
        {"id": "claude", "name": "Claude Code 对话记录和设置", "src": os.path.join(home, ".claude"), "dst": os.path.join(root, "claude")},
        {"id": "claude_bin", "name": "Claude Code 程序（各个版本）", "src": os.path.join(home, ".local", "share", "claude"), "dst": os.path.join(root, "claude-bin")},
        {"id": "gemini", "name": "Gemini / Antigravity 对话记录", "src": os.path.join(home, ".gemini"), "dst": os.path.join(root, "gemini")},
        {"id": "agy_bin", "name": "Antigravity 命令行程序", "src": os.path.join(la, "agy"), "dst": os.path.join(root, "agy-bin")},
        {"id": "codex", "name": "Codex 对话记录", "src": codex_home(), "dst": os.path.join(root, "codex")},
        {"id": "npm", "name": "npm 下载缓存", "src": npm_cache_dir(), "dst": os.path.join(root, "npm-cache"), "kind": "npm"},
        {"id": "data", "name": "AgentHub 聊天记录和日志", "src": DATA_DIR, "dst": os.path.join(root, "agenthub-data"), "kind": "data"},
        {"id": "tmp", "name": "AI 运行时的临时文件", "src": os.environ.get("TEMP", ""), "dst": os.path.join(root, "tmp"), "kind": "tmp"},
        {"id": "projects", "name": "项目、上传的文件、改动快照", "src": CFG["projects_root"], "dst": "", "fixed": True},
    ]
    return items


def on_c(p):
    if not p:
        return False
    real = os.path.realpath(p) if os.path.exists(p) else p
    return os.path.splitdrive(real)[0].upper() == "C:" if IS_WIN else not real.startswith(ai_root())


def storage_report():
    out = []
    for it in storage_items():
        d = dict(it)
        src = it["src"]
        d["exists"] = bool(src) and os.path.exists(src)
        d["real"] = os.path.realpath(src) if d["exists"] else ""
        if it.get("kind") == "tmp":
            d["c"] = not CFG.get("temp_dir")
            d["real"] = CFG.get("temp_dir") or src
            d["size"], d["more"] = 0, False
        else:
            d["c"] = d["exists"] and on_c(src)
            if d["exists"] and it.get("kind") != "data":
                d["size"], d["more"] = dir_size(d["real"], 4.0)
            elif d["exists"]:
                d["size"], d["more"] = dir_size(src, 2.0)
            else:
                d["size"], d["more"] = 0, False
        out.append(d)
    res = {"items": out, "root": ai_root(), "drive_ok": os.path.isdir(os.path.splitdrive(ai_root())[0] + os.sep) if IS_WIN else True}
    res["results"] = CFG.get("storage_results") or []
    rp = os.path.join(DATA_DIR, "migrate_result.json")
    if os.path.exists(rp):
        try:
            with open(rp, encoding="utf-8") as f:
                res["data_result"] = json.load(f)
        except Exception:
            pass
    try:
        free = shutil.disk_usage(os.path.splitdrive(os.path.expanduser("~"))[0] + os.sep if IS_WIN else "/")
        res["c_free"] = free.free
    except Exception:
        pass
    return res


def storage_migrate():
    if any(t["status"] in ("running", "waiting", "starting") for t in TASKS.values()):
        raise ValueError("还有对话在运行，等它们结束或停止后再搬")
    root = ai_root()
    os.makedirs(root, exist_ok=True)
    results, restart = [], False
    for it in storage_items():
        if it.get("fixed"):
            continue
        kind = it.get("kind")
        try:
            if kind == "tmp":
                os.makedirs(it["dst"], exist_ok=True)
                CFG["temp_dir"] = it["dst"]
                save_config()
                results.append({"name": it["name"], "ok": True, "text": "以后 AI 的临时文件放在 " + it["dst"]})
            elif kind == "npm":
                npm = npm_cmd()
                if not npm:
                    results.append({"name": it["name"], "ok": True, "text": "没装 npm，跳过"})
                    continue
                if not on_c(it["src"]):
                    results.append({"name": it["name"], "ok": True, "text": "已经在 " + it["src"]})
                    continue
                os.makedirs(it["dst"], exist_ok=True)
                r = subprocess.run([npm, "config", "set", "cache", it["dst"], "--location=user"], capture_output=True, timeout=60, **popen_kwargs())
                if r.returncode:
                    results.append({"name": it["name"], "ok": False, "text": r.stderr.decode("utf-8", "replace")[-300:]})
                    continue
                if os.path.isdir(it["src"]):
                    _rmtree(it["src"])
                results.append({"name": it["name"], "ok": True, "text": "缓存位置改成 " + it["dst"] + "，旧缓存已删除"})
            elif kind == "data":
                if os.environ.get("AGENTHUB_DATA") or _is_link(DATA_DIR):
                    results.append({"name": it["name"], "ok": True, "text": "已经在 " + os.path.realpath(DATA_DIR)})
                    continue
                with open(MIGRATE_MARK, "w", encoding="utf-8") as f:
                    json.dump({"to": it["dst"]}, f)
                restart = True
                results.append({"name": it["name"], "ok": True, "text": "AgentHub 马上重启，重启时搬到 " + it["dst"] + "（约 10 秒）"})
            else:
                if os.path.exists(it["src"]) and not _is_link(it["src"]) and not on_c(it["src"]):
                    results.append({"name": it["name"], "ok": True, "text": "已经在 " + it["src"]})
                    continue
                ok, text = move_dir_to(it["src"], it["dst"])
                results.append({"name": it["name"], "ok": ok, "text": text})
        except Exception as e:
            results.append({"name": it["name"], "ok": False, "text": str(e)})
    log("搬到 E 盘：", json.dumps(results, ensure_ascii=False))
    CFG["storage_migrated"] = CFG.get("storage_migrated") or time.time()
    CFG["storage_results"] = results
    save_config()
    if restart:
        def go():
            time.sleep(1.5)
            try:
                subprocess.Popen([sys.executable, os.path.join(APP_DIR, "server.py")], cwd=APP_DIR,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                                 **({"creationflags": 0x00000008 | 0x00000200 | 0x08000000} if IS_WIN else {"start_new_session": True}))
            finally:
                os._exit(0)
        threading.Thread(target=go, daemon=True).start()
    return {"results": results, "restart": restart}


def auto_migrate():
    """装好 v3.2 后自动做一次：把能搬的都搬到 E 盘（只做一次，结果推送到手机）。"""
    if CFG.get("storage_migrated") or not IS_WIN:
        return
    time.sleep(25)
    for _ in range(40):
        if not any(t["status"] in ("running", "waiting", "starting") for t in TASKS.values()):
            break
        time.sleep(30)
    else:
        return
    CFG["storage_migrated"] = time.time()
    save_config()
    try:
        r = storage_migrate()
        bad = [x for x in r["results"] if not x["ok"]]
        notify_async("已把 AI 数据搬到 E 盘" if not bad else "搬到 E 盘：%d 项没搬成" % len(bad),
                     "；".join(x["name"] + ("：" + x["text"] if not x["ok"] else "") for x in r["results"])[:300] +
                     "\n详情：设置 → 存储位置", force=True)
    except Exception as e:
        log("自动搬到 E 盘失败", e)


def cleanup_old_logs():
    """每天一次：清掉 60 天前的 AI 工具日志 / 临时文件（不碰对话记录本身）。"""
    while True:
        try:
            cut = time.time() - 60 * 86400
            home = os.path.expanduser("~")
            targets = [os.path.join(home, ".claude", "debug"), os.path.join(home, ".claude", "shell-snapshots"),
                       os.path.join(home, ".claude", "statsig"), os.path.join(codex_home(), "log"),
                       os.path.join(home, ".gemini", "tmp"), CFG.get("temp_dir") or ""]
            removed = 0
            for d in targets:
                if not d or not os.path.isdir(d):
                    continue
                for rootd, dirs, files in os.walk(d):
                    for f in files:
                        fp = os.path.join(rootd, f)
                        try:
                            if os.path.getmtime(fp) < cut:
                                os.remove(fp)
                                removed += 1
                        except OSError:
                            pass
            if removed:
                log("清理了", removed, "个 60 天前的日志/临时文件")
        except Exception as e:
            log("清理出错", e)
        time.sleep(86400)


# ---------------------------------------------------------------- 从 GitHub 自动更新

UPDATE = {"latest": "", "notes": "", "checked": 0, "error": "", "notified": ""}


def upd_cfg():
    u = {"repo": "1220H/AgentHub", "branch": "main", "auto": False, "check_minutes": 10}
    u.update(CFG.get("update") or {})
    return u


def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "0")[:4]) or (0,)


def http_get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "AgentHub/" + VERSION, "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def check_update():
    u = upd_cfg()
    try:
        try:   # 先用 GitHub API（没有缓存延迟），不行再用 raw（有约 5 分钟缓存）
            import base64
            j = json.loads(http_get("https://api.github.com/repos/%s/contents/version.json?ref=%s" % (u["repo"], u["branch"]), 30).decode("utf-8"))
            info = json.loads(base64.b64decode(j["content"]).decode("utf-8"))
        except Exception:
            raw = http_get("https://raw.githubusercontent.com/%s/%s/version.json?t=%d" % (u["repo"], u["branch"], int(time.time())), 30)
            info = json.loads(raw.decode("utf-8"))
        UPDATE.update({"latest": info.get("version", ""), "notes": info.get("notes", ""), "checked": time.time(), "error": ""})
    except Exception as e:
        UPDATE.update({"checked": time.time(), "error": str(e)[:200]})
    return update_status()


def update_status():
    u = upd_cfg()
    return {"current": VERSION, "latest": UPDATE["latest"], "notes": UPDATE["notes"], "checked": UPDATE["checked"],
            "error": UPDATE["error"], "has_new": bool(UPDATE["latest"]) and vtuple(UPDATE["latest"]) > vtuple(VERSION),
            "auto": u["auto"], "repo": u["repo"], "backup": os.path.exists(BACKUP_ZIP)}


def busy():
    return any(t["status"] in ("running", "waiting", "starting") for t in TASKS.values())


def install_from_github():
    if busy():
        raise ValueError("还有对话在运行，等它们结束或停止后再更新")
    u = upd_cfg()
    data = http_get("https://codeload.github.com/%s/zip/refs/heads/%s" % (u["repo"], u["branch"]), 180)
    log("从 GitHub 下载了新版本", len(data), "字节")
    return self_update_bytes(data)


def rollback():
    if busy():
        raise ValueError("还有对话在运行，先停止")
    if not os.path.exists(BACKUP_ZIP):
        raise ValueError("没有上一个版本的备份")
    with open(BACKUP_ZIP, "rb") as f:
        data = f.read()
    return self_update_bytes(data, backup=False)


def update_loop():
    time.sleep(60)
    while True:
        try:
            st = check_update()
            if st["has_new"]:
                broadcast({"type": "update", "update": st})
                if upd_cfg()["auto"]:
                    for _ in range(120):
                        if not busy():
                            break
                        time.sleep(60)
                    if not busy():
                        notify_async("AgentHub 已自动更新到 v" + st["latest"], (st["notes"] or "")[:200], force=True)
                        time.sleep(3)
                        install_from_github()
                        return
                elif UPDATE["notified"] != st["latest"]:
                    UPDATE["notified"] = st["latest"]
                    notify_async("AgentHub 有新版本 v" + st["latest"], ((st["notes"] or "") + "\n打开 设置 → 检查更新 → 更新")[:250], force=True)
        except Exception as e:
            log("检查更新出错", e)
        # 每 10 分钟查一次（GitHub 不登录每小时允许 60 次，够用）
        time.sleep(max(5, int(upd_cfg().get("check_minutes") or 10)) * 60)


# ---------------------------------------------------------------- 同步 Claude / ChatGPT 网页聊天记录（Edge 扩展发过来）

SYNC_SRC = {"claude": {"name": "Claude", "agent": "claude"}, "chatgpt": {"name": "ChatGPT", "agent": "codex"},
            "antigravity": {"name": "Antigravity", "agent": "agy"}}
OLD_EXT_DIR = os.path.join(os.path.dirname(APP_DIR), "extension")


def ext_dir():
    """同步扩展放在 E 盘（和项目同一个盘），不占 C 盘。"""
    return os.path.join(ai_root(), "agenthub-extension")


def ext_version():
    try:
        with open(os.path.join(ext_dir(), "manifest.json"), encoding="utf-8") as f:
            return json.load(f).get("version", "")
    except Exception:
        return ""


def ensure_extension(force=False):
    """旧版本的更新程序不会解压 extension 文件夹：缺了就从 GitHub 补下来。"""
    if not force and os.path.isfile(os.path.join(ext_dir(), "manifest.json")):
        return {"ok": True, "dir": ext_dir(), "version": ext_version()}
    import io, zipfile
    u = upd_cfg()
    data = http_get("https://codeload.github.com/%s/zip/refs/heads/%s" % (u["repo"], u["branch"]), 180)
    z = zipfile.ZipFile(io.BytesIO(data))
    n_written = 0
    for n in z.namelist():
        parts = n.split("/")
        if len(parts) > 2 and parts[1] == "extension" and not n.endswith("/") and ".." not in parts:
            dst = os.path.join(ext_dir(), *parts[2:])
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as f:
                f.write(z.read(n))
            n_written += 1
    log("下载了同步扩展", n_written, "个文件到", ext_dir())
    if n_written and os.path.isdir(OLD_EXT_DIR) and os.path.abspath(OLD_EXT_DIR) != os.path.abspath(ext_dir()) \
            and not os.path.isdir(os.path.join(os.path.dirname(APP_DIR), ".git")):   # 开发用的源码目录不删
        _rmtree(OLD_EXT_DIR)   # 以前放在 C 盘的旧位置，删掉免得选错
    return {"ok": n_written > 0, "dir": ext_dir(), "version": ext_version()}


def ensure_extension_bg():
    time.sleep(15)
    for _ in range(5):
        try:
            if ensure_extension().get("ok"):
                return
        except Exception as e:
            log("下载同步扩展失败", e)
        time.sleep(600)


def find_imported(src, ext_id):
    with LOCK:
        for t in TASKS.values():
            im = t.get("imported")
            if im and im.get("src") == src and im.get("id") == ext_id:
                return t
    return None


def build_import_events(src, msgs, agent):
    evs = []
    for m in msgs:
        text = str(m.get("text") or "").strip()
        if not text:
            continue
        ts = float(m.get("t") or 0) or time.time()
        if m.get("role") == "user":
            evs.append({"kind": "user", "text": text, "t": ts, "imp": 1})
        else:
            evs.append({"kind": "text", "text": text, "t": ts, "agent": agent, "imp": 1, "src_name": SYNC_SRC[src]["name"]})
    return evs


def import_conv(src, c):
    if src not in SYNC_SRC:
        raise ValueError("未知来源")
    ext_id = str(c.get("id") or "")[:80]
    if not ext_id:
        return "skip"
    agent = SYNC_SRC[src]["agent"]
    evs = build_import_events(src, c.get("messages") or [], agent)
    if not evs:
        return "empty"
    title = (str(c.get("title") or "").strip() or evs[0]["text"][:40])[:80]
    upd = float(c.get("updated") or 0) or evs[-1]["t"]
    meta = {"src": src, "id": ext_id, "url": str(c.get("url") or "")[:300], "project": str(c.get("project") or "")[:80],
            "src_updated": upd}
    t = find_imported(src, ext_id)
    with LOCK:
        if t:
            if t["imported"].get("src_updated") == upd and t.get("import_n") == len(evs):
                return "same"
            # 用户把在 AgentHub 里聊的内容“带回”了 App：那部分已经在 App 的对话里了，不再保留
            cut = max(t.get("import_n", len(t["events"])), int(t.pop("handback_upto", 0) or 0))
            local = t["events"][cut:]
            events = evs + local
            for i, ev in enumerate(events):
                ev["i"] = i
            t["events"] = events
            t["_refidx"] = {ev["ref"]: ev["i"] for ev in events if ev.get("ref") is not None}
            t["import_n"] = len(evs)
            t["imported"] = meta
            if not t.get("renamed"):
                t["title"] = title
            t["updated"] = max(upd, t["updated"] if local else 0)
            res = "updated"
        else:
            tid = "im" + time.strftime("%m%d%H%M%S") + "-" + uuid.uuid4().hex[:4]
            for i, ev in enumerate(evs):
                ev["i"] = i
            t = {"id": tid, "title": title, "kind": "chat", "agent": agent, "model": "", "effort": "", "project": "聊天",
                 "cwd": os.path.join(chat_dir(), tid), "mode": "plan", "status": "done",
                 "created": float(c.get("created") or evs[0]["t"]), "updated": upd, "session_id": "", "turns": 0, "pending": 0,
                 "always_allow": [], "events": evs, "_refidx": {}, "imported": meta, "import_n": len(evs)}
            TASKS[tid] = t
            res = "new"
        mark_dirty(t)
    broadcast({"type": "task", "task": public_task(t)})
    return res


def sync_state():
    return CFG.setdefault("sync_state", {})


def sync_report(body):
    src = body.get("source")
    if src not in SYNC_SRC:
        raise ValueError("未知来源")
    st = sync_state().setdefault(src, {"fails": 0})
    now = time.time()
    st["seen"] = now
    st["ext_version"] = str(body.get("ext_version") or "")[:20]
    if body.get("ok"):
        if st.get("alerted"):
            notify_async("%s 记录同步恢复了" % SYNC_SRC[src]["name"], "又能自动同步了。", force=True)
        st.update({"ok": now, "fails": 0, "error": "", "alerted": False, "stats": body.get("stats") or {}})
    elif body.get("skipped"):
        st["note"] = str(body.get("note") or "")[:200]
    else:
        st["fails"] = st.get("fails", 0) + 1
        st["error"] = str(body.get("error") or "未知错误")[:400]
        st["error_kind"] = str(body.get("kind") or "")[:30]
        st["fail_t"] = now
        if st["fails"] >= 2 and not st.get("alerted"):
            st["alerted"] = True
            why = {"login": "需要在宿舍电脑的 Edge 里重新登录 %s" % SYNC_SRC[src]["name"],
                   "changed": "网页改版了，同步扩展要更新（截图发给 Claude 做新版）",
                   "config": st["error"][:120], "hub": st["error"][:120]}.get(st["error_kind"], st["error"][:120])
            notify_async("%s 记录同步失效了" % SYNC_SRC[src]["name"], why, force=True)
    save_config()
    return {"ok": True}


def edge_running():
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq msedge.exe", "/NH"], capture_output=True, timeout=20,
                           creationflags=0x08000000)
        return b"msedge.exe" in r.stdout.lower()
    except Exception:
        return True


def start_edge_background():
    """在后台启动 Edge（不开窗口），让同步扩展能接着跑。需要 Edge 设置里打开“关闭后继续运行后台扩展”。"""
    for exe in (os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
                os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe")):
        if os.path.isfile(exe):
            # 低优先级（BELOW_NORMAL）启动：打游戏时让游戏优先用 CPU
            subprocess.Popen([exe, "--no-startup-window"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True,
                             creationflags=0x00000008 | 0x00000200 | 0x08000000 | 0x00004000)
            log("在后台启动了 Edge（给同步扩展用）")
            return True
    return False


def sync_watchdog():
    """扩展很久没报到（Edge 关了 / 扩展被禁用）：先试着在后台把 Edge 拉起来，还不行再提醒。"""
    time.sleep(120)
    while True:
        now = time.time()
        changed = False
        seen = [st.get("seen", 0) for src, st in sync_state().items() if src in ("claude", "chatgpt") and st.get("seen")]
        if IS_WIN and seen and now - max(seen) > 45 * 60 and (CFG.get("sync") or {}).get("auto_edge", True):
            try:
                if not edge_running():
                    start_edge_background()
            except Exception as e:
                log("启动 Edge 失败", e)
        for src, st in list(sync_state().items()):
            if src not in SYNC_SRC or src == "antigravity" or not st.get("seen") or not (CFG.get("sync") or {}).get(src, True):
                continue
            if now - st["seen"] > 3 * 3600 and not st.get("alerted"):
                st["alerted"] = True
                st["error"] = "超过 3 小时没收到同步扩展的消息（宿舍电脑的 Edge 可能关了，或扩展被停用）"
                st["error_kind"] = "offline"
                notify_async("%s 记录同步停了" % SYNC_SRC[src]["name"], "宿舍电脑上的 Edge 可能关了，或者同步扩展被停用了。", force=True)
                changed = True
        if changed:
            save_config()
        time.sleep(600)


def sync_status():
    cfg = CFG.get("sync") or {}
    counts = {}
    with LOCK:
        for t in TASKS.values():
            im = t.get("imported")
            if im:
                counts[im["src"]] = counts.get(im["src"], 0) + 1
    return {"state": sync_state(), "counts": counts, "ext_version": ext_version(), "ext_dir": ext_dir(),
            "settings": {"claude": cfg.get("claude", True), "chatgpt": cfg.get("chatgpt", True), "antigravity": cfg.get("antigravity", True),
                         "chatgpt_projects": cfg.get("chatgpt_projects", ["UEA", "UEA2"]),
                         "interval_min": cfg.get("interval_min", 30)}}


# ---------------------------------------------------------------- Antigravity 桌面版对话同步（读本机 Antigravity 的语言服务）

def ag_language_servers():
    """找正在运行的 Antigravity language_server 进程，拿到端口和 CSRF 口令（Antigravity 开着时才有）。"""
    if not IS_WIN:
        return []
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command",
                            "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'language_server*' } | "
                            "Select-Object ProcessId, CommandLine | ConvertTo-Json"],
                           capture_output=True, timeout=20, **popen_kwargs())
        data = json.loads((r.stdout or b"").decode("utf-8", "replace") or "[]")
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    procs = []
    for p in data or []:
        cmd = p.get("CommandLine") or ""
        m = re.search(r"--csrf_token[ =](\S+)", cmd)
        if p.get("ProcessId") and m:
            procs.append({"pid": int(p["ProcessId"]), "csrf": m.group(1).strip('"')})
    if not procs:
        return []
    try:
        ns = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, timeout=15, **popen_kwargs())
        lines = (ns.stdout or b"").decode("utf-8", "replace").splitlines()
    except Exception:
        return []
    eps = []
    for pr in procs:
        for line in lines:
            parts = line.split()
            if len(parts) >= 5 and parts[-1] == str(pr["pid"]) and "LISTEN" in line.upper():
                m = re.search(r"127\.0\.0\.1:(\d+)", parts[1])
                if m:
                    eps.append({"port": int(m.group(1)), "csrf": pr["csrf"]})
    return eps


def ag_call(ep, method, params=None, timeout=15):
    import ssl
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request("https://localhost:%d/exa.language_server_pb.LanguageServerService/%s" % (ep["port"], method),
                                 data=json.dumps(params or {}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                                          "X-Codeium-Csrf-Token": ep["csrf"]})
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _iso_ts(v):
    if not v:
        return 0
    try:
        import datetime
        v = str(v).replace("Z", "+00:00")
        if "." in v:  # 纳秒精度截到微秒
            head, tail = v.split(".", 1)
            frac = re.match(r"\d+", tail).group(0)
            v = head + "." + frac[:6] + tail[len(frac):]
        return datetime.datetime.fromisoformat(v).timestamp()
    except Exception:
        return 0


def ag_steps_to_messages(steps):
    out = []
    for s in steps or []:
        typ = s.get("type", "")
        ts = _iso_ts((s.get("metadata") or {}).get("createdAt"))
        if typ == "CORTEX_STEP_TYPE_USER_INPUT":
            txt = (s.get("userInput") or {}).get("userResponse") or ""
            if txt:
                out.append({"role": "user", "text": txt, "t": ts})
        elif typ == "CORTEX_STEP_TYPE_PLANNER_RESPONSE":
            pr = s.get("plannerResponse") or {}
            txt = pr.get("modifiedResponse") or pr.get("response") or ""
            if txt:
                if out and out[-1]["role"] == "assistant":
                    out[-1]["text"] += "\n\n" + txt
                else:
                    out.append({"role": "assistant", "text": txt, "t": ts})
    return out


def sync_antigravity():
    """Antigravity 开着时，把它的对话同步进来；没开就跳过。"""
    if not (CFG.get("sync") or {}).get("antigravity", True):
        return {"skipped": "关闭了"}
    eps = [ep for ep in ag_language_servers() if ag_call(ep, "GetAllCascadeTrajectories", timeout=5) is not None]
    if not eps:
        st = sync_state().setdefault("antigravity", {"fails": 0})
        st["note"] = "Antigravity 没开着，打开它后会自动同步"
        return {"skipped": "Antigravity 没开着"}
    summaries, owner = {}, {}
    for ep in eps:
        r = ag_call(ep, "GetAllCascadeTrajectories", timeout=10) or {}
        for cid, info in (r.get("trajectorySummaries") or {}).items():
            if cid not in summaries:
                summaries[cid], owner[cid] = info, ep
    seen = CFG.setdefault("ag_seen", {})
    changed = [(cid, info) for cid, info in summaries.items() if seen.get(cid) != info.get("lastModifiedTime")]
    changed.sort(key=lambda x: x[1].get("lastModifiedTime", ""), reverse=True)
    done = 0
    for cid, info in changed[:80]:
        r = ag_call(owner[cid], "GetCascadeTrajectorySteps",
                    {"cascadeId": cid, "startIndex": 0, "endIndex": int(info.get("stepCount") or 1000) + 10}, timeout=40)
        if r is None:
            continue
        msgs = ag_steps_to_messages(r.get("steps") or r.get("messages") or [])
        if msgs:
            import_conv("antigravity", {"id": cid, "title": info.get("summary") or "", "messages": msgs,
                                        "updated": _iso_ts(info.get("lastModifiedTime")), "created": _iso_ts(info.get("createdTime"))})
        seen[cid] = info.get("lastModifiedTime")
        done += 1
    save_config()
    sync_report({"source": "antigravity", "ok": True, "stats": {"listed": len(summaries), "updated": done,
                                                                 "pending": max(0, len(changed) - done)}})
    return {"listed": len(summaries), "updated": done}


def antigravity_loop():
    time.sleep(90)
    while True:
        try:
            sync_antigravity()
        except Exception as e:
            log("Antigravity 同步出错", e)
        time.sleep(15 * 60)


# ---------------------------------------------------------------- 用量统计（Token / 估算成本 / 每日活动）

# 单价：美元 / 百万 token（输入, 输出），按公开 API 价粗略估算；可以在 config.json 的 "prices" 里改
DEFAULT_PRICES = {"claude": [3.0, 15.0], "codex": [1.25, 10.0], "agy": [3.0, 15.0]}
USAGE = {"days": {}, "files": {}, "built": 0}
_usage_lock = threading.Lock()
USAGE_PATH = os.path.join(DATA_DIR, "usage_cache.json")


def _day(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _add(days, agent, day, inp, out):
    d = days.setdefault(agent, {}).setdefault(day, [0, 0])
    d[0] += int(inp or 0)
    d[1] += int(out or 0)


def scan_codex_file(path):
    res = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"token_count"' not in line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                p = o.get("payload") or {}
                info = p.get("info") or {}
                last = info.get("last_token_usage") or {}
                if not last:
                    continue
                ts = _iso_ts(o.get("timestamp")) or os.path.getmtime(path)
                inp = (last.get("input_tokens") or 0)
                _add(res, "codex", _day(ts), inp, (last.get("output_tokens") or 0) + (last.get("reasoning_output_tokens") or 0))
    except Exception:
        pass
    return res.get("codex", {})


def scan_claude_file(path, seen_ids):
    res = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"usage"' not in line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                m = o.get("message") or {}
                u = m.get("usage") or {}
                if not u or o.get("type") != "assistant":
                    continue
                mid = m.get("id") or o.get("uuid")
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                ts = _iso_ts(o.get("timestamp")) or os.path.getmtime(path)
                inp = (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
                _add(res, "claude", _day(ts), inp, u.get("output_tokens") or 0)
    except Exception:
        pass
    return res.get("claude", {})


def build_usage(force=False):
    """增量扫描：只重读有变化的日志文件。"""
    with _usage_lock:
        if not force and time.time() - USAGE["built"] < 300:
            return USAGE
        if not USAGE["files"]:
            try:
                with open(USAGE_PATH, encoding="utf-8") as f:
                    USAGE.update(json.load(f))
            except Exception:
                pass
        files = USAGE["files"]
        live = set()
        cands = [("codex", p) for p in glob.glob(os.path.join(codex_home(), "sessions", "**", "*.jsonl"), recursive=True)]
        cands += [("claude", p) for p in glob.glob(os.path.join(os.path.expanduser("~"), ".claude", "projects", "*", "*.jsonl"))]
        for agent, p in cands:
            live.add(p)
            try:
                stt = os.stat(p)
            except OSError:
                continue
            key = "%d:%d" % (stt.st_size, int(stt.st_mtime))
            if files.get(p, {}).get("key") == key:
                continue
            days = scan_codex_file(p) if agent == "codex" else scan_claude_file(p, set())
            files[p] = {"key": key, "agent": agent, "days": days}
        for p in list(files):
            if p not in live:
                files.pop(p)
        # Gemini：用 AgentHub 自己记下的每轮用量
        agy = {}
        with LOCK:
            for t in TASKS.values():
                for ev in t["events"]:
                    if ev.get("kind") == "result" and ev.get("agent") == "agy":
                        u = ev.get("usage") or {}
                        _add(agy, "agy", _day(ev.get("t") or t["updated"]), u.get("input_tokens"), u.get("output_tokens"))
        days = {"agy": agy.get("agy", {})}
        for p, rec in files.items():
            for day, (i, o) in rec["days"].items():
                _add(days, rec["agent"], day, i, o)
        USAGE["days"] = days
        USAGE["built"] = time.time()
        try:
            with open(USAGE_PATH, "w", encoding="utf-8") as f:
                json.dump({"files": files}, f)
        except Exception:
            pass
        return USAGE


def usage_report(force=False):
    u = build_usage(force)
    prices = dict(DEFAULT_PRICES)
    prices.update(CFG.get("prices") or {})
    today = _day(time.time())
    last30 = [_day(time.time() - 86400 * k) for k in range(29, -1, -1)]
    out = {}
    for agent in ("codex", "claude", "agy"):
        days = u["days"].get(agent, {})
        pi, po = prices.get(agent, [0, 0])
        cost = lambda io: (io[0] * pi + io[1] * po) / 1e6
        tot = lambda io: io[0] + io[1]
        out[agent] = {
            "today": tot(days.get(today, [0, 0])),
            "d30": sum(tot(days.get(d, [0, 0])) for d in last30),
            "total": sum(tot(v) for v in days.values()),
            "cost30": round(sum(cost(days.get(d, [0, 0])) for d in last30), 2),
            "cost_today": round(cost(days.get(today, [0, 0])), 2),
            "bars": [round(cost(days.get(d, [0, 0])), 3) for d in last30],
            "heat": {d: tot(v) for d, v in days.items()},
            "price": [pi, po],
            "source": {"codex": "Codex 本机记录", "claude": "Claude Code 本机记录", "agy": "AgentHub 里的 Gemini 对话"}[agent],
        }
    return {"agents": out, "built": u["built"], "today": today}


# ---------------------------------------------------------------- 唤醒 / 防睡眠
MACS = []


def detect_macs():
    """电脑的有线/无线网卡 MAC，给“网络唤醒”用。"""
    global MACS
    if not IS_WIN:
        return MACS
    try:
        ps = ("Get-NetAdapter -Physical | Where-Object Status -eq 'Up' | "
              "Select-Object Name,InterfaceDescription,MacAddress,MediaType | ConvertTo-Json -Compress")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                           timeout=20, creationflags=0x08000000)
        data = json.loads(r.stdout or "[]")
        if isinstance(data, dict):
            data = [data]
        out = []
        for a in data:
            mac = str(a.get("MacAddress") or "").replace("-", ":").upper()
            if mac:
                wired = "802.3" in str(a.get("MediaType") or "") and "wi" not in str(a.get("Name") or "").lower()
                out.append({"name": a.get("Name") or "", "desc": a.get("InterfaceDescription") or "", "mac": mac, "wired": wired})
        out.sort(key=lambda x: not x["wired"])
        MACS = out
    except Exception as e:
        log("读取网卡 MAC 失败", e)
    return MACS


def desktop_dir():
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(260)
        ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf)
        if buf.value and os.path.isdir(buf.value):
            return buf.value
    except Exception:
        pass
    d = os.path.join(os.path.expanduser("~"), "Desktop")
    return d if os.path.isdir(d) else ""


def ensure_game_shortcuts():
    """在桌面放“游戏模式 / 退出游戏模式”两个双击就能用的文件。"""
    if not IS_WIN:
        return
    ps1 = os.path.join(APP_DIR, "tools", "game_mode.ps1")
    d = desktop_dir()
    if not d or not os.path.exists(ps1):
        return
    for name, mode in (("游戏模式.bat", "on"), ("退出游戏模式.bat", "off")):
        fp = os.path.join(d, name)
        body = '@echo off\r\npowershell -NoProfile -ExecutionPolicy Bypass -File "%s" -Mode %s\r\n' % (ps1, mode)
        try:
            old = open(fp, "rb").read() if os.path.exists(fp) else b""
            new = body.encode("mbcs")
            if old != new:
                with open(fp, "wb") as f:
                    f.write(new)
        except Exception as e:
            log("放游戏模式快捷方式失败", e)


def keep_awake_loop():
    """有任务在跑（或设置了“保持不睡眠”）时不让电脑睡眠；屏幕照常关。"""
    if not IS_WIN:
        return
    import ctypes
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    last = None
    while True:
        try:
            busy = any(t.get("status") in ("running", "starting", "waiting") for t in list(TASKS.values()))
            want = bool((CFG.get("wake") or {}).get("no_sleep")) or busy
            if want != last:
                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if want else 0))
                last = want
        except Exception as e:
            log("防睡眠设置失败", e)
        time.sleep(20)


def neon_watch():
    """Antigravity 里出现 Neon 模型时提醒一次（学生优惠的账号现在可能还没有）。"""
    time.sleep(300)
    while True:
        try:
            if TOOLS.get("agy", {}).get("path"):
                detect_agy_models(TOOLS["agy"]["path"])
                if any("neon" in m for m in AGY_MODELS) and not CFG.get("neon_notified"):
                    CFG["neon_notified"] = True
                    save_config()
                    notify_async("Gemini 4 Neon 可以用了", "Antigravity 里已经能选 Neon：在 AgentHub 里选 Gemini → 模型 就能用。", force=True)
        except Exception as e:
            log("检查 Neon 失败", e)
        time.sleep(6 * 3600)


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentHub/" + VERSION

    def log_message(self, fmt, *args):
        pass

    # ---- 小工具
    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_text(self, text, code=200, ctype="text/html; charset=utf-8"):
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def preview(self, path):
        parts = path.split("/", 3)  # ['', 'preview', project, rest]
        if len(parts) < 3 or not parts[2]:
            return self.send_text("缺少项目名", 400)
        name = unquote(parts[2])
        rel = unquote(parts[3]) if len(parts) > 3 else ""
        try:
            root = project_root(name)
            fp = safe_join(root, rel)
        except ValueError as e:
            return self.send_text(str(e), 404)
        if os.path.isdir(fp):
            if not path.endswith("/"):
                self.send_response(301)
                self.send_header("Location", path + "/")
                self.end_headers()
                return
            idx = os.path.join(fp, "index.html")
            if os.path.isfile(idx):
                fp = idx
            else:
                items = sorted(os.listdir(fp), key=str.lower)
                li = "".join(f"<li><a href='{quote(x)}{'/' if os.path.isdir(os.path.join(fp, x)) else ''}'>{x}</a></li>" for x in items
                             if x not in SKIP_DIRS)
                return self.send_text(f"<meta name=viewport content='width=device-width'><h3 style='font-family:sans-serif'>{name}/{rel}</h3><ul style='font:16px/1.8 sans-serif'>{li}</ul>")
        if not os.path.isfile(fp):
            return self.send_text("找不到文件：" + rel, 404)
        size = os.path.getsize(fp)
        if size > 200_000_000:
            return self.send_text("文件太大", 413)
        ctype = mimetypes.guess_type(fp)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/json", "image/svg+xml"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-cache")
        if (parse_qs(urlparse(self.path).query).get("dl") or [""])[0] == "1":
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(os.path.basename(fp)))
        self.end_headers()
        with open(fp, "rb") as f:
            shutil.copyfileobj(f, self.wfile, 256 * 1024)

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 60_000_000:
            raise ValueError("内容太大")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def authed(self, qs):
        tok = self.headers.get("X-Token") or (qs.get("k") or [""])[0]
        if not tok:
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "ah_token":
                    tok = unquote(v)
        return bool(tok) and hmac.compare_digest(tok.encode(), CFG["token"].encode())

    def is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1")

    # ---- GET
    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        path = u.path
        if path in STATIC:
            fn, ctype = STATIC[path]
            fp = os.path.join(WEB_DIR, fn)
            if not os.path.isfile(fp):
                return self.send_json({"error": "not found"}, 404)
            with open(fp, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/preview/"):
            if not self.authed(qs):
                return self.send_text("<p style='font:16px sans-serif;padding:20px'>请先在这台手机上打开一次 AgentHub 再来预览。</p>", 401)
            return self.preview(path)
        if not path.startswith("/api/"):
            return self.send_json({"error": "not found"}, 404)
        if path == "/api/ext/pair":
            # 只给同一台电脑上的浏览器扩展（不经过 tailscale 转发、来源是扩展）
            # 扩展后台发的 GET 请求，Edge/Chrome 常常不带 Origin；带了的话必须是扩展。网页发来的会带网页自己的 Origin，拒绝。
            origin = self.headers.get("Origin") or ""
            if self.is_local() and not self.headers.get("X-Forwarded-For") and not self.headers.get("Tailscale-User-Login") \
                    and (not origin or origin.startswith(("chrome-extension://", "extension://"))):
                return self.send_json({"token": CFG["token"], "version": VERSION, "ext_version": ext_version(),
                                       "settings": sync_status()["settings"]})
            return self.send_json({"error": "只允许本机的同步扩展"}, 403)
        if not self.authed(qs):
            return self.send_json({"error": "口令不对"}, 401)
        if path == "/api/stream":
            return self.stream()
        if path == "/api/ping":
            return self.send_json({"ok": True, "version": VERSION})
        if path == "/api/info":
            return self.send_json({
                "version": VERSION, "host": socket.gethostname(),
                "agents": {
                    "claude": {**TOOLS["claude"], "models": CFG.get("claude_models", [""])},
                    "codex": {**TOOLS["codex"], "models": CFG.get("codex_models", [""])},
                    "agy": {**TOOLS["agy"], "models": list(dict.fromkeys([m for m in CFG.get("agy_models", [""])] + AGY_MODELS))},
                },
                "projects": list_projects(), "projects_root": CFG["projects_root"],
                "wake": CFG.get("wake") or {}, "macs": MACS,
            })
        if path.startswith("/api/image/"):
            fp = upload_path(path.split("/")[3])
            if not fp:
                return self.send_json({"error": "没有这张图片"}, 404)
            with open(fp, "rb") as f:
                body = f.read()
            self.send_response(200)
            ext = os.path.splitext(fp)[1]
            self.send_header("Content-Type", IMAGE_EXTS.get(ext) or mimetypes.guess_type(fp)[0] or "application/octet-stream")
            if ext not in IMAGE_EXTS:
                nm = (qs.get("name") or [os.path.basename(fp)])[0]
                self.send_header("Content-Disposition", "inline; filename*=UTF-8''" + quote(nm))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, max-age=31536000")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/search":
            return self.send_json({"results": search_tasks((qs.get("q") or [""])[0])})
        if path == "/api/files":
            try:
                pj = (qs.get("project") or [""])[0]
                r = list_files(pj, (qs.get("path") or [""])[0])
                r["index"] = find_index(pj) if not r["path"] else ""
                return self.send_json(r)
            except (ValueError, OSError) as e:
                return self.send_json({"error": str(e)}, 400)
        if path == "/api/notify":
            n = notify_cfg()
            n["vapid_pub"] = webpush.load_or_create(VAPID_PATH)["pub"]
            n["subs"] = len(push_subs())
            return self.send_json(n)
        if path == "/api/notify/last":
            return self.send_json(LAST_NOTE)
        if path == "/api/https":
            return self.send_json(https_status())
        if path == "/api/asr/status":
            try:
                r = asr_call("/health", None, timeout=6)
                r["token_found"] = True
            except ValueError as e:
                r = {"state": "unreachable", "msg": str(e), "token_found": bool(find_asr_token())}
            return self.send_json(r)
        if path == "/api/memory":
            name = (qs.get("project") or [""])[0]
            try:
                return self.send_json({"text": read_project_memory(name) if name else CFG.get("memory", ""),
                                       "auto": bool(CFG.get("auto_memory", True))})
            except ValueError as e:
                return self.send_json({"error": str(e)}, 400)
        if path == "/api/quota":
            return self.send_json(quota_snapshot(refresh=(qs.get("refresh") or ["0"])[0] == "1"))
        if path == "/api/tasks":
            with LOCK:
                items = sorted((public_task(t) for t in TASKS.values()), key=lambda x: -x["updated"])
            return self.send_json({"tasks": items})
        if path.startswith("/api/tasks/"):
            tid = path.split("/")[3]
            t = TASKS.get(tid)
            if not t:
                return self.send_json({"error": "没有这个任务"}, 404)
            sub = path.split("/")[4] if len(path.split("/")) > 4 else ""
            try:
                if sub == "diff":
                    g = lambda k: (qs.get(k) or [""])[0]
                    return self.send_text(task_diff(t, g("a"), g("b"), g("path")), 200, "text/plain; charset=utf-8")
                if sub == "git":
                    return self.send_json(git_status(t))
                if sub == "export":
                    fmt = (qs.get("fmt") or ["md"])[0]
                    if fmt == "html":
                        return self.send_text(export_html(t))
                    return self.send_text(export_markdown(t), 200, "text/markdown; charset=utf-8")
            except ValueError as e:
                return self.send_json({"error": str(e)}, 400)
            with LOCK:
                return self.send_json(public_task(t, full=True))
        if path == "/api/storage":
            return self.send_json(storage_report())
        if path == "/api/sync":
            return self.send_json(sync_status())
        if path == "/api/usage":
            return self.send_json(usage_report((qs.get("force") or ["0"])[0] == "1"))
        if path == "/api/update":
            return self.send_json(check_update() if (qs.get("check") or ["0"])[0] == "1" else update_status())
        if path == "/api/schedules":
            return self.send_json({"list": sched_list(), "siri_agent": CFG.get("siri_agent", "codex"),
                                   "checkpoints": CFG.get("checkpoints", True)})
        return self.send_json({"error": "not found"}, 404)

    def stream(self):
        q = queue.Queue(maxsize=5000)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        with LOCK:
            CLIENTS.add(q)
        try:
            self.wfile.write(b"retry: 3000\ndata: {\"type\":\"hello\"}\n\n")
            self.wfile.flush()
            while True:
                try:
                    data = q.get(timeout=15)
                    self.wfile.write(("data: " + data + "\n\n").encode("utf-8"))
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except Exception:
            pass
        finally:
            with LOCK:
                CLIENTS.discard(q)

    # ---- POST
    def do_POST(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        path = u.path
        try:
            body = self.read_json()
        except Exception as e:
            return self.send_json({"error": f"请求内容看不懂：{e}"}, 400)

        if path == "/api/hook/permission":
            if not self.is_local() or not hmac.compare_digest(
                    (self.headers.get("X-Hook-Secret") or "").encode(), HOOK_SECRET.encode()):
                return self.send_json({"error": "forbidden"}, 403)
            dec = request_approval(body.get("task", ""), body.get("payload") or {})
            return self.send_json(dec)

        if not self.authed(qs):
            return self.send_json({"error": "口令不对"}, 401)
        try:
            if path == "/api/projects":
                return self.send_json(create_project(body.get("name", ""), body.get("path", "")))
            if path == "/api/notify":
                n = notify_cfg()
                for k in ("type", "ntfy_server", "ntfy_topic", "bark_server", "bark_key", "base_url"):
                    if k in body:
                        n[k] = str(body[k] or "").strip()
                if "always" in body:
                    n["always"] = bool(body["always"])
                if "webpush" in body:
                    n["webpush"] = bool(body["webpush"])
                if n["type"] not in ("", "ntfy", "bark"):
                    raise ValueError("通知方式只能是 ntfy 或 Bark")
                CFG["notify"] = n
                save_config()
                return self.send_json(n)
            if path == "/api/push/subscribe":
                sub = body.get("subscription") or {}
                if not str(sub.get("endpoint", "")).startswith("https://"):
                    raise ValueError("订阅信息不对")
                subs = [x for x in push_subs() if x.get("endpoint") != sub["endpoint"]]
                subs.append({"endpoint": sub["endpoint"], "keys": sub.get("keys") or {}, "ua": body.get("ua", "")[:120], "t": time.time()})
                save_push_subs(subs[-10:])
                n = notify_cfg()
                n["webpush"] = True
                CFG["notify"] = n
                save_config()
                return self.send_json({"ok": True, "subs": len(subs[-10:])})
            if path == "/api/push/unsubscribe":
                save_push_subs([])
                n = notify_cfg()
                n["webpush"] = False
                CFG["notify"] = n
                save_config()
                return self.send_json({"ok": True})
            if path == "/api/https/enable":
                return self.send_json(https_enable())
            if path == "/api/https/disable":
                return self.send_json(https_disable())
            if path == "/api/asr":
                return self.send_json({"text": asr_transcribe(body.get("data", ""), body.get("lang", ""))})
            if path == "/api/asr/warm":
                return self.send_json(asr_warm())
            if path == "/api/asr/config":
                if "asr_token" in body:
                    CFG["asr_token"] = str(body["asr_token"] or "").strip()
                if body.get("asr_url"):
                    CFG["asr_url"] = str(body["asr_url"]).strip()
                save_config()
                return self.send_json({"ok": True})
            if path == "/api/notify/test":
                r = send_notify("AgentHub 测试通知", "能收到这条，说明通知设置好了。", "", force=True)
                if r != "ok":
                    raise ValueError(r)
                return self.send_json({"ok": True})
            if path == "/api/import":
                src = body.get("source")
                res = {}
                for c in (body.get("convs") or [])[:50]:
                    try:
                        r = import_conv(src, c)
                    except Exception as e:
                        log("导入出错", e)
                        r = "error"
                    res[r] = res.get(r, 0) + 1
                return self.send_json({"ok": True, "result": res})
            if path == "/api/import/status":
                return self.send_json(sync_report(body))
            if path == "/api/sync/antigravity":
                return self.send_json(sync_antigravity())
            if path == "/api/sync/fetch_ext":
                return self.send_json(ensure_extension(force=True))
            if path == "/api/wake/config":
                w = CFG.setdefault("wake", {"url": "", "no_sleep": False})
                if "url" in body:
                    w["url"] = str(body.get("url") or "").strip()[:500]
                if "no_sleep" in body:
                    w["no_sleep"] = bool(body["no_sleep"])
                save_config()
                return self.send_json({"ok": True, "wake": w})
            if path == "/api/sync/config":
                c = CFG.setdefault("sync", {})
                for k in ("claude", "chatgpt", "antigravity"):
                    if k in body:
                        c[k] = bool(body[k])
                if isinstance(body.get("chatgpt_projects"), list):
                    c["chatgpt_projects"] = [str(x).strip()[:200] for x in body["chatgpt_projects"] if str(x).strip()][:20]
                if body.get("interval_min"):
                    c["interval_min"] = max(10, min(360, int(body["interval_min"])))
                save_config()
                return self.send_json(sync_status())
            if path == "/api/update/install":
                return self.send_json(install_from_github())
            if path == "/api/update/rollback":
                return self.send_json(rollback())
            if path == "/api/update/config":
                u = CFG.setdefault("update", {})
                if "auto" in body:
                    u["auto"] = bool(body["auto"])
                save_config()
                if u.get("auto"):
                    def now_check():
                        try:
                            st = check_update()
                            if st["has_new"] and not busy():
                                notify_async("AgentHub 已自动更新到 v" + st["latest"], (st["notes"] or "")[:200], force=True)
                                time.sleep(3)
                                install_from_github()
                        except Exception as e:
                            log("自动更新失败", e)
                    threading.Thread(target=now_check, daemon=True).start()
                return self.send_json(update_status())
            if path == "/api/storage/migrate":
                return self.send_json(storage_migrate())
            if path == "/api/siri":
                return self.send_json(siri_ask(body))
            if path == "/api/share":
                return self.send_json(share_in(body))
            if path == "/api/schedules":
                s = sched_save(body)
                broadcast({"type": "schedules"})
                return self.send_json({"item": s, "list": sched_list()})
            if path == "/api/schedules/delete":
                CFG["schedules"] = [x for x in CFG.get("schedules") or [] if x.get("id") != body.get("id")]
                save_config()
                return self.send_json({"list": sched_list()})
            if path == "/api/schedules/toggle":
                for x in CFG.get("schedules") or []:
                    if x.get("id") == body.get("id"):
                        x["enabled"] = bool(body.get("enabled"))
                        x["next"] = sched_next(x, time.time()) if x["enabled"] else x.get("next", 0)
                save_config()
                return self.send_json({"list": sched_list()})
            if path == "/api/schedules/run":
                x = next((x for x in CFG.get("schedules") or [] if x.get("id") == body.get("id")), None)
                if not x:
                    raise ValueError("没有这个定时任务")
                t = sched_run(x, manual=True)
                return self.send_json({"task": public_task(t), "list": sched_list()})
            if path == "/api/siri/config":
                if body.get("agent") in ("claude", "codex", "agy"):
                    CFG["siri_agent"] = body["agent"]
                if "checkpoints" in body:
                    CFG["checkpoints"] = bool(body["checkpoints"])
                save_config()
                return self.send_json({"ok": True})
            if path == "/api/failover":
                if "auto" in body:
                    CFG["auto_failover"] = bool(body.get("auto"))
                if isinstance(body.get("order"), list):
                    order = [a for a in body["order"] if a in ("claude", "codex", "agy")]
                    CFG["fallback_order"] = order + [a for a in ("claude", "codex", "agy") if a not in order]
                if body.get("clear") in ("claude", "codex", "agy"):
                    clear_exhausted(body["clear"])
                save_config()
                broadcast({"type": "quota", "quota": quota_snapshot()})
                return self.send_json(quota_snapshot())
            if path == "/api/memory/auto":
                CFG["auto_memory"] = bool(body.get("auto"))
                save_config()
                write_prompt_files()
                return self.send_json({"ok": True})
            if path == "/api/memory":
                text = str(body.get("text") or "")[:20000]
                if body.get("project"):
                    write_project_memory(body["project"], text)
                else:
                    CFG["memory"] = text
                    save_config()
                    write_prompt_files()
                return self.send_json({"ok": True})
            if path == "/api/projects/delete":
                return self.send_json(delete_project(body.get("name", ""), bool(body.get("with_folder"))))
            if path == "/api/selfupdate":
                if any(t["status"] in ("running", "waiting", "starting") for t in TASKS.values()):
                    raise ValueError("还有对话在运行，等它们结束或停止后再更新")
                return self.send_json(self_update(body.get("data", "")))
            if path == "/api/upload":
                kind = "file" if body.get("kind") == "file" else "image"
                return self.send_json({"id": save_upload(body.get("name", ""), body.get("data", ""), kind), "name": body.get("name", "")})
            if path == "/api/tasks":
                agent = body.get("agent")
                if agent not in ("claude", "codex", "agy") and not body.get("compare") and not body.get("flow"):
                    raise ValueError("请选择 Claude、Codex 或 Gemini")
                prompt = (body.get("prompt") or "").strip()
                if not prompt and (body.get("images") or body.get("files")):
                    prompt = "请看附件。"
                if not prompt:
                    raise ValueError("内容不能为空")
                if body.get("compare"):
                    return self.send_json(create_compare(body, prompt))
                if body.get("flow"):
                    return self.send_json(create_flow(body, prompt))
                kind = "chat" if body.get("kind") == "chat" else "work"
                if kind == "chat":
                    project, cwd, mode = "聊天", chat_dir(), "plan"
                else:
                    project = body.get("project") or ""
                    cwd = resolve_project(project)
                    if not cwd:
                        raise ValueError("找不到这个项目文件夹：" + project)
                    mode = body.get("mode") or "edits"
                t = new_task(agent, safe_arg(body.get("model")), safe_arg(body.get("effort")),
                             project, cwd, mode, prompt, kind)
                if body.get("voice"):
                    t["title"] = "Siri：" + t["title"]
                    start_turn(t, VOICE_HINT + prompt, None, body.get("images") or [], body.get("files") or [], shown=prompt)
                else:
                    start_turn(t, prompt, None, body.get("images") or [], body.get("files") or [])
                return self.send_json(public_task(t))
            if path.startswith("/api/tasks/"):
                parts = path.split("/")
                tid = parts[3]
                action = parts[4] if len(parts) > 4 else ""
                t = TASKS.get(tid)
                if not t:
                    return self.send_json({"error": "没有这个任务"}, 404)
                if action == "message":
                    prompt = (body.get("prompt") or "").strip()
                    if not prompt and (body.get("images") or body.get("files")):
                        prompt = "请看附件。"
                    if not prompt:
                        raise ValueError("内容不能为空")
                    want = body.get("agent")
                    if want in ("claude", "codex", "agy") and want != t["agent"] and not t.get("flow"):
                        switch_in_place(t, want)
                    if body.get("effort") is not None:
                        t["effort"] = safe_arg(body.get("effort"))
                    if body.get("model") is not None:
                        t["model"] = safe_arg(body.get("model"))
                    if body.get("voice"):
                        start_turn(t, VOICE_HINT + prompt, body.get("mode"), body.get("images") or [], body.get("files") or [], shown=prompt)
                    else:
                        start_turn(t, prompt, body.get("mode"), body.get("images") or [], body.get("files") or [])
                    return self.send_json(public_task(t))
                if action == "handback":
                    with LOCK:
                        t["handback_upto"] = len(t["events"])
                        mark_dirty(t)
                    return self.send_json({"ok": True})
                if action == "undo":
                    return self.send_json(task_undo(t, int(body.get("i", -1))))
                if action == "commit":
                    return self.send_json(git_commit(t, body.get("message") or "", bool(body.get("push"))))
                if action == "handoff":
                    return self.send_json(handoff(t, body.get("agent"), (body.get("prompt") or "").strip(),
                                                  body.get("images") or [], body.get("files") or []))
                if action == "edit":
                    prompt = (body.get("prompt") or "").strip()
                    if not prompt and not body.get("images") and not body.get("files"):
                        raise ValueError("内容不能为空")
                    return self.send_json(edit_message(t, int(body.get("i", -1)), prompt or "请看附件。",
                                                       body.get("images") or [], body.get("files") or []))
                if action == "rename":
                    title = " ".join((body.get("title") or "").split())[:80]
                    if not title:
                        raise ValueError("名字不能为空")
                    t["title"] = title
                    t["renamed"] = True
                    set_status(t, t["status"])
                    return self.send_json(public_task(t))
                if action == "stop":
                    stop_task(t)
                    return self.send_json({"ok": True})
                if action == "approve":
                    ok = answer_approval(t, body.get("req", ""), bool(body.get("allow")), bool(body.get("always")))
                    return self.send_json({"ok": ok})
                if action == "delete":
                    if t["status"] in ("running", "waiting", "starting"):
                        raise ValueError("任务还在运行，先停止再删除")
                    with LOCK:
                        TASKS.pop(tid, None)
                        _dirty.discard(tid)
                    try:
                        os.remove(os.path.join(TASK_DIR, tid + ".json"))
                    except FileNotFoundError:
                        pass
                    broadcast({"type": "deleted", "task": tid})
                    return self.send_json({"ok": True})
            if path == "/api/rescan":
                detect_tools()
                write_hook_settings()
                return self.send_json({"ok": True, "agents": TOOLS})
        except (ValueError, RuntimeError) as e:
            return self.send_json({"error": str(e)}, 400)
        except Exception as e:
            log("请求出错", traceback.format_exc())
            return self.send_json({"error": f"服务出错：{e}"}, 500)
        return self.send_json({"error": "not found"}, 404)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = not IS_WIN


# ---------------------------------------------------------------- 启动

CFG = {}
HOOK_SECRET = secrets.token_hex(16)


def main():
    global CFG
    os.makedirs(DATA_DIR, exist_ok=True)
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 2_000_000:
            os.replace(LOG_PATH, LOG_PATH + ".old")
    except Exception:
        pass
    CFG = load_config()
    if "--show-url" in sys.argv:
        print(CFG["token"])
        return
    log(f"AgentHub {VERSION} 启动中，数据目录 {DATA_DIR}")
    write_hook_settings()
    write_prompt_files()
    detect_tools()
    load_tasks()
    load_quota()
    threading.Thread(target=saver_loop, daemon=True).start()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    threading.Thread(target=cleanup_old_logs, daemon=True).start()
    threading.Thread(target=auto_migrate, daemon=True).start()
    threading.Thread(target=update_loop, daemon=True).start()
    threading.Thread(target=sync_watchdog, daemon=True).start()
    threading.Thread(target=ensure_extension_bg, daemon=True).start()
    threading.Thread(target=antigravity_loop, daemon=True).start()
    threading.Thread(target=neon_watch, daemon=True).start()
    threading.Thread(target=detect_macs, daemon=True).start()
    threading.Thread(target=keep_awake_loop, daemon=True).start()
    threading.Thread(target=ensure_game_shortcuts, daemon=True).start()
    threading.Thread(target=lambda: (time.sleep(30), build_usage(True)), daemon=True).start()
    srv = None
    for attempt in range(30):
        try:
            srv = Server((CFG.get("host", "0.0.0.0"), int(CFG["port"])), Handler)
            break
        except OSError as e:
            log(f"端口 {CFG['port']} 暂时用不了（{e}），5 秒后重试")
            time.sleep(5)
    if not srv:
        log("端口一直被占用，退出")
        sys.exit(1)
    log(f"已在端口 {CFG['port']} 上运行。手机打开 http://<这台电脑的 Tailscale 地址>:{CFG['port']}/#k={CFG['token']}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
