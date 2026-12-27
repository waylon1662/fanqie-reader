#!/usr/bin/env python3
"""番茄小说个人阅读站 v1 — HTTP 服务（标准库 http.server，无额外依赖）。

监听 127.0.0.1:8091（由 Caddy + Authelia 对外提供 HTTPS 访问）。
日志只记方法、路径、状态、耗时，绝不记请求体、设备身份或密钥。
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone, timedelta
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fanqie  # noqa: E402
from fanqie import NotLoggedIn, UpstreamError  # noqa: E402

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
HOST = os.environ.get("FQ_HOST", "127.0.0.1")
PORT = int(os.environ.get("FQ_PORT", "8091"))
# 公开托管多用户开关：FQ_MULTI_USER=1 时按浏览器 cookie（fq_uid）区分用户，
# 每人的番茄会话/书架互不干扰。未开启时（默认，私人站）不设 cookie、不分用户。
MULTI_USER = os.environ.get("FQ_MULTI_USER", "") in ("1", "true", "yes", "on")
# 反馈表单：存数据目录 feedback.jsonl（公开版即 /opt/fanqie-reader-pub/feedback.jsonl）。
# 私有版查看时合并读公开版同名文件（同机双实例部署时），公开版无查看权限。
DATA_DIR = os.environ.get("FQ_BASE_DIR", BASE_DIR)
FEEDBACK_FILE = os.environ.get("FQ_FEEDBACK_FILE") or os.path.join(DATA_DIR, "feedback.jsonl")
_feedback_lock = threading.Lock()
_feedback_hits = {}  # ip -> [timestamps]，简单限流防刷

STATIC_FILES = {
    "": ("index.html", "text/html; charset=utf-8"),
    "index.html": ("index.html", "text/html; charset=utf-8"),
    "book.html": ("book.html", "text/html; charset=utf-8"),
    "read.html": ("read.html", "text/html; charset=utf-8"),
    "app.js": ("app.js", "application/javascript; charset=utf-8"),
    "style.css": ("style.css", "text/css; charset=utf-8"),
    "favicon.png": ("favicon.png", "image/png"),
    "login-bg/bg1.webp": ("login-bg/bg1.webp", "image/webp"),
    "login-bg/bg2.webp": ("login-bg/bg2.webp", "image/webp"),
    "login-bg/bg3.webp": ("login-bg/bg3.webp", "image/webp"),
    "login-bg/bg4.webp": ("login-bg/bg4.webp", "image/webp"),
}

# ---- 头像代理（/api/avatar）----
# 书友头像是番茄 CDN 的 HEIC 图（.heic 后缀），Chrome/Firefox 解不了，
# 只能显示一个字。代理把它拉下来转成 JPEG 再吐给浏览器，并强制 https
# （原 URL 常是 http，HTTPS 页面会拦混合内容）。只允许番茄/字节图片域名，
# 防止被拿去当任意 URL 代理（SSRF）。转好的图按 URL 哈希落盘缓存。
AVATAR_CACHE_DIR = os.path.join(BASE_DIR, "avatar-cache")
AVATAR_ALLOWED_SUFFIXES = (".fqnovelpic.com", ".byteimg.com",
                           ".toutiaoimg.com", ".byteimg.net")
AVATAR_MAX_BYTES = 2 * 1024 * 1024
_HEIC_BRANDS = (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis",
                b"hevm", b"hevs", b"mif1", b"msf1")


def _is_heic(data, ctype):
    """按 Content-Type 或文件头（ftyp box）判断是不是 HEIC/HEIF。"""
    if ctype and ("heic" in ctype or "heif" in ctype):
        return True
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return data[8:12] in _HEIC_BRANDS
    return False


def _avatar_fetch(url):
    """拉一张头像并在需要时转 JPEG。返回 (bytes, content_type)，失败返回 None。
    结果按 URL 哈希落盘缓存，命中直接读盘。"""
    try:
        os.makedirs(AVATAR_CACHE_DIR, exist_ok=True)
    except OSError:
        return None
    key = hashlib.sha1(url.encode("utf-8")).hexdigest()
    cache_path = os.path.join(AVATAR_CACHE_DIR, key + ".jpg")
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "rb") as f:
                return f.read(), "image/jpeg"
        except OSError:
            pass
    try:
        r = requests.get(url, timeout=10, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/120.0 Safari/537.36",
            "Referer": "https://www.fanqie.com/",
        })
        if r.status_code != 200:
            return None
        data = r.content
        if not data or len(data) > AVATAR_MAX_BYTES:
            return None
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip()
        if _is_heic(data, ctype):
            # heif-convert（libheif-examples）转 JPEG；转失败就放弃，不回原图
            #（浏览器解不了 HEIC，回了也是坏图）。
            with tempfile.NamedTemporaryFile(
                    suffix=".heic", dir=AVATAR_CACHE_DIR,
                    delete=False) as src:
                src.write(data)
                src_path = src.name
            dst_path = src_path + ".jpg"
            try:
                p = subprocess.run(
                    ["heif-convert", src_path, dst_path],
                    capture_output=True, timeout=20)
                if p.returncode != 0 or not os.path.exists(dst_path):
                    return None
                with open(dst_path, "rb") as f:
                    data = f.read()
                ctype = "image/jpeg"
            finally:
                for p in (src_path, dst_path):
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
        if ctype not in ("image/jpeg", "image/png", "image/webp",
                         "image/gif", "image/avif"):
            ctype = "image/jpeg"
        try:
            with open(cache_path, "wb") as f:
                f.write(data)
        except OSError:
            pass
        return data, ctype
    except Exception:
        return None


def _avatar_allowed(url):
    """只放行番茄/字节图片域名，且强制走 https。返回归一化后的 URL 或 None。"""
    try:
        u = urlparse(url)
    except Exception:
        return None
    host = (u.hostname or "").lower()
    if not host or not any(host.endswith(s) for s in AVATAR_ALLOWED_SUFFIXES):
        return None
    if u.scheme == "http":
        url = "https://" + url[len("http://"):]
    elif u.scheme != "https":
        return None
    return url


# ---- 封面代理（/api/cover）----
# 书封面直连番茄 CDN（byteimg.com）一次要 1-2 秒，书架 10 本封面全灰占位。
# 代理拉下来落盘缓存（cover-cache/，按 URL 哈希），浏览器再配长缓存，
# 重复打开直接读盘/读浏览器缓存，不用再等 CDN。封面是 JPEG/PNG，不用转格式。
COVER_CACHE_DIR = os.path.join(BASE_DIR, "cover-cache")
COVER_MAX_BYTES = 2 * 1024 * 1024
_COVER_EXT = {"image/jpeg": ".jpg", "image/png": ".png",
              "image/webp": ".webp", "image/gif": ".gif"}


def _cover_fetch(url):
    """拉一张封面。返回 (bytes, content_type)，失败返回 None。
    按 URL 哈希落盘缓存，命中直接读盘。
    注意：封面 URL 是带签名的（?x-expires=…&x-signature=…），签名每次拉书架
    都会变，但图片本身不变；所以缓存键只用 URL 的 path（不含 query），
    否则同一张封面每次签名一变就缓存失效。取图时仍用完整签名 URL。"""
    try:
        os.makedirs(COVER_CACHE_DIR, exist_ok=True)
    except OSError:
        return None
    try:
        cache_key_src = urlparse(url).path or url
    except Exception:
        cache_key_src = url
    key = hashlib.sha1(cache_key_src.encode("utf-8")).hexdigest()
    for ctype, ext in _COVER_EXT.items():
        p = os.path.join(COVER_CACHE_DIR, key + ext)
        if os.path.exists(p):
            try:
                with open(p, "rb") as f:
                    return f.read(), ctype
            except OSError:
                pass
    try:
        r = requests.get(url, timeout=12, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/120.0 Safari/537.36",
            "Referer": "https://www.fanqie.com/",
        })
        if r.status_code != 200:
            return None
        data = r.content
        if not data or len(data) > COVER_MAX_BYTES:
            return None
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip()
        ext = _COVER_EXT.get(ctype)
        if not ext:
            return None
        try:
            tmp = os.path.join(COVER_CACHE_DIR, key + ext + ".tmp")
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, os.path.join(COVER_CACHE_DIR, key + ext))
        except OSError:
            pass
        return data, ctype
    except Exception:
        return None




def _feedback_files_for_view():
    files=[FEEDBACK_FILE]
    pub="/opt/fanqie-reader-pub/feedback.jsonl"
    if pub not in files and os.path.exists(pub):
        files.append(pub)
    return files

def _load_feedback(limit=200):
    items=[]
    for f in _feedback_files_for_view():
        try:
            with open(f,encoding="utf-8") as fh:
                for line in fh:
                    line=line.strip()
                    if not line: continue
                    try: items.append(json.loads(line))
                    except Exception: continue
        except OSError:
            continue
    items.sort(key=lambda x: x.get("ts",0), reverse=True)
    return items[:limit]

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FanQieReader/1.0"

    # ---- helpers ----
    def log_message(self, fmt, *args):
        pass  # 日志由 _log 统一记（不记请求体）

    def _log(self, status, ms):
        sys.stdout.write("%s %s -> %d (%.0fms)\n" % (
            self.command, self.path.split("?")[0], status, ms))
        sys.stdout.flush()

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._maybe_set_uid_cookie()
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, name, ctype):
        path = os.path.join(STATIC_DIR, name)
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            self._send_json({"ok": False, "error": "页面不存在"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # 缓存策略（按资源类型分桶，2026 年通用做法：不可变资源长缓存 + 可变文档每次重验）：
        # - HTML 是入口文档，引用带 ?v=N 的资源，必须每次重验（no-cache，命中时只回 304，
        #   不会重复下发正文），否则部署后用户还拿旧页面；
        # - CSS/JS 带 ?v=3 版本号，内容变 URL 就变，可长缓存 + immutable，重复访问零请求；
        # - 图片（favicon、登录墙背景）没带版本号，折中给 1 天，改了最迟一天后生效。
        if name.endswith(".html"):
            self.send_header("Cache-Control", "no-cache")
        elif name.endswith((".css", ".js")):
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        else:
            self.send_header("Cache-Control", "public, max-age=86400")
        self._maybe_set_uid_cookie()
        self.end_headers()
        self.wfile.write(body)

    # ---- 多用户：按 cookie 区分用户 ----
    def _maybe_set_uid_cookie(self):
        uid = getattr(self, "_pending_uid", None)
        if uid:
            self.send_header(
                "Set-Cookie",
                "fq_uid=%s; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax" % uid)
            self._pending_uid = None

    def _begin_request(self):
        """解析本次请求属于哪个用户（多用户模式才分用户）。
        返回 fanqie 上下文 token，请求结束时用 fanqie.reset_user 还原。
        未开启多用户时返回 None，不设 cookie。"""
        if not MULTI_USER:
            return None
        uid = None
        try:
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "fq_uid" and v:
                    uid = v.strip()
                    break
        except Exception:
            uid = None
        # 只认 32 位 hex（uuid4().hex），别的都当作无效、重新发一个
        if not uid or len(uid) != 32 or any(c not in "0123456789abcdef" for c in uid.lower()):
            uid = uuid.uuid4().hex
            self._pending_uid = uid
        return fanqie.set_user(uid)

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            return {}

    # ---- routing ----
    def do_GET(self):
        t0 = time.time()
        token = self._begin_request()
        try:
            status = self._route_get()
        except NotLoggedIn:
            self._send_json({"ok": False, "error": "未登录，请先扫码登录",
                             "code": "not_logged_in"}, 401)
            status = 401
        except UpstreamError as e:
            self._send_json({"ok": False, "error": str(e)}, 502)
            status = 502
        except Exception:
            traceback.print_exc()
            try:
                self._send_json({"ok": False, "error": "服务器内部错误"}, 500)
            except Exception:
                pass
            status = 500
        finally:
            if token is not None:
                fanqie.reset_user(token)
        self._log(status, (time.time() - t0) * 1000)

    def do_POST(self):
        t0 = time.time()
        token = self._begin_request()
        try:
            status = self._route_post()
        except NotLoggedIn:
            self._send_json({"ok": False, "error": "未登录，请先扫码登录",
                             "code": "not_logged_in"}, 401)
            status = 401
        except UpstreamError as e:
            self._send_json({"ok": False, "error": str(e)}, 502)
            status = 502
        except Exception:
            traceback.print_exc()
            try:
                self._send_json({"ok": False, "error": "服务器内部错误"}, 500)
            except Exception:
                pass
            status = 500
        finally:
            if token is not None:
                fanqie.reset_user(token)
        self._log(status, (time.time() - t0) * 1000)

    def do_DELETE(self):
        t0 = time.time()
        token = self._begin_request()
        try:
            status = self._route_delete()
        except NotLoggedIn:
            self._send_json({"ok": False, "error": "未登录，请先扫码登录",
                             "code": "not_logged_in"}, 401)
            status = 401
        except UpstreamError as e:
            self._send_json({"ok": False, "error": str(e)}, 502)
            status = 502
        except Exception:
            traceback.print_exc()
            try:
                self._send_json({"ok": False, "error": "服务器内部错误"}, 500)
            except Exception:
                pass
            status = 500
        finally:
            if token is not None:
                fanqie.reset_user(token)
        self._log(status, (time.time() - t0) * 1000)

    def _route_get(self):
        u = urlparse(self.path)
        path = u.path
        q = parse_qs(u.query)
        parts = [p for p in path.split("/") if p != ""]

        if not path.startswith("/api/"):
            name = path.lstrip("/")
            if name in STATIC_FILES:
                fname, ctype = STATIC_FILES[name]
                self._send_static(fname, ctype)
                return 200
            self._send_json({"ok": False, "error": "页面不存在"}, 404)
            return 404

        # ---- /api/* ----
        if path == "/api/search":
            kw = (q.get("q") or [""])[0].strip()
            if not kw:
                self._send_json({"ok": False, "error": "请输入书名或关键词"}, 400)
                return 400
            offset = int((q.get("offset") or ["0"])[0] or 0)
            self._send_json({"ok": True, "data": fanqie.search_books(kw, offset)})
            return 200

        if len(parts) == 3 and parts[0] == "api" and parts[1] == "book":
            self._send_json({"ok": True, "data": fanqie.book_detail(parts[2])})
            return 200

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "book" \
                and parts[3] == "catalog":
            self._send_json({"ok": True, "data": fanqie.book_catalog(parts[2])})
            return 200

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "book" \
                and parts[3] == "reviews":
            page = int((q.get("page") or ["1"])[0] or 1)
            self._send_json({"ok": True,
                             "data": fanqie.book_reviews(parts[2], page)})
            return 200

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "chapter":
            self._send_json({"ok": True,
                             "data": fanqie.fetch_chapter(parts[2], parts[3])})
            return 200

        if len(parts) == 6 and parts[0] == "api" and parts[1] == "chapter" \
                and parts[4] == "comments" and parts[5] == "stats":
            self._send_json({"ok": True,
                             "data": fanqie.comment_stats(parts[2], parts[3])})
            return 200

        if len(parts) == 5 and parts[0] == "api" and parts[1] == "chapter" \
                and parts[4] == "comments":
            para = int((q.get("para") or ["0"])[0] or 0)
            cursor = (q.get("cursor") or [""])[0]
            sort = int((q.get("sort") or ["1"])[0] or 1)
            self._send_json({"ok": True, "data": fanqie.comment_list(
                parts[2], parts[3], para, cursor, sort)})
            return 200

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "comment" \
                and parts[3] == "replies":
            cursor = (q.get("cursor") or [""])[0]
            self._send_json({"ok": True,
                             "data": fanqie.comment_replies(parts[2], cursor)})
            return 200

        if path == "/api/avatar":
            # ?u=<头像原 URL>：只代理番茄/字节图片域名，HEIC 转 JPEG 后返回。
            # 失败时回 502，前端 onerror 会退到文字首字母头像。
            raw = (q.get("u") or [""])[0].strip()
            url = _avatar_allowed(raw) if raw else None
            if not url:
                self._send_json({"ok": False, "error": "头像地址不合法"}, 400)
                return 400
            got = _avatar_fetch(url)
            if not got:
                self._send_json({"ok": False, "error": "头像拉取失败"}, 502)
                return 502
            body, ctype = got
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return 200

        if path == "/api/cover":
            # ?u=<封面原 URL>：只代理番茄/字节图片域名，落盘缓存后返回。
            # 失败时回 502，前端 onerror 会隐藏图片（不破图）。
            raw = (q.get("u") or [""])[0].strip()
            url = _avatar_allowed(raw) if raw else None
            if not url:
                self._send_json({"ok": False, "error": "封面地址不合法"}, 400)
                return 400
            got = _cover_fetch(url)
            if not got:
                self._send_json({"ok": False, "error": "封面拉取失败"}, 502)
                return 502
            body, ctype = got
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return 200

        if path == "/api/auth/status":
            self._send_json({"ok": True, "data": fanqie.check_login()})
            return 200

        if path == "/api/auth/qr/code":
            self._send_json({"ok": True, "data": fanqie.qr_get_code()})
            return 200

        if path == "/api/auth/qr/status":
            token = (q.get("token") or [""])[0]
            if not token:
                self._send_json({"ok": False, "error": "缺少 token"}, 400)
                return 400
            try:
                res = fanqie.qr_check(token)
            except UpstreamError:
                # 扫码状态查不到（二维码过期或网络异常）：按过期处理，前端重新获取
                self._send_json({"ok": True, "data": {"status": "expired"}})
                return 200
            status = res.get("status", "")
            if status in ("confirmed", "success"):
                fanqie._diag("qr/status confirmed status=%s redirect_found=%s keys=%s user_data_keys=%s"
                             % (status, bool(res.get("redirect_url")),
                                ",".join(res.get("data_keys") or []),
                                ",".join(res.get("user_data_keys") or [])))
                if res.get("redirect_url"):
                    done = fanqie.qr_complete(res["redirect_url"],
                                              res.get("session_key") or "")
                    self._send_json({"ok": True, "data": {
                        "status": "confirmed", "logged_in": True,
                        "name": done.get("name", "")}})
                    return 200
                keys = res.get("data_keys") or []
                sys.stderr.write("[fq-diag] qr/status confirmed but no redirect_url status=%s keys=%s\n"
                                 % (status, ",".join(keys)))
                sys.stderr.flush()
                self._send_json({"ok": False,
                                 "error": "登录确认后未拿到跳转地址（data 字段：%s）"
                                          % ", ".join(keys)}, 502)
                return 502
            if "expired" in status:
                self._send_json({"ok": True, "data": {"status": "expired"}})
                return 200
            self._send_json({"ok": True, "data": {"status": status}})
            return 200

        if path == "/api/feedback":
            # 查看反馈仅私有版（Authelia 后）；公开版一律拒绝
            if MULTI_USER:
                self._send_json({"ok": False, "error": "无权查看"}, 403)
                return 403
            try:
                limit = max(0, min(500, int((q.get("limit") or ["200"])[0] or 200)))
            except Exception:
                limit = 200
            self._send_json({"ok": True, "data": {"items": _load_feedback(limit)}})
            return 200

        if path == "/api/shelf":
            self._send_json({"ok": True, "data": fanqie.merged_shelf()})
            return 200

        # 阅读设置（跟账号走）：服务端 settings.json，新浏览器登录后从这里拉。
        if path == "/api/settings":
            self._send_json({"ok": True, "data": fanqie.load_settings()})
            return 200

        # 单本书官方进度（轻量版，供阅读页弹“进度不一致”提示用）：
        # 只拉一次官方进度（约 0.6s），不拉书架列表和 multidetail，比整个
        # merged_shelf（约 2.8s）快得多。未登录/无记录时 item_id 为 ""。
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "shelf" \
                and parts[3] == "progress":
            try:
                data = fanqie.book_progress(parts[2])
            except fanqie.NotLoggedIn:
                data = {"item_id": "", "item_title": "",
                        "read_progress": 0, "read_timestamp": 0}
            self._send_json({"ok": True, "data": data})
            return 200

        # 单本书是否在本地书架（轻量：只读本地文件，供阅读页加书架按钮的初始状态用）
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "shelf" \
                and parts[3] == "in-shelf":
            self._send_json({"ok": True, "data": {"in_shelf": fanqie.shelf_has(parts[2])}})
            return 200

        self._send_json({"ok": False, "error": "接口不存在"}, 404)
        return 404

    def _route_post(self):
        u = urlparse(self.path)
        path = u.path
        parts = [p for p in path.split("/") if p != ""]

        if path == "/api/feedback":
            body = self._read_body()
            if not isinstance(body, dict):
                body = {}
            # 蜜罐：正常用户看不到 website 字段，填了直接假装成功丢弃
            if (body.get("website") or "").strip():
                self._send_json({"ok": True, "data": True})
                return 200
            content = (body.get("content") or "").strip()
            contact = (body.get("contact") or "").strip()
            if not content:
                self._send_json({"ok": False, "error": "反馈内容不能为空"}, 400)
                return 400
            if len(content) > 1000:
                self._send_json({"ok": False, "error": "反馈不能超过 1000 字"}, 400)
                return 400
            if len(contact) > 100:
                self._send_json({"ok": False, "error": "联系方式不能超过 100 字"}, 400)
                return 400
            ip = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip() \
                or self.client_address[0]
            now = time.time()
            with _feedback_lock:
                hits = [t for t in _feedback_hits.get(ip, []) if now - t < 600]
                if len(hits) >= 3:
                    self._send_json({"ok": False, "error": "提交太频繁，请稍后再试"}, 429)
                    return 429
                hits.append(now)
                _feedback_hits[ip] = hits
            uid = ""
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "fq_uid":
                    uid = v.strip()
                    break
            uid = uid or getattr(self, "_pending_uid", "") or ""
            entry = {
                "ts": int(now),
                "time": datetime.fromtimestamp(now, timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
                "uid": uid,
                "ip": ip,
                "contact": contact,
                "content": content,
                "source": "public" if MULTI_USER else "private",
            }
            with _feedback_lock:
                os.makedirs(os.path.dirname(FEEDBACK_FILE) or ".", exist_ok=True)
                with open(FEEDBACK_FILE, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                try:
                    os.chmod(FEEDBACK_FILE, 0o600)
                except OSError:
                    pass
            self._send_json({"ok": True, "data": True})
            return 200

        if path == "/api/auth/logout":
            fanqie.clear_session()
            self._send_json({"ok": True, "data": True})
            return 200

        # 阅读设置（跟账号走）：本地改设置后推到服务端 settings.json。
        if path == "/api/settings":
            body = self._read_body()
            if not isinstance(body, dict):
                self._send_json({"ok": False, "error": "设置必须是对象"}, 400)
                return 400
            fanqie.save_settings(body)
            self._send_json({"ok": True, "data": True})
            return 200

        if path == "/api/shelf":
            body = self._read_body()
            if not body.get("book_id"):
                self._send_json({"ok": False, "error": "缺少 book_id"}, 400)
                return 400
            entry = fanqie.shelf_add(body)
            # 已登录时再同步到远程书架；远程失败不阻塞本地
            remote_error = None
            if fanqie.load_session().get("sessionid"):
                try:
                    fanqie.remote_add(str(body["book_id"]))
                except NotLoggedIn:
                    remote_error = "未登录"
                except UpstreamError as e:
                    remote_error = str(e)
            resp = {"ok": True, "data": entry}
            if remote_error:
                resp["remote_error"] = remote_error
            self._send_json(resp)
            return 200

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "shelf" \
                and parts[3] == "progress":
            body = self._read_body()
            entry = fanqie.shelf_progress(parts[2], body.get("item_id", ""),
                                          body.get("item_title", ""))
            # 已登录时把进度写回官方（网页→App 同步：章节 + 段落序号）；
            # 只有前端明确传了 read_progress 才写回（进章时还没恢复位置，
            # 不带它就只更新本地，避免把官方位置误写回 0）；远程失败不阻塞本地。
            # 服务端只往前写守卫：先现拉官方进度比对，来章比官方章早就不写回，
            # 防止前端 officialProg 过期（手机 App 已读更远）时把新进度抹掉。
            # 但用户亲手点的同步（force=true）不受守卫限制：他就是要把当前
            # 所在位置写回去，哪怕是回看旧章（比如 18 章看完回 17 章重读）。
            remote_error = None
            remote_skipped = False
            if fanqie.load_session().get("sessionid") and body.get("item_id") \
                    and "read_progress" in body:
                try:
                    if body.get("force") or fanqie.remote_progress_is_forward(
                            parts[2], body.get("item_id", "")):
                        para = int(body.get("read_progress") or 0)
                        # 只走 saas RPC：老 update_progress 只写 read_progress，
                        # App 读 paragraph_id 读不到段落，手机永远开在章头；
                        # 而且两接口共用一条服务端记录，后写的会把前写的段落
                        # 字段清零，所以老接口那次写了也白写（2026-11-28 实测）。
                        # saas 上传把 start_container_index=段落序号，服务端
                        # 才把 paragraph_id 存对。
                        try:
                            total = 0
                            try:
                                ch = fanqie.fetch_chapter(parts[2], body.get("item_id", ""))
                                total = len(ch.get("paragraphs") or [])
                            except Exception:
                                total = 0
                            fanqie.saas_upload_progress(
                                parts[2], body.get("item_id", ""), para, total)
                        except Exception as e_saas:
                            remote_error = str(e_saas)
                    else:
                        remote_skipped = True
                except Exception as e:
                    remote_error = str(e)
            resp = {"ok": True, "data": entry}
            if remote_error:
                resp["remote_error"] = remote_error
            if remote_skipped:
                resp["remote_skipped"] = True
            self._send_json(resp)
            return 200

        # 点开一本书开始读：只记 opened.json（书架实时排序用），不碰官方进度、
        # 不改书架归属。轻量接口，不读 body、不调官方，失败也不影响阅读。
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "shelf" \
                and parts[3] == "opened":
            entry = fanqie.shelf_opened(parts[2])
            self._send_json({"ok": True, "data": bool(entry)})
            return 200

        if len(parts) == 3 and parts[0] == "api" and parts[1] == "comment" \
                and parts[2] == "add":
            body = self._read_body()
            text = (body.get("text") or "").strip()
            if not text:
                self._send_json({"ok": False, "error": "评论内容不能为空"}, 400)
                return 400
            if len(text) > 500:
                self._send_json({"ok": False, "error": "评论不能超过 500 字"}, 400)
                return 400
            if not body.get("book_id") or not body.get("item_id"):
                self._send_json({"ok": False, "error": "缺少必要参数，请刷新后重试"}, 400)
                return 400
            try:
                para = int(body.get("para") or 0)
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "段落参数错误"}, 400)
                return 400
            # 未登录时 fanqie.comment_add 经 _session_cookies 抛 NotLoggedIn，
            # do_POST 统一转 401（前端提示重新扫码登录）
            self._send_json({"ok": True, "data": fanqie.comment_add(
                str(body["book_id"]), str(body["item_id"]), para,
                body.get("para_content") or "", text)})
            return 200

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "comment" \
                and parts[3] == "reply":
            body = self._read_body()
            text = (body.get("text") or "").strip()
            if not text:
                self._send_json({"ok": False, "error": "回复内容不能为空"}, 400)
                return 400
            if len(text) > 500:
                self._send_json({"ok": False, "error": "回复不能超过 500 字"}, 400)
                return 400
            if not body.get("book_id") or not body.get("item_id") \
                    or not body.get("reply_to_userid"):
                self._send_json({"ok": False, "error": "缺少必要参数，请刷新后重试"}, 400)
                return 400
            try:
                para = int(body.get("para") or 0)
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "段落参数错误"}, 400)
                return 400
            # 未登录时 fanqie.comment_reply 经 _session_cookies 抛 NotLoggedIn，
            # do_POST 统一转 401（前端提示重新扫码登录）
            self._send_json({"ok": True, "data": fanqie.comment_reply(
                str(body["book_id"]), str(body["item_id"]), para,
                body.get("para_content") or "", text, parts[2],
                str(body["reply_to_userid"]),
                str(body["reply_to_replyid"])
                if body.get("reply_to_replyid") else None)})
            return 200

        self._send_json({"ok": False, "error": "接口不存在"}, 404)
        return 404

    def _route_delete(self):
        u = urlparse(self.path)
        parts = [p for p in u.path.split("/") if p != ""]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "shelf":
            fanqie.shelf_remove(parts[2])
            # 已登录时再从远程书架移出；远程失败不阻塞本地
            remote_error = None
            if fanqie.load_session().get("sessionid"):
                try:
                    fanqie.remote_delete(str(parts[2]))
                except NotLoggedIn:
                    remote_error = "未登录"
                except UpstreamError as e:
                    remote_error = str(e)
            resp = {"ok": True, "data": True}
            if remote_error:
                resp["remote_error"] = remote_error
            self._send_json(resp)
            return 200
        self._send_json({"ok": False, "error": "接口不存在"}, 404)
        return 404


def main():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    sys.stdout.write("fanqie-reader listening on %s:%d\n" % (HOST, PORT))
    sys.stdout.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
