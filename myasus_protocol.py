# -*- coding: utf-8 -*-
"""
MyASUS 兑换协议客户端  myasus_protocol.py
=========================================

复现 MyASUS 客户端调用 ASUS 兑换后端的那一层：
    POST {base}/Redemption/Event/ActivityList   查这台设备能领什么券（只读）
    POST {base}/Member/Token                    用 member ticket 换短期 token（配额很窄）
    POST {base}/Redemption/Event/Redeem         提交兑换（要 token + CheckNumber）

信封格式（X-AST-Crypto-Version: 2）
    Authorization: basic base64(CallerID:CallerPW)   ← 由 KVBox 密文派生的密钥解出
    body = {
        Content : base64(AES-GCM 密文去掉末尾 16 字节 tag),
        Data    : base64(RSA-OAEP-SHA256(base64(aes_key))),
        Nonce   : base64(12 字节随机),
        Tag     : base64(密文最后 16 字节),
        Timestamp: unix 秒
    }
    响应同样是 {Content, Nonce, Tag}，用同一个 aes_key 解。

CallerID / CallerPW / RSA 公钥 都在客户端二进制里，用 KVBox 混淆表 + 内嵌 AES-CBC 密文
派生出来。这些常量不在本仓库里：放到 kv_extract.json（见 kv_extract.example.json），
自己从本机 MyASUS 安装目录提取。仓库 .gitignore 已经挡住了它。

用法
----
    python myasus_protocol.py probe --sn SN --model MODEL [--proxy http://127.0.0.1:7897]
    python myasus_protocol.py token --ticket TICKET
    python myasus_protocol.py redeem --sn SN --model MODEL --cn CN --token TOKEN [--event Gemini_AI_Pro]

返回码速查
    Result 1  → 有资格、未兑换
    Result 11 → 这台 SN 不在活动名单（地区/机型不符）
    Result 23 → 机型字符串不对
    Result 25 → 后端忙/处理失败，放慢再试
    RedeemState 1 = 可兑换；2/3 = 已兑换或锁定
    HTTP 429  → Member/Token 限流，停 10–30 分钟
"""
import argparse
import base64
import json
import os
import re
import sys
import time

BASES = [
    "https://asc-appservice-01.asus.com:8020/api",
    "https://asc-hk-test-01.asus.com:17333/api",
]
PATH_ACTIVITY = "/Redemption/Event/ActivityList"
PATH_TOKEN = "/Member/Token"
PATH_REDEEM = "/Redemption/Event/Redeem"
PATH_OWNERSHIP = ("https://demeter.asus.com/WSC/VIPServiceV2/ProductInfo/"
                  "GetOwnershipOnly")
CONTENT_JWT = ("https://dlcdnets.asus.com/pub/ASUS/APService/Notebook/Redemption/"
               "MyASUS/{event}/Content.jwt")

HERE = os.path.dirname(os.path.abspath(__file__))
_KV_CFG = os.path.join(HERE, "config", "kv_extract.json")
KV_FILE = _KV_CFG if os.path.exists(_KV_CFG) else os.path.join(HERE, "kv_extract.json")

EVENT_PRO = "Gemini_AI_Pro"
EVENT_PLUS = "Google_AI_Plus"


# ------------------------------------------------------------------ kvbox
def kv_get(kv_key, app_name, secret_b64):
    """
    KVBox 派生：用 app_name 的字符和当索引，从混淆表里拼出 AES 的 iv/key，
    再解内嵌的 base64 密文，得到 {'Id': CallerID, 'Key': CallerPW}。
    """
    h = sum(ord(c) for c in app_name) % 8
    s = kv_key[h]
    pos = h
    for i in range(14, 0, -1):
        pos += i
        s += kv_key[pos]
    s += kv_key[pos + 1]

    raw = s.encode("utf-8")
    iv = bytearray(16)
    if len(raw) >= 16:
        iv[:] = raw[:16]
    else:
        for i in range(16):
            iv[i] = raw[i % len(raw)]
    key = bytes(iv[(31 - j) % 16] for j in range(32))

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    ct = base64.b64decode(secret_b64)
    dec = Cipher(algorithms.AES(key), modes.CBC(bytes(iv))).decryptor()
    pt = dec.update(ct) + dec.finalize()
    pt = pt[:-pt[-1]]
    obj = json.loads(pt.decode("utf-8"))
    return obj["Id"], obj["Key"]


def rsa_from_xml(xml):
    from cryptography.hazmat.primitives.asymmetric import rsa
    m = re.search(r"<Modulus>([^<]+)</Modulus>", xml)
    e = re.search(r"<Exponent>([^<]+)</Exponent>", xml)
    if not m or not e:
        raise ValueError("RSAKeyValue 里找不到 Modulus/Exponent")
    n = int.from_bytes(base64.b64decode(m.group(1)), "big")
    ee = int.from_bytes(base64.b64decode(e.group(1)), "big")
    return rsa.RSAPublicNumbers(ee, n).public_key()


def load_kv(path=KV_FILE):
    if not os.path.exists(path):
        raise SystemExit(
            "缺少 %s\n"
            "这个文件放 ASUS 客户端里的 KVBox 混淆表 / 内嵌密文 / RSA 公钥，"
            "结构见 kv_extract.example.json。\n"
            "从本机 MyASUS 安装目录自己提取后再跑；它已被 .gitignore 挡住，不会进仓库。"
            % path)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ------------------------------------------------------------------ envelope
def seal(secret_b64, rsa_xml, app_name, kv, payload, base=BASES[0], path="", token=None,
         proxy=None, timeout=30):
    import requests
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives import hashes

    caller_id, caller_pw = kv_get(kv["kvbox_key"], app_name, secret_b64)
    aes_key = os.urandom(32)
    nonce = os.urandom(12)

    plain = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    blob = AESGCM(aes_key).encrypt(nonce, plain.encode("utf-8"), None)
    ct, tag = blob[:-16], blob[-16:]

    pub = rsa_from_xml(rsa_xml)
    data = base64.b64encode(pub.encrypt(
        base64.b64encode(aes_key),
        padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),
                     algorithm=hashes.SHA256(), label=None))).decode()

    body = {
        "Content": base64.b64encode(ct).decode(),
        "Data": data,
        "Nonce": base64.b64encode(nonce).decode(),
        "Tag": base64.b64encode(tag).decode(),
        "Timestamp": int(time.time()),
    }
    headers = {
        "Authorization": "basic " + base64.b64encode(
            (caller_id + ":" + caller_pw).encode("iso-8859-1")).decode(),
        "X-AST-Crypto-Version": "2",
        "Content-Type": "application/json",
        "User-Agent": "MyASUS/4.0.82.0",
    }
    if token:
        headers["Authorization"] = headers["Authorization"]
        headers["token"] = token
    proxies = {"http": proxy, "https": proxy} if proxy else None
    url = base.rstrip("/") + path
    try:
        r = requests.post(url, json=body, headers=headers, proxies=proxies, timeout=timeout)
    except requests.RequestException as exc:
        return {"http": 0, "url": url, "raw": repr(exc), "network_error": repr(exc)}

    out = {"http": r.status_code, "url": url, "raw": r.text[:800]}
    try:
        j = r.json()
    except Exception:
        return out
    if all(k in j for k in ("Content", "Nonce", "Tag")):
        try:
            c = base64.b64decode(j["Content"])
            n = base64.b64decode(j["Nonce"])
            t = base64.b64decode(j["Tag"])
            dec = AESGCM(aes_key).decrypt(n, c + t, None)
            out["json"] = json.loads(dec.decode("utf-8"))
        except Exception as e:
            out["decrypt_error"] = repr(e)
    else:
        out["json"] = j
    return out


# ------------------------------------------------------------------ helpers
def classify(events):
    keys = [e.get("EventKey") for e in events if isinstance(e, dict)]
    if EVENT_PRO in keys:
        return "Pro (Google AI Pro 5TB)"
    if EVENT_PLUS in keys:
        return "Plus (Google AI Plus 400GB)"
    return "无券 / 不在名单"


def summarize(obj):
    events = obj.get("Events") or []
    keys = [{"event": e.get("EventKey"), "state": e.get("RedeemState"), "id": e.get("Id")}
            for e in events if isinstance(e, dict)]
    return {
        "Result": obj.get("Result"),
        "SN": obj.get("SN"),
        "Location": obj.get("Location"),
        "Events": keys,
        "券类型": classify(events),
    }


def cmd_probe(a):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
    kv = load_kv(a.kv)
    payload = {"SN": a.sn, "Model": a.model, "Project": "MyASUS"}
    res = seal(kv["commonvalidate_secret"], kv.get("commonredeem_rsa") or kv["commonvalidate_rsa"], "CommonValidate",
               kv, payload, base=a.base, path=PATH_ACTIVITY, proxy=a.proxy)
    print("HTTP %s  %s" % (res["http"], res["url"]))
    if "json" not in res:
        print("响应无法解包：%s" % res.get("raw"))
        return 1
    print(json.dumps(summarize(res["json"]), ensure_ascii=False, indent=2))
    if res["http"] == 429:
        print("→ 429：Member/Token 限流，换节点或等 10–30 分钟")
    return 0


def cmd_token(a):
    kv = load_kv(a.kv)
    if "member_token_secret" not in kv:
        print("kv_extract.json 缺少 member_token_secret / member_token_rsa")
        return 2
    payload = {"ticket": a.ticket, "project": "MyASUS"}
    res = seal(kv["member_token_secret"], kv["member_token_rsa"], "MemberToken",
               kv, payload, base=a.base, path=PATH_TOKEN, proxy=a.proxy)
    print("HTTP %s" % res["http"])
    print(json.dumps(res.get("json", res.get("raw")), ensure_ascii=False, indent=2))
    return 0


def cmd_redeem(a):
    import hashlib
    kv = load_kv(a.kv)
    tpm_hex = hashlib.sha256((a.sn or "MyASUS").encode("utf-8")).hexdigest().upper()
    payload = {
        "SN": a.sn, "TPM": tpm_hex, "EventKey": a.event, "Model": a.model,
        "Project": "MyASUS", "Cusid": a.cusid, "Email": a.email,
        "Lang": a.lang, "Reserved": None, "CheckNumber": a.cn,
    }
    res = seal(kv["commonvalidate_secret"], kv.get("commonredeem_rsa") or kv["commonvalidate_rsa"], "CommonRedeem",
               kv, payload, base=a.base, path=PATH_REDEEM, token=a.token, proxy=a.proxy)
    print("HTTP %s" % res["http"])
    print(json.dumps(res.get("json", res.get("raw")), ensure_ascii=False, indent=2))
    return 0


def cmd_content(a):
    import urllib.request
    url = CONTENT_JWT.format(event=a.event)
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            jwt = r.read().decode("utf-8", "ignore").strip()
    except Exception as e:
        print("拉取失败：%r" % (e,))
        return 1
    print("URL:", url, "长度", len(jwt))
    parts = jwt.split(".")
    if len(parts) >= 2:
        seg = parts[1] + "=" * (-len(parts[1]) % 4)
        try:
            claims = json.loads(base64.urlsafe_b64decode(seg).decode("utf-8"))
            print(json.dumps(claims, ensure_ascii=False, indent=2)[:4000])
        except Exception as e:
            print("claims 解析失败：%r" % (e,))
    return 0


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="MyASUS 兑换协议客户端")
    ap.add_argument("cmd", choices=["probe", "token", "redeem", "content"])
    ap.add_argument("--sn", default="")
    ap.add_argument("--model", default="")
    ap.add_argument("--kv", default=KV_FILE)
    ap.add_argument("--base", default=BASES[0])
    ap.add_argument("--proxy", default="")
    ap.add_argument("--ticket", default="")
    ap.add_argument("--token", default="")
    ap.add_argument("--cn", default="", help="CheckNumber，4 字符")
    ap.add_argument("--event", default=EVENT_PRO)
    ap.add_argument("--cusid", default="")
    ap.add_argument("--email", default="")
    ap.add_argument("--lang", default="en")
    a = ap.parse_args()

    if a.cmd in ("probe", "redeem") and not a.sn:
        print("--sn 必填")
        return 2
    if a.cmd == "probe":
        return cmd_probe(a)
    if a.cmd == "token":
        return cmd_token(a)
    if a.cmd == "redeem":
        return cmd_redeem(a)
    return cmd_content(a)


if __name__ == "__main__":
    sys.exit(main() or 0)
