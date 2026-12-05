# -*- coding: utf-8 -*-
"""
Claude Code 的 PermissionRequest 钩子。
Claude 想做一件需要批准的事时会运行这个脚本：脚本把请求转给 AgentHub，
等你在手机上点“允许”或“拒绝”，再把结果告诉 Claude。
"""
import json
import os
import sys
import urllib.request


def answer(decision):
    out = {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.stdout.flush()


def main():
    raw = sys.stdin.buffer.read()
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except Exception:
        payload = {}
    task = os.environ.get("AGENTHUB_TASK")
    if not task:
        # 不是从 AgentHub 启动的（比如你自己在终端里用 claude），什么都不管，按正常流程走
        return
    port = os.environ.get("AGENTHUB_PORT", "8790")
    secret = os.environ.get("AGENTHUB_SECRET", "")
    timeout = float(os.environ.get("AGENTHUB_TIMEOUT", "580")) + 30
    body = json.dumps({"task": task, "payload": payload}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/hook/permission",
        data=body,
        headers={"Content-Type": "application/json", "X-Hook-Secret": secret},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            decision = json.loads(resp.read().decode("utf-8"))
        if decision.get("behavior") not in ("allow", "deny"):
            decision = {"behavior": "deny", "message": "AgentHub 返回了看不懂的结果"}
    except Exception as e:
        decision = {"behavior": "deny", "message": f"连不上 AgentHub，已拒绝：{e}"}
    answer(decision)


if __name__ == "__main__":
    main()
