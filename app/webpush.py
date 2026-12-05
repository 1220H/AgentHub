# -*- coding: utf-8 -*-
"""
纯 Python 的 Web Push（VAPID，无内容推送）。
不需要安装任何第三方库：P-256 椭圆曲线签名用整数运算实现。

推送不带内容，手机收到后由 service worker 回来取最新一条通知的标题和正文再显示，
这样就不需要实现消息加密（那部分需要 AES-GCM，标准库没有）。
"""
import base64
import hashlib
import json
import os
import secrets
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

# ---- P-256 曲线参数
P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
A = P - 3
B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
     0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _inv(x, m):
    return pow(x, m - 2, m)


# 雅可比坐标，避免每一步都求逆
def _jdouble(Pt):
    X, Y, Z = Pt
    if Y == 0:
        return (0, 0, 0)
    YY = Y * Y % P
    S = 4 * X * YY % P
    M = (3 * X * X + A * pow(Z, 4, P)) % P
    X3 = (M * M - 2 * S) % P
    Y3 = (M * (S - X3) - 8 * YY * YY) % P
    Z3 = 2 * Y * Z % P
    return (X3, Y3, Z3)


def _jadd(P1, P2):
    if P1[2] == 0:
        return P2
    if P2[2] == 0:
        return P1
    X1, Y1, Z1 = P1
    X2, Y2, Z2 = P2
    Z1Z1 = Z1 * Z1 % P
    Z2Z2 = Z2 * Z2 % P
    U1 = X1 * Z2Z2 % P
    U2 = X2 * Z1Z1 % P
    S1 = Y1 * Z2 * Z2Z2 % P
    S2 = Y2 * Z1 * Z1Z1 % P
    if U1 == U2:
        return _jdouble(P1) if S1 == S2 else (0, 0, 0)
    H = (U2 - U1) % P
    R = (S2 - S1) % P
    HH = H * H % P
    HHH = H * HH % P
    V = U1 * HH % P
    X3 = (R * R - HHH - 2 * V) % P
    Y3 = (R * (V - X3) - S1 * HHH) % P
    Z3 = H * Z1 * Z2 % P
    return (X3, Y3, Z3)


def _mul(k, pt=G):
    R = (0, 0, 0)
    Q = (pt[0], pt[1], 1)
    while k:
        if k & 1:
            R = _jadd(R, Q)
        Q = _jdouble(Q)
        k >>= 1
    if R[2] == 0:
        return None
    zi = _inv(R[2], P)
    return (R[0] * zi * zi % P, R[1] * zi * zi * zi % P)


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64u_dec(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def gen_key():
    d = secrets.randbelow(N - 1) + 1
    x, y = _mul(d)
    pub = b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")
    return {"d": hex(d), "pub": b64u(pub)}


def sign(d, msg):
    z = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    while True:
        k = secrets.randbelow(N - 1) + 1
        x, _ = _mul(k)
        r = x % N
        if r == 0:
            continue
        s = _inv(k, N) * (z + r * d) % N
        if s == 0:
            continue
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def verify(pub_b64u, msg, sig):
    pub = b64u_dec(pub_b64u)
    Q = (int.from_bytes(pub[1:33], "big"), int.from_bytes(pub[33:65], "big"))
    r = int.from_bytes(sig[:32], "big")
    s = int.from_bytes(sig[32:], "big")
    z = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    w = _inv(s, N)
    p1 = _mul(z * w % N)
    p2 = _mul(r * w % N, Q)
    J = _jadd((p1[0], p1[1], 1), (p2[0], p2[1], 1))
    zi = _inv(J[2], P)
    return (J[0] * zi * zi % P) % N == r


def load_or_create(path):
    try:
        with open(path, encoding="utf-8") as f:
            k = json.load(f)
            if k.get("d") and k.get("pub"):
                return k
    except Exception:
        pass
    k = gen_key()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(k, f)
    return k


def vapid_header(key, endpoint, sub="https://github.com/1220H/AgentHub"):
    u = urlparse(endpoint)
    aud = f"{u.scheme}://{u.netloc}"
    head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = b64u(json.dumps({"aud": aud, "exp": int(time.time()) + 12 * 3600, "sub": sub}, separators=(",", ":")).encode())
    unsigned = f"{head}.{claims}".encode()
    sig = sign(int(key["d"], 16), unsigned)
    return f"vapid t={head}.{claims}.{b64u(sig)}, k={key['pub']}"


def send(key, sub, ttl=3600):
    """发一条无内容推送。返回 (状态码, 说明)。404/410 表示这个订阅失效了。"""
    endpoint = sub["endpoint"]
    req = urllib.request.Request(endpoint, data=b"", method="POST", headers={
        "Authorization": vapid_header(key, endpoint),
        "TTL": str(ttl),
        "Urgency": "high",
        "Content-Length": "0",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, "ok"
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:300]
    except Exception as e:
        if "CERTIFICATE_VERIFY_FAILED" in str(e) and os.name == "nt":
            # Windows 的证书库里缺苹果推送服务器的根证书时，Python 不会自己去下载。
            # 系统自带的 curl.exe 走 Windows 自己的验证，会自动补上缺的根证书（之后 Python 也能用）。
            return send_with_curl(req)
        return 0, str(e)


def send_with_curl(req):
    import shutil, subprocess, tempfile
    curl = shutil.which("curl.exe") or os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "curl.exe")
    if not os.path.isfile(curl):
        return 0, "证书验证失败，而且找不到 curl.exe"
    out = os.path.join(tempfile.gettempdir(), "agenthub_push_resp.txt")
    cmd = [curl, "-s", "-S", "-X", "POST", "--max-time", "20", "-o", out, "-w", "%{http_code}", "--data-binary", ""]
    for k, v in req.header_items():
        if k.lower() != "content-length":
            cmd += ["-H", "%s: %s" % (k, v)]
    cmd.append(req.full_url)
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=30, **({"creationflags": 0x08000000} if os.name == "nt" else {}))
        code = int((p.stdout or b"0").decode().strip() or 0)
        body = ""
        try:
            with open(out, encoding="utf-8", errors="replace") as f:
                body = f.read()[:300]
        except Exception:
            pass
        if 200 <= code < 300:
            return code, "ok"
        return code, (body or p.stderr.decode("utf-8", "replace"))[:300]
    except Exception as e:
        return 0, "curl 失败：%s" % e
