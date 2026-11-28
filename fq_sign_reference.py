#!/usr/bin/env python3
"""番茄段评 commentapi 参考实现（自写，移植自公开 Lua 源码 fanqie.koplugin 的
fanqie/reading/sign.lua + crypto.lua + device.lua；2026-11-27 实测通过）。
个人使用，请勿批量抓取。
用法: python3 fq_sign_reference.py [item_id] [book_id]
首次运行自动注册设备身份并保存到 fq_device.json（与脚本同目录，可用 FQ_DEVICE_FILE 改路径）。
依赖: Python 3.11+（hashlib 含 sm3）、requests、openssl 命令行（AES-CBC）。
"""
import base64, hashlib, json, secrets, subprocess, sys, time
from urllib.parse import quote
import requests

MASK64 = (1 << 64) - 1
AID = 1967
LADON_AID = 3019
LICENSE_ID = 1611921764
SDK_VERSION_STR = "v04.04.05-ov-android"
SDK_VERSION = 134744640
SIGN_KEY = bytes.fromhex("ac1adaae95a7af94a5114ab3b3a97dd80050aa0a39314c40528caec95256c28c")
INNER_SALT = bytes([0xf2, 0x81, 0x61, 0x6f])
SIMON_Z = 0x3DC94C3A046D678B
HOST = "api5-normal-sinfonlinec.fqnovel.com"

# 设备身份：首次运行自动在 log.snssdk.com 注册并保存到 DEVICE_FILE；之后复用。
# 不要把 device_id/install_id 提交到公开仓库或发给别人——它是本机的设备身份。
import os
DEVICE_FILE = os.environ.get("FQ_DEVICE_FILE",
                             os.path.join(os.path.dirname(os.path.abspath(__file__)), "fq_device.json"))


def register_device(device_file=None):
    """按 fanqie.koplugin 的 device.lua 流程注册设备（无需签名），返回设备画像。
    device_file 为空时用模块默认 DEVICE_FILE；多用户模式下传每人的设备文件。"""
    import uuid
    now = int(time.time() * 1000) + secrets.randbelow(1000)
    cdid, openudid, clientudid = str(uuid.uuid4()), secrets.token_hex(8), str(uuid.uuid4())
    prof = {"channel": "43536163a", "version_code": "73733", "version_name": "7.3.7.33",
            "device_type": "P30", "device_brand": "HUAWEI", "language": "zh",
            "os_api": "31", "os_version": "12", "resolution": "1280*720", "dpi": "240",
            "host_abi": "arm64-v8a", "rom_version": "S643.217451.03386707",
            "cdid": cdid, "openudid": openudid, "clientudid": clientudid}
    qs = ("ac=wifi&channel=43536163a&aid=1967&app_name=novelapp&version_code=73733"
          "&version_name=7.3.7.33&device_platform=android&ssmix=a&device_type=P30"
          "&device_brand=HUAWEI&language=zh&os_api=31&os_version=12"
          f"&openudid={openudid}&manifest_version_code=73733&resolution=1280*720&dpi=240"
          f"&update_version_code=73733&_rticket={now}&cdid={cdid}")
    body = {"magic_tag": "ss_app_log", "header": {
        "display_name": "番茄小说", "update_version_code": 73733,
        "manifest_version_code": 73733, "aid": 1967, "channel": "43536163a",
        "package": "com.dragon.read", "app_version": "7.3.7.33", "version_code": 73733,
        "sdk_version": "3.7.2.cn", "os": "Android", "os_version": "12", "os_api": 31,
        "device_model": "P30", "device_brand": "HUAWEI", "device_manufacturer": "HUAWEI",
        "cpu_abi": "arm64-v8a", "density_dpi": 240, "resolution": "1280x720",
        "language": "zh", "timezone": 8, "access": "wifi", "not_request_sender": 0,
        "rom_version": "S643.217451.03386707", "cdid": cdid, "openudid": openudid,
        "clientudid": clientudid, "region": "CN", "tz_name": "Asia/Shanghai",
        "tz_offset": 28800, "sim_region": "cn", "req_id": str(uuid.uuid4()),
        "apk_first_install_time": now - 86400000, "is_system_app": 0,
        "sdk_flavor": "china"}, "_gen_time": now}
    url = "https://log.snssdk.com/service/2/device_register/?" + qs
    h = {"Content-Type": "application/json; charset=utf-8",
         "User-Agent": ("com.dragon.read/73733 (Linux; U; Android 12; zh_CN; P30; "
                        "Build/S643.217451.03386707;tt-ok/3.12.13.4-tiktok)"),
         "Accept-Encoding": "identity"}
    r = requests.post(url, json=body, headers=h, timeout=25)
    r.raise_for_status()
    d = r.json()
    prof["device_id"] = str(d.get("device_id_str") or d.get("device_id"))
    prof["install_id"] = str(d.get("install_id_str") or d.get("install_id"))
    if not prof["device_id"] or not prof["install_id"]:
        raise RuntimeError("device_register 未返回 device_id")
    with open(device_file or DEVICE_FILE, "w") as f:
        json.dump(prof, f)
    return prof


def load_device(device_file=None):
    path = device_file or DEVICE_FILE
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return register_device(device_file=path)




def sm3(data: bytes) -> bytes:
    return hashlib.new("sm3", data).digest()


def md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def md5_bin(data: bytes) -> bytes:
    return hashlib.md5(data).digest()


def ror64(v, n):
    n &= 63
    v &= MASK64
    return v if n == 0 else ((v >> n) | ((v << (64 - n)) & MASK64)) & MASK64


def rol64(v, n):
    n &= 63
    v &= MASK64
    return v if n == 0 else (((v << n) & MASK64) | (v >> (64 - n))) & MASK64


def u64_to_le(v):
    return (v & MASK64).to_bytes(8, "little")


def le_to_u64(b):
    return int.from_bytes(b, "little")


def pkcs7_pad(data: bytes, block=16) -> bytes:
    pad = block - (len(data) % block)
    return data + bytes([pad]) * pad


def aes_cbc_encrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    p = subprocess.run(
        ["openssl", "enc", "-aes-128-cbc", "-K", key.hex(), "-iv", iv.hex()],
        input=data, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError("openssl aes failed: " + p.stderr.decode())
    return p.stdout


# ---------------- Ladon ----------------
def encrypt_ladon_block(hash_table: bytes, block: bytes) -> bytes:
    data0 = le_to_u64(block[0:8])
    data1 = le_to_u64(block[8:16])
    for i in range(0, 0x22):
        h = le_to_u64(hash_table[i * 8:(i + 1) * 8])
        data1 = (h ^ ((data0 + ror64(data1, 8)) & MASK64)) & MASK64
        data0 = (data1 ^ ror64(data0, 0x3D)) & MASK64
    return u64_to_le(data0) + u64_to_le(data1)


def build_ladon_hash_table(md5hex_ascii: str) -> bytes:
    b = bytearray(md5hex_ascii[:32].encode("ascii") + b"\x00" * (288 - 32))
    temp = [le_to_u64(bytes(b[i * 8:(i + 1) * 8])) for i in range(4)]
    buffer_b0, buffer_b8 = temp[0], temp[1]
    queue = [temp[2], temp[3]]
    for i in range(0, 0x22):
        x9 = buffer_b0
        x8 = ror64(buffer_b8, 8)
        x8 = (x8 + x9) & MASK64
        x8 ^= i
        queue.append(x8)
        x8 ^= ror64(x9, 61)
        le = u64_to_le(x8)
        for j in range(8):
            b[(i + 1) * 8 + j] = le[j]
        buffer_b0 = x8
        buffer_b8 = queue.pop(0)
    return bytes(b[:288])


def encrypt_ladon(khronos: int, random4: bytes = None) -> str:
    data = f"{khronos}-{LICENSE_ID}-{LADON_AID}".encode()
    random4 = random4 or secrets.token_bytes(4)
    keygen = random4 + str(AID).encode()
    md5hex = md5_hex(keygen)
    table_ = build_ladon_hash_table(md5hex)
    padded = pkcs7_pad(data, 16)
    enc = b"".join(encrypt_ladon_block(table_, padded[i:i + 16])
                    for i in range(0, len(padded), 16))
    return base64.b64encode(random4 + enc).decode()


# ---------------- Argus (Simon) ----------------
def simon_key_expansion(key32: bytes):
    key = [0] * 73  # 1-based key[1..72]
    for i in range(1, 5):
        key[i] = le_to_u64(key32[(i - 1) * 8:i * 8])
    for i in range(5, 73):
        tmp = ror64(key[i - 1], 3) ^ key[i - 3]
        tmp ^= ror64(tmp, 1)
        tmp &= MASK64
        shift = (i - 5) % 62
        bit_i = (SIMON_Z >> shift) & 1
        not_prev = (~key[i - 4]) & MASK64
        key[i] = (not_prev ^ tmp ^ bit_i ^ 3) & MASK64
    return key


def simon_encrypt_block(block: bytes, round_keys) -> bytes:
    x = le_to_u64(block[0:8])
    y = le_to_u64(block[8:16])
    for i in range(1, 73):
        rk = round_keys[i]
        tmp = y
        f = rol64(y, 1) & rol64(y, 8)
        y = (x ^ f ^ rol64(y, 2) ^ rk) & MASK64
        x = tmp
    return u64_to_le(x) + u64_to_le(y)


def simon_encrypt(data: bytes, key32: bytes) -> bytes:
    assert len(data) % 16 == 0 and len(key32) == 32
    rks = simon_key_expansion(key32)
    return b"".join(simon_encrypt_block(data[i:i + 16], rks)
                    for i in range(0, len(data), 16))


def derive_inner_key() -> bytes:
    return sm3(SIGN_KEY + INNER_SALT + SIGN_KEY)


def get_bodyhash(stub_hex):
    if stub_hex:
        try:
            raw = bytes.fromhex(stub_hex)
        except Exception:
            raw = b"\x00" * 16
    else:
        raw = b"\x00" * 16
    return sm3(raw)[:6]


def get_queryhash(query):
    if query:
        return sm3(query.encode())[:6]
    return sm3(b"\x00" * 16)[:6]


def varint(v):
    v = v % 0x100000000
    out = bytearray()
    while v >= 0x80:
        out.append((v & 0x7F) | 0x80)
        v //= 128
    out.append(v)
    return bytes(out)


def pb_field(idx, wire, payload):
    return varint((idx << 3) | wire) + payload


def pb_varint(idx, val):
    return pb_field(idx, 0, varint(val))


def pb_bytes(idx, data):
    return pb_field(idx, 2, varint(len(data)) + data)


def pb_str(idx, s):
    return pb_bytes(idx, s.encode())


def u32_shl(v, n):
    return ((v & 0xFFFFFFFF) << n) & 0xFFFFFFFF


def encrypt_enc_pb(data: bytes, length: int) -> bytes:
    d = bytearray(data)
    xa = bytes(d[:8])
    for i in range(8, length):
        d[i] ^= xa[i % 8]
    return bytes(reversed(d))


def encrypt_argus(query: str, timestamp: int, device_id: str, opts=None) -> str:
    opts = opts or {}
    version_name = opts.get("version_name", "7.3.7.33")
    device_type = opts.get("device_type", "P30")
    os_version = opts.get("os_version", "12")
    rand_val = opts.get("rand_val")
    if rand_val is None:
        rand_val = int.from_bytes(secrets.token_bytes(4), "big") & 0x7FFFFFFF
    pb = b"".join([
        pb_varint(1, u32_shl(0x20200929, 1)),
        pb_varint(2, 2),
        pb_varint(3, rand_val),
        pb_str(4, str(AID)),
        pb_str(5, str(device_id)),
        pb_str(6, str(LICENSE_ID)),
        pb_str(7, version_name),
        pb_str(8, SDK_VERSION_STR),
        pb_varint(9, SDK_VERSION),
        pb_bytes(10, b"\x00" * 8),
        pb_varint(11, 0),
        pb_varint(12, u32_shl(timestamp, 1)),
        pb_bytes(13, get_bodyhash(opts.get("body_stub"))),
        pb_bytes(14, get_queryhash(query)),
        pb_varint(20, 738),
        pb_bytes(23, b"".join([
            pb_str(1, device_type),
            pb_str(2, os_version),
            pb_str(3, "googleplay"),
            pb_varint(4, 0x48000000),
        ])),
    ])
    padded = pkcs7_pad(pb, 16)
    enc_pb = simon_encrypt(padded, derive_inner_key())
    prefix = bytes([0xF2, 0xF7, 0xFC, 0xFF, 0xF2, 0xF7, 0xFC, 0xFF])
    inner = encrypt_enc_pb(prefix + enc_pb, len(enc_pb) + 8)
    head = bytes([0xA6, 0x6E, 0xAD, 0x9F, 0x77, 0x01, 0xD0, 0x0C, 0x18])
    buf = head + inner + b"ao"
    aes_key = md5_bin(SIGN_KEY[:16])
    aes_iv = md5_bin(SIGN_KEY[16:32])
    encrypted = aes_cbc_encrypt(buf, aes_key, aes_iv)
    return base64.b64encode(bytes([0xF2, 0x81]) + encrypted).decode()


def sign_headers(query_string: str, device_id: str, opts=None) -> dict:
    opts = opts or {}
    khronos = opts.get("khronos") or int(time.time())
    return {
        "X-Khronos": str(khronos),
        "X-Ladon": encrypt_ladon(khronos),
        "X-Helios": encrypt_ladon(khronos),
        "X-Argus": encrypt_argus(query_string, khronos, device_id, {
            "version_name": opts.get("version_name", "7.3.7.33"),
            "device_type": opts.get("device_type", "P30"),
            "os_version": opts.get("os_version", "12"),
        }),
    }


# ---------------- query / headers ----------------
QUERY_ORDER = ["iid", "device_id", "ac", "channel", "aid", "app_name", "version_code",
               "version_name", "device_platform", "os", "ssmix", "device_type", "device_brand",
               "language", "os_api", "os_version", "manifest_version_code", "resolution",
               "dpi", "update_version_code", "_rticket", "host_abi", "cdid", "openudid",
               "item_ids", "key_register_ts", "book_id", "req_type"]


def url_encode(s: str) -> str:
    # Lua Text.urlEncode: 编码除 [A-Za-z0-9-_.~] 外的一切；之后 * 和 + 还原
    out = quote(s, safe="")
    return out.replace("%2A", "*").replace("%2B", "+")


def encode_query(params: dict) -> str:
    seen, parts = set(), []

    def add(k, v):
        if v is None or k in seen:
            return
        seen.add(k)
        ev = url_encode(str(v))
        if k == "item_ids":
            ev = ev.replace("%2C", ",")
        parts.append(f"{url_encode(k)}={ev}")

    for k in QUERY_ORDER:
        if k in params:
            add(k, params[k])
    for k, v in params.items():
        add(k, v)
    return "&".join(parts)


def build_common_query(device: dict, ts_ms: int) -> dict:
    return {
        "iid": str(device["install_id"]),
        "device_id": str(device["device_id"]),
        "ac": "wifi",
        "channel": device["channel"],
        "aid": str(AID),
        "app_name": "novelapp",
        "version_code": device["version_code"],
        "version_name": device["version_name"],
        "device_platform": "android",
        "os": "android",
        "ssmix": "a",
        "device_type": device["device_type"],
        "device_brand": device["device_brand"],
        "language": device["language"],
        "os_api": device["os_api"],
        "os_version": device["os_version"],
        "manifest_version_code": device["version_code"],
        "resolution": device["resolution"],
        "dpi": device["dpi"],
        "update_version_code": device["version_code"],
        "_rticket": str(ts_ms),
        "host_abi": device["host_abi"],
        "cdid": device["cdid"],
        "openudid": device["openudid"],
    }


def build_unsigned_headers(device: dict, ts_ms: int) -> dict:
    vc = device["version_code"]
    rom = device["rom_version"].split("+")[0]
    ua = (f"com.dragon.read.oversea.gp/{vc} (Linux; U; Android {device['os_version']}; "
          f"zh_CN; {device['device_type']}; Build/{rom};tt-ok/3.12.13.4-tiktok)")
    rnd = secrets.token_hex(4)
    return {
        "User-Agent": ua,
        "Accept": "application/json; charset=utf-8,application/x-protobuf",
        "Accept-Encoding": "identity",
        "sdk-version": "2",
        "passport-sdk-version": "50564",
        "lc": "101",
        "x-tt-store-region": "cn-zj",
        "x-tt-store-region-src": "did",
        "x-vc-bdturing-sdk-version": "3.7.2.cn",
        "x-xs-from-web": "0",
        "X-Ss-Req-Ticket": str(ts_ms),
        "x-reading-request": f"{ts_ms}-{rnd}",
        "Cookie": (f"store-region=cn-zj; store-region-src=did; "
                   f"install_id={device['install_id']}"),
    }


def signed_call(method: str, path: str, device, body=None, extra_query=None, cookies=None):
    ts_ms = int(time.time() * 1000)
    q = build_common_query(device, ts_ms)
    if extra_query:
        q.update(extra_query)
    qs = encode_query(q)
    headers = build_unsigned_headers(device, ts_ms)
    if body is not None:
        headers["Content-Type"] = "application/json"
    headers.update(sign_headers(qs, device["device_id"], {
        "khronos": ts_ms // 1000,
        "version_name": device["version_name"],
        "device_type": device["device_type"],
        "os_version": device["os_version"],
    }))
    headers["X-Ss-Req-Ticket"] = str(ts_ms)
    # Cookie 必须拼进 Cookie 头：requests 的 cookiejar 在请求已有 Cookie 头时
    # 不会再加 jar 里的 cookie（build_unsigned_headers 已设了一个），导致
    # sessionid 根本没发到服务器 -> 服务端当成未登录 -> 103006。
    if cookies:
        extra = "; ".join("%s=%s" % (k, v) for k, v in cookies.items())
        headers["Cookie"] = headers.get("Cookie", "") + "; " + extra
    url = f"https://{HOST}{path}?{qs}"
    r = requests.request(method, url, headers=headers,
                         data=json.dumps(body, separators=(",", ":")) if body is not None else None,
                         timeout=25)
    return r


def main():
    device = load_device()
    item_id = sys.argv[1] if len(sys.argv) > 1 else "6570539844882137603"
    book_id = sys.argv[2] if len(sys.argv) > 2 else "6569998018232192008"

    print("== 1. idea/list 段评统计 GET ==")
    r = signed_call("GET", f"/novel/commentapi/idea/list/{item_id}/v1/", device,
                    extra_query={"compliance_status": "0"})
    print("HTTP", r.status_code, "bytes", len(r.content))
    print(r.text[:800])
    stats = {}
    try:
        d = r.json()
        print("code:", d.get("code"), "msg:", d.get("message"))
        raw = (d.get("data") or {}).get("data") or {}
        for k, v in raw.items():
            if isinstance(v, dict) and (v.get("count") or 0) > 0:
                stats[int(k)] = v.get("count")
        print("段落有段评的数量:", len(stats),
              "总条数:", sum(stats.values()) if stats else 0)
        print("前 10 个段落:", sorted(stats.items())[:10])
    except Exception as e:
        print("解析失败:", e)
    if not stats:
        return

    para = max(stats.items(), key=lambda kv: kv[1])[0]
    print(f"\n== 2. comment/list 段评列表 POST（段落 {para}，共 {stats[para]} 条） ==")
    body = {
        "chapter_id": str(item_id),
        "comment_source": 2,
        "comment_type": 1,
        "group_type": 15,
        "count": 20,
        "sort": 1,
        "cursor": "",
        "business_param": {
            "book_id": str(book_id),
            "item_version": "0",
            "para_index": para,
        },
    }
    r2 = signed_call("POST", f"/novel/commentapi/comment/list/{item_id}/v1/", device,
                     body=body, extra_query={"compliance_status": "0"})
    print("HTTP", r2.status_code, "bytes", len(r2.content))
    print(r2.text[:1500])
    try:
        d2 = r2.json()
        print("code:", d2.get("code"), "msg:", d2.get("message"))
        dl = (d2.get("data") or {}).get("data_list") or []
        print("返回条数:", len(dl))
        if dl:
            c0 = dl[0]
            print("首条 keys:", list(c0.keys())[:12])
            common = c0.get("comment", {}).get("common", {}) or {}
            content = common.get("content", {}) or {}
            print("首条正文:", (content.get("text") or "")[:120])
            print("首条 comment_id:", c0.get("comment", {}).get("comment_id"))
            cid = c0.get("comment", {}).get("comment_id")
            if cid:
                print(f"\n== 3. reply/list 回复 POST（comment_id {cid}） ==")
                body3 = {"comment_id": str(cid), "comment_source": 5,
                         "comment_type": 1, "group_type": 15, "count": 20, "cursor": ""}
                r3 = signed_call("POST", f"/novel/commentapi/reply/list/{cid}/v1/", device,
                                 body=body3, extra_query={"compliance_status": "0"})
                print("HTTP", r3.status_code, "bytes", len(r3.content))
                print(r3.text[:800])
                try:
                    d3 = r3.json()
                    rl = (d3.get("data") or {}).get("reply_list") or []
                    print("code:", d3.get("code"), "回复条数:", len(rl))
                except Exception as e:
                    print("解析失败:", e)
    except Exception as e:
        print("解析失败:", e)


if __name__ == "__main__":
    main()
