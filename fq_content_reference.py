#!/usr/bin/env python3
"""番茄小说 App 正文接口参考实现（自写，2026-11-27 实测通过）。

协议（按公开项目 hesan1232/fanqie.koplugin 的 reading 协议自写实现）：
  设备注册（log.snssdk.com）→ registerkey 换章节密钥 v1_key
  → batch_full 拉单章密文 → 本地 AES 解密 → 明文正文。
  与段评（fq_sign_reference.py）共用同一套设备身份与四神签名。

关键结论（实测）：
  - App 接口返回的不是明文，是 AES 加密的密文（crypt_status=0），必须用
    v1_key 在本地解密；解密后是标准明文中文，不含 PUA 字体加密字符。
  - 但解密是标准 AES-CBC，不用下载字体文件、不用建 362 字映射表，
    比 SSR+字体解密路线简单；v1_key 同一设备长期有效（插件按 7 天软过期缓存）。
  - 正文是 HTML：<article> 内每段一个 <p idx="N" p_idx="40000"><blk p_idx="N">…，
    idx / blk p_idx 就是段评的 para_index；部分章节在每段之间插空 <p></p>
    占位段（无 idx 属性），抽段落时跳过空段即可；SSR 段落序号与此一一对应。

用法：
    python3 fq_content_reference.py <book_id> <item_id>
    # 例：python3 fq_content_reference.py 6569998018232192008 6570539844882137603
    # 输出章节标题与每段正文（para_index: 文本），并打印 PUA 残留统计。
依赖：fq_sign_reference.py（同目录，设备注册与四神签名）、requests、
      openssl 命令行（AES-CBC 解密）。首次运行自动注册设备并保存到 fq_device.json
      （与 fq_sign_reference.py 同目录，可用 FQ_DEVICE_FILE 改路径）。
个人使用，请勿批量抓取；不要把 cookie/token/密钥/设备身份提交到仓库。
"""
import base64
import gzip
import json
import os
import re
import secrets
import subprocess
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fq_sign_reference as FQ  # noqa: E402

HARDCODED_KEY = bytes.fromhex("ac25c67ddd8f38c1b37a2348828e222e")

# ---------------------------------------------------------------- AES（openssl 命令行）

def aes_cbc_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    bits = {16: 128, 24: 192, 32: 256}[len(key)]
    p = subprocess.run(
        ["openssl", "enc", "-d", f"-aes-{bits}-cbc",
         "-K", key.hex(), "-iv", iv.hex()],
        input=data, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"openssl aes-{bits} decrypt failed: " + p.stderr.decode())
    return p.stdout


# ---------------------------------------------------------------- registerkey

def le64(n) -> bytes:
    return int(n).to_bytes(8, "little")


def build_register_content(device_id, user_id=0) -> str:
    """payload = LE64(device_id) || LE64(user_id)，AES-CBC(HARDCODED_KEY) 加密，
    iv 为 16 位 ASCII hex 字符；返回 base64(iv_ascii + 密文)。"""
    iv_text = secrets.token_hex(8)  # 16 个 hex 字符
    payload = le64(device_id) + le64(user_id)
    ct = FQ.aes_cbc_encrypt(payload, HARDCODED_KEY, iv_text.encode())
    return base64.b64encode(iv_text.encode() + ct).decode()


def decrypt_server_key(b64: str) -> str:
    """服务端返回的 key：base64(IV(16字节) || AES-CBC(HARDCODED_KEY) 密文)，
    解密后为 v1_key（实测 16 字节，32 hex 字符）。"""
    raw = base64.b64decode(b64)
    if len(raw) < 17:
        raise ValueError("encrypted key too short")
    pt = aes_cbc_decrypt(raw[16:], HARDCODED_KEY, raw[:16])
    return pt.hex().upper()


def register_key(device) -> str:
    """POST /reading/crypt/registerkey 换取 v1_key（同一设备长期有效）。"""
    body = {"content": build_register_content(device["device_id"], 0), "keyver": 1}
    r = FQ.signed_call("POST", "/reading/crypt/registerkey", device, body=body)
    r.raise_for_status()
    d = r.json()
    if d.get("code") != 0:
        raise RuntimeError(f"registerkey 失败: {d}")
    key_b64 = (d.get("data") or {}).get("key")
    if not key_b64:
        raise RuntimeError("registerkey 未返回 data.key")
    return decrypt_server_key(key_b64)


# ---------------------------------------------------------------- batch_full

def batch_full(device, book_id, item_id) -> dict:
    """GET /reading/reader/batch_full/v 拉单章密文，返回章节 item dict。"""
    r = FQ.signed_call(
        "GET", "/reading/reader/batch_full/v", device,
        extra_query={"item_ids": str(item_id), "key_register_ts": "0",
                     "book_id": str(book_id), "req_type": "1"})
    r.raise_for_status()
    d = r.json()
    if d.get("code") != 0:
        raise RuntimeError(f"batch_full 失败: {d}")
    data = d.get("data") or {}
    item = data.get(str(item_id)) or data.get(item_id)
    if isinstance(item, list) and item:
        item = item[0]
    if not isinstance(item, dict):
        raise RuntimeError("batch_full 无章节数据")
    return item


def decrypt_content(b64: str, v1_key_hex: str) -> bytes:
    """章节密文：base64(IV(16字节) || AES-CBC(v1_key) 密文)。"""
    raw = base64.b64decode(b64)
    if len(raw) < 17:
        raise ValueError("encrypted content too short")
    key = bytes.fromhex(v1_key_hex.lower())
    return aes_cbc_decrypt(raw[16:], key, raw[:16])


def maybe_decompress(data: bytes, compress_status=0) -> bytes:
    if not data:
        return data
    if data[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(data)
        except Exception:
            return data
    if data[:1] == b"\x78":
        try:
            return zlib.decompress(data)
        except Exception:
            return data
    if compress_status and int(compress_status) > 0:
        try:
            return zlib.decompress(data, -15)
        except Exception:
            return data
    return data


def decode_chapter_item(item: dict, v1_key: str) -> str:
    """解出章节正文 HTML。crypt_status==0 表示密文（需 v1_key 解密），
    否则内容本身就是明文；再按 compress_status / 魔数解压。"""
    content_str = item.get("content") or item.get("origin_content") or ""
    if content_str == "" or content_str == "Invalid":
        return ""
    crypt_status = int(item.get("crypt_status") or 0)
    compress_status = int(item.get("compress_status") or 0)
    if crypt_status == 0 and v1_key:
        raw = decrypt_content(content_str, v1_key)
    else:
        raw = content_str.encode()
    return maybe_decompress(raw, compress_status).decode("utf-8", errors="replace")


# ---------------------------------------------------------------- 段落抽取

P_RE = re.compile(r"<p([^>]*)>(.*?)</p>", re.S)
IDX_RE = re.compile(r'idx="(\d+)"')


def extract_paragraphs(html: str):
    """返回 [(para_index, 文本)]。para_index 取 <p idx="N">（即段评的 para_index）；
    无 idx 的空 <p></p> 是占位段，直接跳过。"""
    out = []
    seq = 0
    for m in P_RE.finditer(html):
        attrs, inner = m.group(1), m.group(2)
        text = re.sub(r"<[^>]+>", "", inner).strip()
        if not text:
            continue  # 空占位段
        im = IDX_RE.search(attrs)
        idx = int(im.group(1)) if im else seq
        out.append((idx, text))
        seq += 1
    return out


def pua_count(text: str) -> int:
    return sum(1 for ch in text if 0xE000 <= ord(ch) <= 0xF8FF)


# ---------------------------------------------------------------- 入口

def fetch_chapter(device, v1_key, book_id, item_id):
    """拉一章并解密，返回 (title, [(para_index, 文本)])。"""
    item = batch_full(device, book_id, item_id)
    html = decode_chapter_item(item, v1_key)
    return item.get("title", ""), extract_paragraphs(html)


def main():
    if len(sys.argv) < 3:
        print("用法: python3 fq_content_reference.py <book_id> <item_id>",
              file=sys.stderr)
        return 2
    book_id, item_id = sys.argv[1], sys.argv[2]
    device = FQ.load_device()
    v1_key = register_key(device)
    print(f"v1_key 就绪（{len(v1_key)} hex 字符）")
    title, paras = fetch_chapter(device, v1_key, book_id, item_id)
    full = "\n".join(t for _, t in paras)
    print(f"章节：{title}  段落数：{len(paras)}  PUA 残留：{pua_count(full)}")
    for idx, text in paras:
        print(f"[{idx}] {text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
