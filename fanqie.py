#!/usr/bin/env python3
"""番茄小说个人阅读站 v1 — 后端接口层（仅个人使用，不对外公开）。

数据流（全部已验证，见 ~/workspace/fanqie-reader/ 下的 *_CHECK.md）：
  搜索/详情/目录/书评/评分：官网 + App 网关 SSDK，无需登录、无需签名。
  正文：App 接口主路（registerkey 换 v1_key → batch_full 拉密文 → 本地 AES 解密），
        失败时降级到 SSR 阅读页 + 字体解密（静态映射表 + 线性公式）。
  段评：commentapi 三端点（idea/list 统计、comment/list 列表、reply/list 回复），
        需设备注册 + 四神签名，无需账号登录。
  书架：v1 只做本地书架（服务器 JSON 文件），不登录、不存 sessionid。
安全：设备身份、v1_key 只存 BASE_DIR 下的 600 权限文件；绝不写进日志、
      不随响应返回、不出现在代码注释里。不要高频轮询、不要批量拉全书。
"""
import contextvars
import json
import os
import random
import re
import threading
import time

import requests

BASE_DIR = os.environ.get(
    "FQ_BASE_DIR", os.path.dirname(os.path.abspath(__file__)))
DEVICE_FILE = os.path.join(BASE_DIR, "device.json")
V1KEY_FILE = os.path.join(BASE_DIR, "v1key.json")
SHELF_FILE = os.path.join(BASE_DIR, "shelf.json")

# ---------------------------------------------------------------- 多用户（公开托管）
# FQ_MULTI_USER=1 时，按浏览器 cookie（fq_uid）区分用户，每人的会话/设备/
# v1_key/书架/打开记录存在 BASE_DIR/users/<uid>/ 下，互不干扰。
# 未开启时（默认，私人站）沿用 BASE_DIR 下的单用户文件，行为完全不变。
MULTI_USER = os.environ.get("FQ_MULTI_USER", "") in ("1", "true", "yes", "on")
_current_uid = contextvars.ContextVar("fq_uid", default=None)


def set_user(uid):
    """供 app.py 在每次请求开始时调用；返回 token，请求结束时用 reset_user 还原。"""
    return _current_uid.set(uid)


def reset_user(token):
    _current_uid.reset(token)


def _data_dir():
    uid = _current_uid.get()
    if MULTI_USER and uid:
        d = os.path.join(BASE_DIR, "users", uid)
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
        return d
    return BASE_DIR


def _device_file():
    return os.path.join(_data_dir(), "device.json")


def _v1key_file():
    return os.path.join(_data_dir(), "v1key.json")


def _shelf_file():
    return os.path.join(_data_dir(), "shelf.json")


def _opened_file():
    return os.path.join(_data_dir(), "opened.json")


def _settings_file():
    # 阅读设置（字体/背景等）跟账号走：服务端存一份 settings.json，跟 shelf.json
    # 同目录（单用户站就是共用的那份，新浏览器登录后从这里拉；多用户站是每人的那份）。
    return os.path.join(_data_dir(), "settings.json")


def _baseline_file():
    # 书架“加入时总章节数”基线：{book_id: serial_count}，用于判断“加入书架后
    # 有没有出新章节”。首次见到一本书时记下当时的总章节数，之后总章节数变大
    # 就是更新。与 shelf.json 分开存，避免动书架条目结构。
    return os.path.join(_data_dir(), "shelf_baseline.json")


def _session_file():
    return os.path.join(_data_dir(), "session.json")

# fq_sign_reference 在 import 时读 FQ_DEVICE_FILE 环境变量，必须先设好。
os.environ["FQ_DEVICE_FILE"] = DEVICE_FILE

import fq_sign_reference as FQ  # noqa: E402
import fq_content_reference as FC  # noqa: E402
import font_decrypt_reference as FD  # noqa: E402

UA_WEB = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
SSDK_BASE = "https://novel.snssdk.com"
WEB_BASE = "https://fanqienovel.com"
SSDK_QS = ("aid=1967&app_name=novelapp&device_platform=android"
           "&version_code=57700&update_version_code=57700&channel=0&version_name=5.7.7")

V1KEY_SOFT_TTL = 7 * 86400          # v1_key 7 天软过期（插件做法）
CHAPTER_CACHE_TTL = 30 * 60         # 正文内存缓存 30 分钟
META_CACHE_TTL = 10 * 60            # 详情/目录内存缓存 10 分钟


class UpstreamError(RuntimeError):
    """上游（番茄）接口失败：空响应、签名失效、风控等。"""


# ---------------------------------------------------------------- 节流
# 个人低频使用：签名请求之间至少 1.0 秒 + 0~0.5 秒抖动（参考插件 1.0s/章）；
# 无签名请求之间至少 0.25 秒。
_signed_lock = threading.Lock()
_signed_last = [0.0]
_plain_lock = threading.Lock()
_plain_last = [0.0]


def _throttle_signed():
    with _signed_lock:
        now = time.time()
        wait = 1.0 + random.uniform(0, 0.5) - (now - _signed_last[0])
        if wait > 0:
            time.sleep(wait)
        _signed_last[0] = time.time()


def _throttle_plain():
    with _plain_lock:
        now = time.time()
        wait = 0.25 - (now - _plain_last[0])
        if wait > 0:
            time.sleep(wait)
        _plain_last[0] = time.time()


# 给 FQ.signed_call 套一层节流（fq_content_reference 内部也走它）。
_orig_signed_call = FQ.signed_call


def _throttled_signed_call(*a, **kw):
    _throttle_signed()
    return _orig_signed_call(*a, **kw)


FQ.signed_call = _throttled_signed_call


# ---------------------------------------------------------------- 设备 / v1_key
_device_lock = threading.Lock()
_devices = {}  # 按数据目录缓存（单用户=BASE_DIR，多用户=users/<uid>）


def _chmod600(path):
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_device():
    """首次调用时按公开流程注册一台全新的虚拟设备并持久化（600 权限）。
    多用户模式下每个用户各有一台自己的虚拟设备（users/<uid>/device.json）。"""
    with _device_lock:
        key = _data_dir()
        if key not in _devices:
            _devices[key] = FQ.load_device(device_file=_device_file())
            _chmod600(_device_file())
        return _devices[key]


def _read_v1key_cache():
    try:
        with open(_v1key_file()) as f:
            d = json.load(f)
        if d.get("key") and time.time() - d.get("saved_at", 0) < V1KEY_SOFT_TTL:
            return d["key"]
    except Exception:
        pass
    return None


def _write_v1key_cache(key):
    try:
        tmp = _v1key_file() + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"key": key, "saved_at": time.time()}, f)
        os.replace(tmp, _v1key_file())
        _chmod600(_v1key_file())
    except OSError:
        pass


def get_v1key(device, force_refresh=False):
    """取 v1_key：缓存优先（7 天软过期）；强制刷新时重新 registerkey。"""
    if not force_refresh:
        cached = _read_v1key_cache()
        if cached:
            return cached
    key = FC.register_key(device)
    _write_v1key_cache(key)
    return key


# ---------------------------------------------------------------- 无签名接口
def _get_json(url, referer, timeout=25):
    _throttle_plain()
    r = requests.get(url, headers={"User-Agent": UA_WEB, "Referer": referer,
                                   "Accept": "application/json, text/plain, */*"},
                     timeout=timeout)
    if not r.content:
        raise UpstreamError("番茄接口返回空响应（可能被风控），请稍后再试")
    try:
        d = r.json()
    except Exception:
        raise UpstreamError("番茄接口返回了无法解析的数据")
    if isinstance(d, dict) and d.get("code") not in (0, None):
        raise UpstreamError("番茄接口报错：%s" % (d.get("message") or d.get("code")))
    return d


def search_books(q, offset=0, count=10):
    """SSDK 搜索。返回 {books, has_more, next_offset}；按 book_id 去重（相邻页有 1 条重叠）。"""
    from urllib.parse import quote
    url = (f"{SSDK_BASE}/api/novel/channel/homepage/search/search/v1/"
           f"?{SSDK_QS}&q={quote(q)}&count={count}&offset={offset}")
    d = _get_json(url, "https://api.fanqiesdk.com/")
    data = d.get("data") or {}
    books, seen = [], set()
    for b in data.get("ret_data") or []:
        bid = str(b.get("book_id") or "")
        if not bid or bid in seen:
            continue
        seen.add(bid)
        books.append({
            "book_id": bid,
            "title": b.get("title", ""),
            "author": b.get("author", ""),
            "abstract": b.get("abstract", ""),
            "score": b.get("score", ""),
            "cover": b.get("thumb_url", ""),
            "category": b.get("category", ""),
            "status": b.get("creation_status", ""),
            "genre": b.get("genre", ""),
        })
    return {"books": books, "has_more": bool(data.get("has_more")),
            "next_offset": int(data.get("offset") or offset + count)}


def book_detail(book_id):
    """详情 + 评分概览。返回合并后的书籍信息。
    详情几乎不变（标题/作者/简介/封面），缓存 10 分钟：阅读页每次打开都要调它，
    原先每次都要等官方两个接口（约 2-3 秒），是打开阅读器慢的主因。"""
    cached = _meta_cache_get("detail:" + str(book_id))
    if cached is not None:
        return cached
    d = _get_json(f"{WEB_BASE}/api/book/info?bookId={book_id}",
                  "https://fanqienovel.com/")
    b = d.get("data") or {}
    cats = []
    try:
        for c in json.loads(b.get("categoryV2") or "[]"):
            if isinstance(c, dict) and c.get("Name"):
                cats.append(c["Name"])
    except Exception:
        pass
    out = {
        "book_id": str(b.get("bookId") or book_id),
        "title": b.get("bookName", ""),
        "author": b.get("author", ""),
        "abstract": b.get("abstract", ""),
        "cover": b.get("thumbUri", ""),
        "categories": cats,
        "status": b.get("creationStatus", ""),
        "genre": b.get("genre", ""),
        "last_chapter": b.get("lastChapterTitle", ""),
        "read_count": b.get("readCount", ""),
    }
    try:
        s = _get_json(f"{SSDK_BASE}/api/novel/book/page/comments/score/summary/v1/"
                      f"?{SSDK_QS}&book_id={book_id}", "https://api.fanqiesdk.com/")
        sd = s.get("data") or {}
        out["score_count"] = sd.get("score_count", 0)
        out["average_score"] = sd.get("average_score", "")
    except UpstreamError:
        out["score_count"] = 0
        out["average_score"] = ""
    _meta_cache_set("detail:" + str(book_id), out)
    return out


def book_catalog(book_id):
    """目录：分卷 + 章节（item_id、标题、序号）。"""
    cached = _meta_cache_get("catalog:" + str(book_id))
    if cached is not None:
        return cached
    d = _get_json(f"{WEB_BASE}/api/reader/directory/detail?bookId={book_id}&enter_from=0",
                  "https://fanqienovel.com/")
    data = d.get("data") or {}
    volumes = []
    total = 0
    for vol in data.get("chapterListWithVolume") or []:
        chapters = []
        for ch in vol or []:
            chapters.append({
                "item_id": str(ch.get("itemId")),
                "title": ch.get("title", ""),
                "order": ch.get("realChapterOrder", ""),
                "first_pass_time": ch.get("firstPassTime") or "",
            })
        if chapters:
            volumes.append({"name": (vol[0].get("volume_name") if vol else "") or "",
                            "chapters": chapters})
            total += len(chapters)
    out = {"total": total or len(data.get("allItemIds") or []), "volumes": volumes}
    _meta_cache_set("catalog:" + str(book_id), out)
    return out


def book_reviews(book_id, page=1, count=20):
    """书评（书籍维度）。page 从 1 开始。"""
    d = _get_json(
        f"{SSDK_BASE}/api/novel/book/page/comments/all/info/v1/"
        f"?{SSDK_QS}&book_id={book_id}&page_number={page}&page_count={count}",
        "https://api.fanqiesdk.com/")
    data = d.get("data") or {}
    out = []
    for c in data.get("comment_list") or []:
        out.append({
            "comment_id": str(c.get("comment_id") or c.get("mark_id") or ""),
            "text": c.get("content", ""),
            "user": c.get("user_screen_name", ""),
            "avatar": c.get("user_avatar", ""),
            "score": c.get("score"),
            "likes": c.get("thumbsup_count", 0),
            "replies": c.get("reply_count", 0),
            "time": c.get("create_time", 0),
        })
    return {"total": data.get("total_mark_num", 0),
            "has_more": bool(data.get("has_more")), "reviews": out}


# ---------------------------------------------------------------- 正文
_chapter_cache = {}
_chapter_cache_lock = threading.Lock()


def _chapter_cache_get(key):
    with _chapter_cache_lock:
        ent = _chapter_cache.get(key)
        if ent and time.time() - ent[0] < CHAPTER_CACHE_TTL:
            return ent[1]
        return None


def _chapter_cache_set(key, val):
    with _chapter_cache_lock:
        if len(_chapter_cache) > 50:
            _chapter_cache.clear()
        _chapter_cache[key] = (time.time(), val)


def _fetch_chapter_app(device, book_id, item_id):
    """App 主路：registerkey → batch_full → AES 解密。解密失败时刷新 key 重试一次。
    注意：服务端 v1_key 失效时会回 content="Invalid"（crypt_status=2），
    解密后没有段落——这也是 key 过期信号，同样要刷新 key 重试一次，
    否则会一直降级到只剩一百来字的 SSR 预览（2026-11-28 实测）。"""
    v1key = get_v1key(device)
    for attempt in (0, 1):
        try:
            item = FC.batch_full(device, book_id, item_id)
            html = FC.decode_chapter_item(item, v1key)
            paras = FC.extract_paragraphs(html)
            if not paras:
                raise UpstreamError("正文解密后没有段落")
            if FC.pua_count("\n".join(t for _, t in paras)) > 0:
                raise UpstreamError("正文解密后仍有乱码字符")
            return item.get("title", ""), paras
        except UpstreamError:
            # key 失效也会表现为“没有段落”（content="Invalid"）：先刷新 key 重试一次，
            # 再不行才放弃走 SSR。
            if attempt == 0:
                v1key = get_v1key(device, force_refresh=True)
                continue
            raise
        except Exception as e:
            if attempt == 0:
                v1key = get_v1key(device, force_refresh=True)
                continue
            raise UpstreamError("App 正文接口失败：%s" % e)


def _fetch_chapter_ssr(item_id):
    """SSR 降级：阅读页 + 字体解密（静态映射表 + 线性公式，无需字体文件）。"""
    html = FD.fetch_reader_page(item_id)
    cd, paras = FD.chapter_paragraphs(html)
    dec = [FD.decrypt_text(p) for p in paras]
    residual = sum(FD.pua_count(p) for p in dec)
    if residual > 0:
        raise UpstreamError("SSR 字体解密失败，残留乱码 %d 处" % residual)
    out = [(i, t) for i, t in enumerate(dec) if t.strip()]
    if not out:
        raise UpstreamError("SSR 阅读页没有正文")
    return cd.get("title", ""), out


def fetch_chapter(book_id, item_id):
    """拉一章：App 主路，失败自动降级 SSR。返回 {title, paragraphs, source}。"""
    key = (str(book_id), str(item_id))
    cached = _chapter_cache_get(key)
    if cached is not None:
        return cached
    device = load_device()
    try:
        title, paras = _fetch_chapter_app(device, book_id, item_id)
        source = "app"
    except Exception as e_app:
        try:
            title, paras = _fetch_chapter_ssr(item_id)
            source = "ssr"
        except Exception:
            raise UpstreamError("正文拉取失败（App：%s）" % e_app)
    out = {"title": title,
           "paragraphs": [{"idx": idx, "text": text} for idx, text in paras],
           "word_count": sum(len(text) for _, text in paras),
           "source": source}
    _chapter_cache_set(key, out)
    return out


# ---------------------------------------------------------------- 段评
def _signed_json(method, path, device, body=None, extra_query=None):
    r = FQ.signed_call(method, path, device, body=body, extra_query=extra_query)
    if not r.content:
        raise UpstreamError("番茄接口返回空响应（签名可能失效或被风控），请稍后再试")
    try:
        d = r.json()
    except Exception:
        raise UpstreamError("番茄接口返回了无法解析的数据")
    if isinstance(d, dict) and d.get("code") not in (0, None):
        raise UpstreamError("番茄接口报错：%s" % (d.get("message") or d.get("code")))
    return d


def _signed_json_auth(method, path, device, body=None, extra_query=None):
    """_signed_json 的登录版（写操作用，如发段评回复）：附带会话 cookie。
    未登录时抛 NotLoggedIn；接口报错时 UpstreamError 消息里带官方 code（[code] msg），
    供调用方按 code 翻译成中文提示。"""
    cookies = _session_cookies()  # 未登录抛 NotLoggedIn
    r = FQ.signed_call(method, path, device, body=body,
                       extra_query=extra_query, cookies=cookies)
    if not r.content:
        raise UpstreamError("番茄接口返回空响应（签名可能失效或被风控），请稍后再试")
    try:
        d = r.json()
    except Exception:
        raise UpstreamError("番茄接口返回了无法解析的数据")
    if isinstance(d, dict) and d.get("code") not in (0, None):
        raise UpstreamError("[%s] %s" % (d.get("code"), d.get("message") or ""))
    return d


def comment_stats(book_id, item_id):
    """idea/list：每段落的段评数量。返回 {para_index: count}（只含 count>0 的段）。
    官方接口慢（1-3 秒），每打开一章都要调一次；段评数变化慢，缓存 60 秒。"""
    key = "cstats:%s:%s" % (book_id, item_id)
    cached = _short_cache_get(key, 60)
    if cached is not None:
        return cached
    device = load_device()
    d = _signed_json("GET", f"/novel/commentapi/idea/list/{item_id}/v1/", device,
                     extra_query={"compliance_status": "1"})
    raw = (d.get("data") or {}).get("data") or {}
    out = {}
    for k, v in raw.items():
        if isinstance(v, dict) and (v.get("count") or 0) > 0:
            out[int(k)] = int(v["count"])
    _short_cache_set(key, out)
    return out


def _first_image_url(obj, depth=0):
    """从 image_data_list 里抠第一张图的 URL（结构不固定，防御性递归找 http 串）。"""
    if depth > 3 or obj is None:
        return ""
    if isinstance(obj, str):
        return obj if obj.startswith("http") else ""
    if isinstance(obj, dict):
        for v in obj.values():
            u = _first_image_url(v, depth + 1)
            if u:
                return u
    elif isinstance(obj, list):
        for v in obj:
            u = _first_image_url(v, depth + 1)
            if u:
                return u
    return ""


def _full_image_url(obj, depth=0):
    """抠原图 URL（点开放大用）：优先 expand_web_url，其次 web_url，
    都没有就退回 _first_image_url 找到的展示图。"""
    if depth > 3 or obj is None:
        return ""
    if isinstance(obj, dict):
        for key in ("expand_web_url", "web_url"):
            v = obj.get(key)
            if isinstance(v, str) and v.startswith("http"):
                return v
        for v in obj.values():
            u = _full_image_url(v, depth + 1)
            if u:
                return u
    elif isinstance(obj, list):
        for v in obj:
            u = _full_image_url(v, depth + 1)
            if u:
                return u
    return ""


def _norm_comment(cm):
    """归一化一条段评/回复。字段缺失时容错为空。
    官方不给楼层和属地，所以 meta 行只显示时间（起点的“x楼 · 属地”无法还原）。"""
    common = cm.get("common") or cm.get("Common") or {}
    content = common.get("content") or {}
    ui = common.get("user_info") or {}
    base = ui.get("base_info") or {}
    tag = ui.get("user_tag") or {}
    stat = cm.get("stat") or {}
    sticker = tag.get("sticker") or {}
    badge = (sticker.get("sticker") or {}).get("name") or sticker.get("name") or ""
    return {
        "id": str(cm.get("comment_id") or cm.get("reply_id") or ""),
        "userid": str(base.get("user_id") or ui.get("user_id") or ""),
        "text": content.get("text", ""),
        "user": base.get("user_name", ""),
        "avatar": base.get("user_avatar", ""),
        "is_author": bool(tag.get("is_author")),
        "badge": badge,
        "image": _first_image_url(content.get("image_data_list")),
        "image_full": _full_image_url(content.get("image_data_list")) or _first_image_url(content.get("image_data_list")),
        "likes": stat.get("digg_count", 0),
        "replies": stat.get("reply_count", 0),
        "time": common.get("create_timestamp", 0),
        "reply_to": ((cm.get("reply_to_user_info") or {}).get("base_info") or {}).get("user_name", ""),
    }


def _comment_list_raw(book_id, item_id, para, cursor="", sort=1, count=20):
    """comment/list 原始一页（sort 直接透传给番茄接口）。
    compliance_status 必须是 "1"：用 "0" 时刚发的新评论（待审）会被过滤掉，
    列表里看不到（2026-11-28 实测：账号的 "1" 在 cs=0 时 total=2 不见，
    cs=1 时 total=3 出现；App 也是这么显示的）。读接口三处（idea/list、
    comment/list、reply/list）都用 "1"；写接口（add/reply）保持 "0" 不动。"""
    device = load_device()
    body = {
        "chapter_id": str(item_id),
        "comment_source": 2,
        "comment_type": 1,
        "group_type": 15,
        "count": int(count),
        "sort": int(sort),
        "cursor": str(cursor or ""),
        "business_param": {"book_id": str(book_id), "item_version": "0",
                           "para_index": int(para)},
    }
    d = _signed_json("POST", f"/novel/commentapi/comment/list/{item_id}/v1/",
                     device, body=body, extra_query={"compliance_status": "1"})
    data = d.get("data") or {}
    info = data.get("common_list_info") or {}
    return {"comments": [_norm_comment(c.get("comment") or c)
                         for c in data.get("data_list") or []],
            "cursor": info.get("cursor", ""),
            "has_more": bool(info.get("has_more")),
            "total": info.get("total", 0)}


def _comment_list_asc(book_id, item_id, para, cursor="", count=20):
    """时间正序：番茄服务端不接受 sort=2（报“参数错误”，2026-11-27 实测；
    sort=0/4/5 都会回落到与 sort=3 相同的最新在前）。
    改用 sort=3（时间倒序）从尾页倒着翻页实现正序；每页按时间升序排。
    另：倒序列表的最后一页常是一小撮排不进时间顺序的尾巴（实测：段落 0 尾页 14 条、
    段落 1 尾页 3 条，时间都比前一页新）——检测到就把它放到正序最后返回，
    不让它出现在正序第 1 页。
    cursor 协议（前端当不透明字符串回传）：""=第 1 页；"N"=下一页对应 sort=3
    偏移量 N（无尾巴）；"tN"=同上但最后还有个尾巴页；"tail"=取尾巴页。"""
    count = int(count) or 20

    def _asc_page(page):
        return sorted(page.get("comments") or [], key=lambda c: c.get("time") or 0)

    if cursor == "tail":
        first = _comment_list_raw(book_id, item_id, para, "", 3, count)
        total = int(first.get("total") or 0)
        if total <= 0:
            return {"comments": [], "cursor": "", "has_more": False, "total": 0}
        start = (total // count) * count if total % count else total - count
        if start < 0:
            start = 0
        tail = _comment_list_raw(book_id, item_id, para, str(start), 3, count)
        return {"comments": _asc_page(tail), "cursor": "", "has_more": False, "total": total}

    if cursor not in ("", None):
        tail_mode = str(cursor).startswith("t")
        try:
            start = int(str(cursor)[1:] if tail_mode else cursor)
        except (TypeError, ValueError):
            start = 0
        page = _comment_list_raw(book_id, item_id, para, str(start), 3, count)
        total = int(page.get("total") or 0)
        nxt = start - count
        if nxt >= 0:
            return {"comments": _asc_page(page),
                    "cursor": ("t" if tail_mode else "") + str(nxt),
                    "has_more": True, "total": total}
        return {"comments": _asc_page(page),
                "cursor": "tail" if tail_mode else "",
                "has_more": bool(tail_mode), "total": total}

    # 第 1 页：取总数、尾页、倒数第 2 页，判断尾页是否异常
    first = _comment_list_raw(book_id, item_id, para, "", 3, count)
    total = int(first.get("total") or 0)
    if total <= 0:
        return {"comments": [], "cursor": "", "has_more": False, "total": 0}
    if total <= count:
        return {"comments": _asc_page(first), "cursor": "", "has_more": False, "total": total}
    last_start = (total // count) * count if total % count else total - count
    if last_start < 0:
        last_start = 0
    tail = _comment_list_raw(book_id, item_id, para, str(last_start), 3, count)
    prev_start = last_start - count
    prev = _comment_list_raw(book_id, item_id, para, str(prev_start), 3, count)
    tail_times = [c["time"] for c in tail.get("comments") or [] if c.get("time")]
    prev_times = [c["time"] for c in prev.get("comments") or [] if c.get("time")]
    anomalous = bool(tail_times and prev_times) and max(tail_times) > max(prev_times) + 30 * 86400
    if anomalous:
        nxt = prev_start - count
        return {"comments": _asc_page(prev),
                "cursor": ("t" + str(nxt)) if nxt >= 0 else "tail",
                "has_more": True, "total": total}
    return {"comments": _asc_page(tail),
            "cursor": str(prev_start), "has_more": True, "total": total}


def comment_list(book_id, item_id, para, cursor="", sort=1, count=20):
    """comment/list：某段的段评列表（翻页用 cursor）。
    首屏（cursor 为空）缓存 60 秒：点开段评是最常用的操作，官方接口约 1 秒，
    同一段反复点开不应每次都等。翻页（cursor 非空）不缓存。"""
    if not cursor and int(count) == 20:
        key = "clist:%s:%s:%s:%s" % (book_id, item_id, para, sort)
        cached = _short_cache_get(key, 60)
        if cached is not None:
            return cached
        out = _comment_list_raw(book_id, item_id, para, "", sort, count) \
            if int(sort) != 2 else _comment_list_asc(book_id, item_id, para, "", count)
        _short_cache_set(key, out)
        return out
    if int(sort) == 2:
        return _comment_list_asc(book_id, item_id, para, cursor, count)
    return _comment_list_raw(book_id, item_id, para, cursor, sort, count)


def comment_replies(comment_id, cursor="", count=20):
    """reply/list：某条段评的楼中楼回复。"""
    device = load_device()
    body = {"comment_id": str(comment_id), "comment_source": 5,
            "comment_type": 1, "group_type": 15,
            "count": int(count), "cursor": str(cursor or "")}
    d = _signed_json("POST", f"/novel/commentapi/reply/list/{comment_id}/v1/",
                     device, body=body, extra_query={"compliance_status": "1"})
    data = d.get("data") or {}
    info = data.get("common_list_info") or {}
    return {"replies": [_norm_comment(r) for r in data.get("reply_list") or []],
            "cursor": info.get("cursor", ""),
            "has_more": bool(info.get("has_more"))}


# 段评回复（写操作）常见错误码 → 中文提示。103006 单独处理：按未登录抛，
# 前端收到 401 会提示重新扫码登录。
_REPLY_ERRORS = {
    103001: "参数错误，请重试",
    103009: "请勿重复发送",
    103016: "内容含敏感词，请修改后重试",
    103020: "操作太频繁，请稍后再试",
    111: "需要验证码，请稍后再试",
}


def comment_reply(book_id, item_id, para, para_content, text,
                  reply_to_comment_id, reply_to_userid, reply_to_replyid=None):
    """reply/add：回复一条段评。直接回顶楼评论时 reply_to_replyid 留空；
    回楼中楼里的某条回复时传那条回复的 reply_id。成功返回归一化后的新回复
    （_norm_comment 格式，可直接塞进回复列表渲染）。"""
    text = (text or "").strip()
    if not text:
        raise UpstreamError("回复内容不能为空")
    if len(text) > 500:
        raise UpstreamError("回复不能超过 500 字")
    if not reply_to_comment_id or not reply_to_userid:
        raise UpstreamError("缺少被回复的评论信息，请刷新后重试")
    device = load_device()
    body = {
        "aid": 1967,
        "text": text,
        "group_id": str(item_id),
        "group_type": 15,
        "data_type": 1,
        "commit_source": 8,
        "reply_to_comment_id": str(reply_to_comment_id),
        "reply_to_userid": str(reply_to_userid),
        "business_param": {
            "book_id": str(book_id),
            "item_version": "0",
            "pos_v1": {"start_para_index": int(para),
                       "end_para_index": int(para),
                       "start_word_pos": 0, "end_word_pos": 0},
            "para_content": para_content or "",
        },
    }
    if reply_to_replyid:
        body["reply_to_replyid"] = str(reply_to_replyid)
    try:
        d = _signed_json_auth("POST", "/novel/commentapi/reply/add/v1/",
                              device, body=body,
                              extra_query={"compliance_status": "0"})
    except UpstreamError as e:
        m = re.search(r"^\[(\d+)\]", str(e))
        code = int(m.group(1)) if m else None
        if code == 103006:
            raise NotLoggedIn("登录已过期，请重新扫码登录")
        if code in _REPLY_ERRORS:
            raise UpstreamError(_REPLY_ERRORS[code])
        raise
    reply = (d.get("data") or {}).get("reply") or {}
    if not reply:
        raise UpstreamError("番茄接口未返回新回复，请刷新后查看是否已发送")
    return _norm_comment(reply)


def comment_add(book_id, item_id, para, para_content, text):
    """comment/add：发一条新的顶层段评（段评面板底部输入框用）。
    写接口认网页 sessionid（2026-11-28 已验证：早前 103006 是因为 sessionid
    没发到服务器，见 fq_sign_reference.signed_call 的 Cookie 合并修复）。
    这里只负责把请求发对并翻译错误码。"""
    text = (text or "").strip()
    if not text:
        raise UpstreamError("评论内容不能为空")
    if len(text) > 500:
        raise UpstreamError("评论不能超过 500 字")
    device = load_device()
    body = {
        "aid": 1967,
        "text": text,
        "group_id": str(item_id),
        "group_type": 15,
        "data_type": 1,
        "comment_type": 0,
        "commit_source": 2,
        "business_param": {
            "book_id": str(book_id),
            "item_version": "0",
            "pos_v1": {"start_para_index": int(para),
                       "end_para_index": int(para),
                       "start_word_pos": 0, "end_word_pos": 0},
            "para_content": para_content or "",
        },
    }
    try:
        d = _signed_json_auth("POST", "/novel/commentapi/comment/add/v1/",
                              device, body=body,
                              extra_query={"compliance_status": "0"})
    except UpstreamError as e:
        m = re.search(r"^\[(\d+)\]", str(e))
        code = int(m.group(1)) if m else None
        if code == 103006:
            raise NotLoggedIn("登录已过期，请重新扫码登录")
        if code in _REPLY_ERRORS:
            raise UpstreamError(_REPLY_ERRORS[code])
        raise
    comment = (d.get("data") or {}).get("comment_info") or {}
    if not comment:
        raise UpstreamError("番茄接口未返回新评论，请刷新后查看是否已发送")
    return _norm_comment(comment)


# ---------------------------------------------------------------- 本地书架
_shelf_lock = threading.Lock()
_settings_lock = threading.Lock()


def load_shelf():
    try:
        with open(_shelf_file()) as f:
            d = json.load(f)
        if isinstance(d, list):
            return d
    except Exception:
        pass
    return []


def save_shelf(items):
    with _shelf_lock:
        tmp = _shelf_file() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(items, f, ensure_ascii=False)
        os.replace(tmp, _shelf_file())
        _chmod600(_shelf_file())


def load_baseline():
    try:
        with open(_baseline_file()) as f:
            d = json.load(f)
        if isinstance(d, dict):
            out = {}
            for k, v in d.items():
                try:
                    out[str(k)] = int(v)
                except (TypeError, ValueError):
                    continue
            return out
    except Exception:
        pass
    return {}


def save_baseline(d):
    with _shelf_lock:
        tmp = _baseline_file() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, _baseline_file())
        _chmod600(_baseline_file())


# 阅读设置跟账号走（2026-11-28 新浏览器登录也要同步旧浏览器的字体/背景）：
# 服务端 settings.json 是主份；前端启动时拉，改设置时推，按 updated_at 比新旧。
def load_settings():
    try:
        with open(_settings_file()) as f:
            d = json.load(f)
        if isinstance(d, dict):
            return d
    except Exception:
        pass
    return {}


def clean_settings(d):
    # 只留已知字段并做轻量校验；非法值丢掉不整单拒绝，免得一次坏数据堵死同步。
    if not isinstance(d, dict):
        return {}
    out = {}
    if isinstance(d.get("font"), str) and d["font"]:
        out["font"] = d["font"]
    try:
        sz = float(d.get("size"))
        if 14 <= sz <= 32:
            out["size"] = int(sz) if sz == int(sz) else sz
    except (TypeError, ValueError):
        pass
    try:
        lh = float(d.get("lineHeight"))
        if 1.4 <= lh <= 2.6:
            out["lineHeight"] = lh
    except (TypeError, ValueError):
        pass
    w = d.get("width")
    if w == "auto" or (isinstance(w, (int, float)) and 560 <= w <= 1280):
        out["width"] = w
    if isinstance(d.get("theme"), str) and d["theme"]:
        out["theme"] = d["theme"]
    if isinstance(d.get("comments"), bool):
        out["comments"] = d["comments"]
    if isinstance(d.get("pageMode"), str) and d["pageMode"]:
        out["pageMode"] = d["pageMode"]
    try:
        out["v"] = int(d.get("v"))
    except (TypeError, ValueError):
        pass
    try:
        ts = int(d.get("updated_at"))
        if ts > 0:
            out["updated_at"] = ts
    except (TypeError, ValueError):
        pass
    return out


def save_settings(d):
    d = clean_settings(d)
    with _settings_lock:
        tmp = _settings_file() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, _settings_file())
        _chmod600(_settings_file())
    return d


def shelf_add(book):
    items = load_shelf()
    bid = str(book.get("book_id"))
    for it in items:
        if str(it.get("book_id")) == bid:
            return it
    entry = {
        "book_id": bid,
        "title": book.get("title", ""),
        "author": book.get("author", ""),
        "cover": book.get("cover", ""),
        "added_at": int(time.time()),
        "last_item_id": "",
        "last_item_title": "",
        "last_read_at": 0,
    }
    items.insert(0, entry)
    save_shelf(items)
    return entry


def shelf_remove(book_id):
    items = [it for it in load_shelf() if str(it.get("book_id")) != str(book_id)]
    save_shelf(items)
    return True


def shelf_has(book_id):
    """这本书在不在书架里：先查本地书架文件，没有再查账号书架（远程）。
    远程失败/未登录时只按本地结果算，不抛错（按钮状态宁可保守，不阻塞阅读页）。"""
    bid = str(book_id)
    if any(str(it.get("book_id")) == bid for it in load_shelf()):
        return True
    try:
        if not load_session().get("sessionid"):
            return False
        return any(str(it.get("book_id")) == bid for it in remote_shelf_list())
    except Exception:
        return False


def shelf_progress(book_id, item_id, item_title=""):
    items = load_shelf()
    for it in items:
        if str(it.get("book_id")) == str(book_id):
            it["last_item_id"] = str(item_id)
            it["last_item_title"] = item_title or it.get("last_item_title", "")
            it["last_read_at"] = int(time.time())
            save_shelf(items)
            return it
    return None


# 点开记录：book_id -> 最后一次点开时间（秒）。单独存一个文件，不放书架文件里，
# 因为账号书架的书可能不在本地书架里（9/10 本都是），而点开也要能记、能排序。
def _load_opened():
    try:
        with open(_opened_file()) as f:
            d = json.load(f)
        if isinstance(d, dict):
            return d
    except Exception:
        pass
    return {}


def _save_opened(d):
    try:
        tmp = _opened_file() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, _opened_file())
    except Exception:
        pass


def shelf_opened(book_id):
    """点开一本书开始读：记 opened.json（供书架“最近打开”排序用）。
    不碰官方进度，也不改书架归属（账号/本地 badge 不变）。"""
    d = _load_opened()
    d[str(book_id)] = int(time.time())
    _save_opened(d)
    return True


# ---------------------------------------------------------------- 账号登录 + 远程书架
class NotLoggedIn(RuntimeError):
    """未登录账号（sessionid 缺失或过期）。"""


_session_lock = threading.Lock()
_sessions = {}  # 按数据目录缓存：缺失=未加载；{}=无会话；{sessionid, name, ...}=已登录

_PASSPORT_QS = ("next=https://fanqienovel.com/&aid=2503&app_name=novelapp"
                "&version_code=57700&device_platform=web&channel=novel"
                "&sdk_version=1.6.1&passport_sdk_version=2.0.0&new_user=0")
_SHELF_QS = "aid=1967&iid=0&version_code=57700&update_version_code=57700"
_LOGIN_ERR_CODES = (-1, 101108, 101119)


def load_session():
    """读已保存的会话（sessionid + 显示名）；没有则返回 {}。
    注意：空结果不缓存——进程启动时若尚未登录会读到 {}，之后用户扫码登录
    写出 session.json 后，下一次调用必须重新读文件，否则长驻进程永远拿不到登录态
    （2026-11-28 段评回复 401 的根因）。"""
    with _session_lock:
        key = _data_dir()
        cur = _sessions.get(key)
        if cur is None or cur == {}:
            try:
                with open(_session_file()) as f:
                    d = json.load(f)
                cur = d if isinstance(d, dict) and d.get("sessionid") else {}
            except Exception:
                cur = {}
            _sessions[key] = cur
        return cur


def save_session(sessionid, name="", cookies=None):
    with _session_lock:
        d = {"sessionid": sessionid, "name": name or "",
             "saved_at": int(time.time())}
        if cookies:
            # 登录跳转拿到的整套 cookie（VS Code 插件也是存整串 cookie 只发往官方域名）；
            # 只存文件（600），不进日志/响应
            d["cookies"] = {k: v for k, v in cookies.items()
                            if isinstance(k, str) and isinstance(v, str)}
        tmp = _session_file() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, _session_file())
        _chmod600(_session_file())
        _sessions[_data_dir()] = d
        return d


def clear_session():
    with _session_lock:
        _sessions[_data_dir()] = {}
        try:
            os.remove(_session_file())
        except OSError:
            pass


def _session_cookies():
    s = load_session()
    sid = s.get("sessionid")
    if not sid:
        raise NotLoggedIn("未登录")
    cookies = s.get("cookies")
    if isinstance(cookies, dict) and cookies:
        return dict(cookies)
    return {"sessionid": sid}


def _diag(msg):
    """诊断日志：只写状态/键名/步骤，绝不写 token、URL、cookie 值。
    同时写 stderr（journal）和本地文件（stderr 有时丢行时兜底）。"""
    line = "[fq-diag] %s\n" % msg
    try:
        sys.stderr.write(line)
        sys.stderr.flush()
    except Exception:
        pass
    try:
        with open(os.path.join(BASE_DIR, "diag.log"), "a") as f:
            f.write(line)
    except Exception:
        pass


def _web_get_json(url, cookies=None):
    """带 cookie 的 GET，返回原始 JSON（不校验 code，由调用方判断登录态）。"""
    _throttle_plain()
    r = requests.get(url, headers={"User-Agent": UA_WEB, "Referer": WEB_BASE + "/",
                                   "Accept": "application/json, text/plain, */*"},
                     cookies=cookies, timeout=25)
    if not r.content:
        raise UpstreamError("番茄接口返回空响应（可能被风控），请稍后再试")
    try:
        return r.json()
    except Exception:
        raise UpstreamError("番茄接口返回了无法解析的数据")


def _web_post_json(url, body, cookies=None):
    """带 cookie 的 POST（JSON body），返回原始 JSON。"""
    _throttle_plain()
    r = requests.post(url, json=body,
                      headers={"User-Agent": UA_WEB, "Referer": WEB_BASE + "/",
                               "Accept": "application/json, text/plain, */*",
                               "Content-Type": "application/json"},
                      cookies=cookies, timeout=25)
    if not r.content:
        raise UpstreamError("番茄接口返回空响应（可能被风控），请稍后再试")
    try:
        return r.json()
    except Exception:
        raise UpstreamError("番茄接口返回了无法解析的数据")


def _remote_get(path, cookies):
    """读接口：登录错误转 NotLoggedIn，其他非 0 code 转 UpstreamError。"""
    d = _web_get_json(WEB_BASE + path, cookies=cookies)
    code = d.get("code")
    if code in _LOGIN_ERR_CODES:
        raise NotLoggedIn("未登录")
    if code not in (0, None):
        raise UpstreamError("番茄接口报错：%s" % (d.get("message") or code))
    return d


def _remote_post(path, body, cookies):
    d = _web_post_json(WEB_BASE + path, body, cookies=cookies)
    code = d.get("code")
    if code in _LOGIN_ERR_CODES:
        raise NotLoggedIn("未登录")
    if code not in (0, None):
        raise UpstreamError("番茄接口报错：%s" % (d.get("message") or code))
    return d


def _display_name(info):
    """从 user info 里找显示名：user_name / name / nickname / screen_name。"""
    for scope in (info.get("data") or {}, info):
        if isinstance(scope, dict):
            for k in ("user_name", "name", "nickname", "screen_name"):
                v = scope.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
    return ""


def qr_get_code():
    """取登录二维码：返回 {qrcode, token, expire_time}。"""
    d = _web_get_json(f"{WEB_BASE}/passport/web/get_qrcode/?{_PASSPORT_QS}")
    data = d.get("data") or {}
    if data.get("error_code") not in (0, None) \
            or not data.get("qrcode") or not data.get("token"):
        raise UpstreamError("获取登录二维码失败，请稍后再试")
    return {"qrcode": data["qrcode"], "token": data["token"],
            "expire_time": data.get("expire_time") or 0}


def qr_check(token):
    """查扫码状态：返回 {status, redirect_url, data_keys}。
    redirect_url 找不到时为 ""；data_keys 只含键名（不含值），供排查用。"""
    d = _web_get_json(
        f"{WEB_BASE}/passport/web/check_qrconnect/?{_PASSPORT_QS}&token={token}")
    data = d.get("data") or {}
    status = str(data.get("status") or "")
    redirect = ""
    for k in ("redirect_url", "next_url", "url", "desc_url"):
        v = data.get(k)
        if isinstance(v, str) and v.startswith("http"):
            redirect = v
            break
    ud = data.get("user_data")
    ud_keys = sorted(ud.keys()) if isinstance(ud, dict) else []
    # session_key 是确认后返回的会话凭证（不记日志，只在内存里传给 qr_complete 当兜底）
    sk = ud.get("session_key") if isinstance(ud, dict) else None
    return {"status": status, "redirect_url": redirect,
            "data_keys": [k for k in data.keys()],
            "user_data_keys": ud_keys,
            "session_key": sk if isinstance(sk, str) and sk else ""}


def qr_complete(redirect_url, session_key=""):
    """跟随跳转取 sessionid，校验后保存。返回 {logged_in, name}。
    校验和后续请求都带跳转拿到的整套 cookie（不只 sessionid），
    与 VS Code 插件存整串 cookie 的做法一致。
    手动跟随跳转并手动解析每跳的 Set-Cookie：requests 的 cookiejar
    会因 Domain 不匹配悄悄丢弃 cookie（实测：响应发了 2 条 Set-Cookie，
    jar 里却是 0 个），所以直接从响应头里取。
    兜底：若跳转没拿到 sessionid，改用确认时返回的 session_key
    直接当 sessionid 去校验（字节 passport 的会话凭证，不记日志）。"""
    from urllib.parse import urlparse
    sess = requests.Session()
    sess.headers.update({"User-Agent": UA_WEB, "Referer": WEB_BASE + "/"})
    _throttle_plain()
    url = redirect_url
    _diag("qr_complete redirect host=%s" % (urlparse(url).netloc or "",))
    manual = {}
    for hop in range(10):
        r = sess.get(url, timeout=25, allow_redirects=False)
        loc = r.headers.get("Location", "")
        try:
            sc_list = r.raw.headers.getlist("Set-Cookie")
        except Exception:
            sc_list = [r.headers["Set-Cookie"]] if "Set-Cookie" in r.headers else []
        _diag("qr_complete sc_list_len=%d type=%s" % (len(sc_list), type(sc_list).__name__))
        for sc in sc_list:
            # 手动拆 Set-Cookie：第一段是 name=value（值不记日志），其余是属性
            try:
                parts = [p.strip() for p in str(sc).split(";")]
                if not parts or "=" not in parts[0]:
                    _diag("qr_complete set-cookie unparsable len=%d" % len(str(sc)))
                    continue
                nm, val = parts[0].split("=", 1)
                nm = nm.strip()
                attrs = {}
                for p in parts[1:]:
                    if "=" in p:
                        ak, av = p.split("=", 1)
                        attrs[ak.strip().lower()] = av.strip()
                manual[nm] = val
                _diag("qr_complete set-cookie name=%s domain=%s path=%s"
                      % (nm, attrs.get("domain", ""), attrs.get("path", "")))
            except Exception:
                _diag("qr_complete set-cookie parse-error")
                pass
        _diag("qr_complete hop=%d status=%d host=%s set_cookie=%d location_host=%s"
              % (hop, r.status_code, urlparse(url).netloc or "", len(sc_list),
                 urlparse(loc).netloc if loc else ""))
        if r.status_code in (301, 302, 303, 307, 308) and loc:
            url = requests.compat.urljoin(url, loc)
            continue
        break
    cookies = requests.utils.dict_from_cookiejar(sess.cookies)
    cookies.update(manual)
    _diag("qr_complete cookies=%s" % ",".join(sorted(cookies.keys())))
    sid = None
    for k, v in cookies.items():
        if k.lower() == "sessionid":
            sid = v
            break
    if not sid and session_key:
        # 跳转没给 sessionid：用确认时返回的 session_key 直接当 sessionid 试
        _diag("qr_complete fallback session_key")
        sid = session_key
        cookies = {"sessionid": sid}
    if not sid:
        _diag("qr_complete no sessionid")
        raise UpstreamError("登录跳转后未拿到会话，请重新扫码")
    info = _web_get_json(f"{WEB_BASE}/api/user/info/v2", cookies=cookies)
    code = info.get("code")
    _diag("qr_complete verify code=%s" % (code,))
    if code in _LOGIN_ERR_CODES:
        raise UpstreamError("登录校验失败，请重新扫码")
    name = _display_name(info)
    save_session(sid, name, cookies=cookies)
    return {"logged_in": True, "name": name}


def check_login():
    """登录态探针：返回 {logged_in, name}。未登录返回 False，不抛错。"""
    s = load_session()
    sid = s.get("sessionid")
    if not sid:
        return {"logged_in": False, "name": ""}
    info = _web_get_json(f"{WEB_BASE}/api/user/info/v2", cookies={"sessionid": sid})
    if info.get("code") in _LOGIN_ERR_CODES:
        return {"logged_in": False, "name": ""}
    return {"logged_in": True, "name": _display_name(info)}


def _as_list(v):
    """把响应里的列表取出来：本身是 list，或 dict 里 data_list/list/items。"""
    if isinstance(v, list):
        return v
    if isinstance(v, dict):
        for k in ("data_list", "list", "items", "book_list"):
            if isinstance(v.get(k), list):
                return v[k]
    return []


def remote_shelf_list():
    """远程书架列表：[{book_id, group_name, add_shelf_time, ...}]。"""
    d = _remote_get(f"/reading/bookapi/bookshelf/info/v1/?{_SHELF_QS}",
                    _session_cookies())
    return _as_list((d.get("data") or {}).get("book_shelf_info"))


def remote_progress():
    """阅读进度：[{book_id, item_id, read_timestamp}]。"""
    d = _remote_get("/api/reader/book/progress", _session_cookies())
    return _as_list(d.get("data"))


def saas_upload_progress(book_id, item_id, read_progress=0, total_paras=0):
    """saas RPC 上传阅读进度（网页→App 段落同步用）：POST
    /reading/bookapi/read_progress/upload/v，JSON，同一套 four-god 签名 + session。
    关键：服务端不是从 paragraph_id 字段取段落，而是从
    progress_pos_info_v2.start_container_index 取——实测只传 paragraph_id
    会被存成 '0'，start_container_index=段落序号 才会把 paragraph_id 存对
    （2026-11-28，ch15 para 35 验证：start_container_index=35 → 回读
    paragraph_id='35'；=0 → 回读 '0'）。App 合并时读的就是这个
    paragraph_id（progress/a.java），所以必须走这条路，老 update_progress
    只写 read_progress，App 读不到段落，手机永远开在章头。
    total_paras 用于算 page_progress_rate（段落/总段数），不知道就传 0。
    成功返回 code 0。"""
    device = load_device()
    para = int(read_progress or 0)
    rate = (para / total_paras) if total_paras else 0.0
    body = {"books": [{
        "book_id": str(book_id),
        "item_id": str(item_id),
        "book_type": 0,
        "read_timestamp_ms": int(time.time() * 1000),
        "page_progress_rate": rate,
        "paragraph_id": str(para),
        "paragraph_offset": 0,
        "progress_pos_info_v2": {"start_container_index": para,
                                 "start_element_index": 0,
                                 "start_element_offset": 0},
        "genre_type": 0,
        "tone_id": 0,
        "check_timestamp": False,
        "channel_id": 0,
        "cur_channel_id": 0,
        "current_play_time": 0,
        "progress_type": 0,
        "is_local_book": False,
        "page_index": 0,
        "listen_and_read": False,
    }]}
    r = FQ.signed_call("POST", "/reading/bookapi/read_progress/upload/v",
                       device, body=body, cookies=_session_cookies())
    r.raise_for_status()
    d = r.json()
    if d.get("code") != 0:
        raise UpstreamError("saas 进度上传失败：%s" % (d.get("message") or d.get("code")))
    return d


def saas_read_progress(book_id):
    """saas RPC 读官方进度：POST /reading/bookapi/read_progress/get/v，
    返回 ApiItemInfo（{book_id, item_id, paragraph_id, paragraph_offset,
    read_timestamp_ms, ...}），无记录时返回 None。
    老接口 /api/reader/book/progress 的 read_progress 会被 saas 上传清零
    （两接口共用一条服务端记录，后写的覆盖前写的段落字段），所以网页读
    官方进度要走这里拿 paragraph_id，见 book_progress。"""
    device = load_device()
    r = FQ.signed_call("POST", "/reading/bookapi/read_progress/get/v",
                       device, body={"book_ids": {"0": [int(book_id)]}},
                       cookies=_session_cookies())
    r.raise_for_status()
    d = r.json()
    if d.get("code") != 0:
        raise UpstreamError("saas 进度读取失败：%s" % (d.get("message") or d.get("code")))
    for it in (d.get("data") or []):
        if isinstance(it, dict) and str(it.get("book_id")) == str(book_id):
            return it
    return None


def _ts_to_sec(ts):
    """时间戳归一到秒：微秒(16位)/毫秒(13位)/秒(10位)都接受。"""
    try:
        v = int(ts or 0)
    except (TypeError, ValueError):
        return 0
    if v > 10 ** 15:
        return v // 10 ** 6
    if v > 10 ** 12:
        return v // 1000
    return v


def remote_set_progress(book_id, item_id, read_progress=0):
    """上报阅读进度到官方（网页→App 同步用）：段落序号 read_progress（0 起），
    index 照传 0（服务端不以它为准）。成功返回 code 0 / '上传阅读进度成功'。
    read_timestamp 必须用毫秒：官方 App 反编译证实（2026-11-28，jadx，v7.4.7.32），
    App 合并服务端进度时拿本地毫秒时间戳跟服务端 readTimestampMs 比，
    服务端时间戳更新才采信；之前传秒（约 1.79e9），App 当成 1970 年的时间戳，
    永远比本地毫秒时间戳（约 1.79e12）旧，段落就永远不同步到手机。
    网页自己读回来时 book_progress / _to_sec 都会把毫秒转回秒，不受影响。"""
    return _remote_post("/api/reader/book/update_progress",
                        {"book_id": str(book_id), "item_id": str(item_id),
                         "read_progress": int(read_progress or 0),
                         "index": 0,
                         "read_timestamp": str(int(time.time() * 1000)),
                         "genre_type": 0},
                        _session_cookies())


def remote_progress_is_forward(book_id, item_id):
    """只往前写守卫（服务端兜底）：判断把进度写到 item_id 这一章，会不会倒退官方进度。
    返回 True 表示可以写；返回 False 表示会倒退，应跳过这次写回。
    背景：前端守卫用的 officialProg 只在进章时拉一次，之后官方进度变了（手机 App
    读到了更远的章）前端不知道，还会按旧值放行写回，把手机的新进度抹掉。
    服务端每次写回前都现拉官方进度比对，才是可靠的最后一道防线。
    比对失败时（官方拉不到、目录拉不到、章节不在目录里）默认放行，不因一次
    查询失败就断了同步；前端守卫仍是第一道防线。
    官方章节优先走 saas get（老接口的章节虽也对，但为彻底脱离老接口，
    守卫也改走 saas；saas 失败时回退老接口，再失败放行）。"""
    try:
        info = saas_read_progress(book_id)
        off = str((info or {}).get("item_id") or "")
    except Exception:
        try:
            prog = remote_progress()
        except Exception:
            return True
        off = ""
        for p in prog:
            if isinstance(p, dict) and str(p.get("book_id")) == str(book_id):
                off = str(p.get("item_id") or "")
                break
    if not off or off == str(item_id):
        return True
    try:
        cat = book_catalog(book_id)
    except Exception:
        return True
    flat = [str(c.get("item_id")) for v in (cat.get("volumes") or [])
            for c in (v.get("chapters") or [])]
    try:
        new_idx = flat.index(str(item_id))
        off_idx = flat.index(off)
    except ValueError:
        return True
    return new_idx >= off_idx


def remote_simple_info(ids):
    """书籍简要信息：[{book_id, book_name, author_name, thumb_url, ...}]。"""
    d = _remote_post("/api/book/simple/info",
                     {"book_ids": [str(i) for i in ids]}, _session_cookies())
    return _as_list(d.get("data"))


def remote_multidetail(books):
    """书架详情：data.detail_list，每项含当前章节/总章节等。"""
    d = _remote_post("/api/bookshelf/multidetail",
                     {"books": [{"book_id": str(b["book_id"]),
                                 "item_id": str(b.get("item_id") or "")}
                                for b in books]}, _session_cookies())
    return _as_list((d.get("data") or {}).get("detail_list"))


def remote_multidetail_cached(books):
    """带缓存的 multidetail：同一 (book_id, item_id) 的书名/作者/封面/章节名
    不会变，缓存 10 分钟（复用 _meta_cache，与目录同一 TTL）。
    只对未命中的书调一次批量接口，再按原顺序拼回，保证调用方看到的顺序不变。"""
    out = [None] * len(books)
    miss = []
    miss_idx = []
    for i, b in enumerate(books):
        key = "multidetail:%s:%s" % (b.get("book_id"), b.get("item_id") or "")
        hit = _meta_cache_get(key)
        if hit is not None:
            out[i] = hit
        else:
            miss.append(b)
            miss_idx.append(i)
    if miss:
        fetched = remote_multidetail(miss)
        by_id = {}
        for dd in fetched:
            if isinstance(dd, dict) and dd.get("book_id"):
                by_id[str(dd["book_id"])] = dd
        for j, m in enumerate(miss):
            dd = by_id.get(str(m.get("book_id")))
            if dd is None:
                continue
            key = "multidetail:%s:%s" % (m.get("book_id"), m.get("item_id") or "")
            _meta_cache_set(key, dd)
            out[miss_idx[j]] = dd
    return [d for d in out if d is not None]


def book_progress(book_id):
    """单本书的官方进度（轻量版，供阅读页弹“进度不一致”提示用）：
    优先走 saas get（约 0.6s），失败回退老接口 remote_progress；
    不拉书架列表和 multidetail，比整个 merged_shelf（约 2.8s）快得多。返回
    {item_id, item_title, read_progress, read_timestamp}，无记录时 item_id 为 ""。
    章节名从已缓存的目录里按 item_id 查，目录本身有 10 分钟缓存，几乎不花时间。
    官方进度接口约 0.6-1 秒，阅读页每次打开/翻章都要调；缓存 10 秒，
    连续翻章时几乎不花时间。注意：写回时的“只往前写”守卫直接调 saas get
    （失败回退 remote_progress），不走这里，所以缓存不影响写入安全。"""
    key = "bprog:%s" % book_id
    cached = _short_cache_get(key, 10)
    if cached is not None:
        return cached
    # 优先走 saas get：段落（paragraph_id）只有 saas 上传才写对，老接口的
    # read_progress 会被 saas 上传清零（两接口共用一条记录，后写的覆盖）。
    # saas 失败时回退老接口。
    item_id = ""
    para = 0
    ts = 0
    try:
        info = saas_read_progress(book_id)
        if info:
            item_id = str(info.get("item_id") or "")
            try:
                para = int(info.get("paragraph_id") or 0)
            except (TypeError, ValueError):
                para = 0
            ts = _ts_to_sec(info.get("read_timestamp_ms") or info.get("read_timestamp"))
    except Exception:
        info = None
    if not item_id:
        prog = None
        for p in remote_progress():
            if isinstance(p, dict) and str(p.get("book_id")) == str(book_id):
                prog = p
                break
        if not prog:
            out = {"item_id": "", "item_title": "",
                   "read_progress": 0, "read_timestamp": 0}
            _short_cache_set(key, out)
            return out
        item_id = str(prog.get("item_id") or "")
        try:
            para = int(prog.get("read_progress") or 0)
        except (TypeError, ValueError):
            para = 0
        ts = _ts_to_sec(prog.get("read_timestamp"))
    title = ""
    if item_id:
        try:
            cat = book_catalog(book_id)
            for v in cat.get("volumes") or []:
                for c in v.get("chapters") or []:
                    if str(c.get("item_id")) == item_id:
                        title = c.get("title") or ""
                        break
                if title:
                    break
        except Exception:
            title = ""
    out = {"item_id": item_id, "item_title": title,
           "read_progress": para, "read_timestamp": ts}
    _short_cache_set(key, out)
    return out


def remote_check(book_id):
    """是否在书架：返回 data（未登录抛 NotLoggedIn）。"""
    d = _remote_get(
        f"/reading/bookapi/bookshelf/check/v1/?{_SHELF_QS}&book_id={book_id}",
        _session_cookies())
    return d.get("data") or {}


def remote_add(book_id):
    """加入远程书架。"""
    return _remote_post("/reading/bookapi/bookshelf/add/v?aid=1967",
                        {"add_book_source": 0,
                         "identify_data": [{"asterisked": False,
                                            "book_id": str(book_id),
                                            "book_type": 0,
                                            "modify_time": int(time.time() * 1000)}]},
                        _session_cookies())


def remote_delete(book_id):
    """移出远程书架。"""
    return _remote_post("/reading/bookapi/bookshelf/delete/v?aid=1967",
                        {"identify_data": [{"book_id": str(book_id),
                                            "book_type": 0,
                                            "modify_time": int(time.time() * 1000)}]},
                        _session_cookies())


def remote_update(book_id, group_name):
    """远程书架分组移动。"""
    return _remote_post("/reading/bookapi/bookshelf/update/v?aid=1967",
                        {"book_data": [{"book_id": str(book_id),
                                        "group_name": group_name or "",
                                        "is_pin": False,
                                        "modify_time": int(time.time() * 1000)}]},
                        _session_cookies())


def merged_shelf():
    """本地书架 + 账号书架合并。返回 {logged_in, name, items, remote_error?}。
    items 每项沿用本地字段 + source（account/local/both）+ group_name。
    未登录时只返回本地书架；远程拉取失败（非登录原因）时同样降级并附 remote_error。
    每项还带 order（当前章节号）、serial_count（总章节数）、has_read（点进去
    读过）、has_update（加入书架后出了新章节）、update_count（加入后新增的
    章节数）、last_opened_at（最后一次点开时间，见 opened.json）；items 按“有更新 >
    读过 > 最近打开/阅读 > 最近加入”排好序（实时：点开一本就立刻排到同组最前）。"""
    local = load_shelf()
    local_by_id = {str(it.get("book_id")): it for it in local}
    # 更新基线：首次见到一本书时记下当时的总章节数，之后总章节数变大就是
    # “加入书架后出了新章节”。老书没有历史记录，首次按当前数建基线（不亮
    # 更新），之后的更新才会亮——这是迁移时唯一能做的（2026-11-28 纠正：
    # 更新标识应是加入后更新，不是未读章节）。
    baseline_map = load_baseline()
    baseline_dirty = False

    def _shelf_sort_key(it):
        # 有更新的在前，其次点进去读过的，再按最近一次打开/阅读、加入时间。
        # 最近一次 = max(最后阅读时间, 最后点开时间)：手机上读了会推上去，
        # 网页上点开也会立刻推上去（实时排序）。
        recency = max(it.get("last_read_at") or 0, it.get("last_opened_at") or 0)
        return (0 if it.get("has_update") else 1,
                0 if it.get("has_read") else 1,
                -recency,
                -(it.get("added_at") or 0))

    opened = _load_opened()

    def _local_only(logged_in, name, remote_error=None):
        items = [dict(it, source="local", group_name="",
                      order=0, serial_count=0,
                      has_read=bool(it.get("last_item_id")),
                      has_update=False, update_count=0,
                      last_opened_at=opened.get(str(it.get("book_id")), 0) or 0)
                 for it in local]
        items.sort(key=_shelf_sort_key)
        out = {"logged_in": logged_in, "name": name, "items": items}
        if remote_error:
            out["remote_error"] = remote_error
        return out

    # 登录态不再单独探针：check_login() 要多打一次 /api/user/info/v2（约 0.7s），
    # 而书架列表/进度接口本身就会在登录失效时报 NotLoggedIn，直接用它们探活。
    # 名字从本地 session.json 取（登录时已存），不走接口。未登录（无 sessionid）
    # 直接返回本地书架。
    _sess = load_session()
    if not _sess.get("sessionid"):
        return _local_only(False, "")
    name = _sess.get("name", "")

    try:
        # 书架列表和阅读进度是两个独立的官方接口，串行要等两次往返（各约 0.6-0.7s）。
        # 用 ThreadPoolExecutor 并行拉：GIL 在 socket 等待时会释放，I/O 密集任务
        # 用线程是标准做法（2026 年各家指南一致）；只用 2 个 worker，不超官方限流。
        # 任一失败要能单独感知：不用 executor.map（一个抛错会连累整批），改用
        # submit + result() 逐个取，失败的那个抛给外层 except 做降级。
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_list = pool.submit(remote_shelf_list)
            fut_prog = pool.submit(remote_progress)
            remote_list = fut_list.result()
            progress = fut_prog.result()
    except NotLoggedIn:
        return _local_only(False, name)
    except UpstreamError as e:
        return _local_only(True, name, str(e))

    prog_by_id = {}
    for p in progress:
        if isinstance(p, dict) and p.get("book_id"):
            prog_by_id[str(p["book_id"])] = p

    def _to_sec(v):
        try:
            v = int(v)
        except (TypeError, ValueError):
            return 0
        return v // 1000 if v > 10 ** 12 else v

    books_for_detail = []
    for rb in remote_list:
        if isinstance(rb, dict) and rb.get("book_id"):
            bid = str(rb["book_id"])
            # 当前章节取“较新的那份进度”：远程是官方进度（手机上读了会更新），
            # 本地是网页上点开/翻章时 shelf_progress 写的时间。谁新用谁——
            # 不然网页上往回翻到 16 章，官方还停在 17 章（往回不同步是故意的，
            # 免得把手机的阅读位置推回去），书架就会一直显示 17 章（2026-11-28 实测）。
            remote_item = str((prog_by_id.get(bid) or {}).get("item_id") or "")
            remote_ts = _to_sec((prog_by_id.get(bid) or {}).get("read_timestamp"))
            loc0 = local_by_id.get(bid)
            local_item = str((loc0 or {}).get("last_item_id") or "")
            local_ts = (loc0.get("last_read_at") if loc0 else 0) or 0
            item_id = local_item if (local_item and local_ts > remote_ts) else remote_item
            books_for_detail.append({"book_id": bid, "item_id": item_id})
    details = {}
    if books_for_detail:
        try:
            for dd in remote_multidetail_cached(books_for_detail):
                if isinstance(dd, dict) and dd.get("book_id"):
                    details[str(dd["book_id"])] = dd
        except NotLoggedIn:
            return _local_only(False, name)
        except UpstreamError as e:
            return _local_only(True, name, str(e))

    items = []
    seen = set()
    for rb in remote_list:
        if not isinstance(rb, dict) or not rb.get("book_id"):
            continue
        bid = str(rb["book_id"])
        det = details.get(bid) or {}
        prog = prog_by_id.get(bid) or {}
        loc = local_by_id.get(bid)
        # 当前章节 = 详情（已按较新的那份进度去拉）→ 远程 → 本地。
        # 详情就是按 effective item_id 拉的，所以 det.item_id 已经是较新的那章。
        last_item_id = str(det.get("item_id") or prog.get("item_id") or "")
        last_item_title = det.get("item_show_title") or ""
        if not last_item_id and loc:
            last_item_id = str(loc.get("last_item_id") or "")
            last_item_title = loc.get("last_item_title") or last_item_title
        # 本地比远程新（网页上刚翻过章）时，章节和标题以本地为准——
        # 详情虽然是按本地章拉的，但标题仍可能取自远程，统一用本地的。
        _remote_ts = _to_sec(prog.get("read_timestamp"))
        _local_ts = (loc.get("last_read_at") if loc else 0) or 0
        if loc and loc.get("last_item_id") and _local_ts > _remote_ts:
            last_item_id = str(loc.get("last_item_id"))
            last_item_title = loc.get("last_item_title") or last_item_title
        # 最后阅读时间取远程和本地较新的那个：远程是官方进度的时间（手机上读了
        # 会更新），本地是网页上点开/翻章时 shelf_progress 写的时间。取 max，
        # 所以网页上点开一本就会立刻变成“最近读过”，回书架就排到同组最前（实时排序）。
        # 之前这里是“远程优先、本地只当兜底”，导致本地刚点开的时间被旧的远程时间盖住，
        # 点开的书排不上去（2026-11-28 实测）。
        last_read_at = max(_to_sec(prog.get("read_timestamp")),
                           (loc.get("last_read_at") if loc else 0) or 0)
        added_at = (loc.get("added_at") if loc and loc.get("added_at")
                    else _to_sec(rb.get("add_shelf_time")))
        # 有更新 = 加入书架后出了新章节：当前总章节数 > 加入时（首次见到时）
        # 记下的总章节数。跟读没读过无关——书更新是书的事，没读完的章节
        # 不算更新。之前是“读过且不在最新章节”，那其实是未读章节数，刚加
        # 进来的书还没读也会亮更新，意思不对（2026-11-28 纠正）。
        order = int(det.get("order") or 0)
        serial_count = int(det.get("serial_count") or 0)
        # 注意：det.item_id 在没进度时会默认回第一章，不能拿它当“读过”的证据；
        # “读过”只认远程进度或本地进度的 last_item_id。
        has_read = bool(prog.get("item_id")
                        or (loc and loc.get("last_item_id")))
        baseline = baseline_map.get(bid)
        if serial_count > 0 and baseline is None:
            baseline_map[bid] = serial_count
            baseline_dirty = True
            baseline = serial_count
        has_update = bool(serial_count > 0 and baseline is not None
                          and serial_count > baseline)
        update_count = (serial_count - baseline) if has_update else 0
        items.append({
            "book_id": bid,
            "title": det.get("book_name") or (loc.get("title") if loc else "") or "",
            "author": det.get("author_name") or (loc.get("author") if loc else "") or "",
            "cover": det.get("thumb_url") or (loc.get("cover") if loc else "") or "",
            "added_at": added_at,
            "last_item_id": last_item_id,
            "last_item_title": last_item_title,
            "last_read_at": last_read_at,
            "last_opened_at": opened.get(bid, 0) or 0,
            "read_progress": int(prog.get("read_progress") or 0),
            "source": "both" if loc else "account",
            "group_name": rb.get("group_name") or "",
            "order": order,
            "serial_count": serial_count,
            "has_read": has_read,
            "has_update": has_update,
            "update_count": update_count,
        })
        seen.add(bid)
    for it in local:
        bid = str(it.get("book_id"))
        if bid not in seen:
            items.append(dict(it, source="local", group_name="",
                              order=0, serial_count=0,
                              has_read=bool(it.get("last_item_id")),
                              has_update=False, update_count=0,
                              last_opened_at=opened.get(bid, 0) or 0))
    if baseline_dirty:
        save_baseline(baseline_map)
    items.sort(key=_shelf_sort_key)
    return {"logged_in": True, "name": name, "items": items}


# ---------------------------------------------------------------- 小缓存
_meta_cache = {}
_meta_cache_lock = threading.Lock()


def _meta_cache_get(key):
    with _meta_cache_lock:
        ent = _meta_cache.get(key)
        if ent and time.time() - ent[0] < META_CACHE_TTL:
            return ent[1]
        return None


def _meta_cache_set(key, val):
    with _meta_cache_lock:
        if len(_meta_cache) > 50:
            _meta_cache.clear()
        _meta_cache[key] = (time.time(), val)


# 短时缓存：进度（10 秒）与段评（60 秒）这类变化快、但重复读很多的数据。
# 与 _meta_cache（10 分钟）分开，避免把易变数据按 10 分钟缓存。
_short_cache = {}
_short_cache_lock = threading.Lock()


def _short_cache_get(key, ttl):
    with _short_cache_lock:
        ent = _short_cache.get(key)
        if ent and time.time() - ent[0] < ttl:
            return ent[1]
        return None


def _short_cache_set(key, val):
    with _short_cache_lock:
        if len(_short_cache) > 100:
            _short_cache.clear()
        _short_cache[key] = (time.time(), val)
