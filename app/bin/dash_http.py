#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fnOS 状态监视 —— HTTP 层（API + 静态页 + framebuffer 重启/预览）。

访问模型（从 dashboard.py 拆出）：
  - 设置页与全部管理接口仅限本机 127.0.0.1（CGI 反代经 fnOS 登录态校验后回源）
  - 局域网直连仅提供只读面板 / 状态接口，敏感配置自动脱敏
"""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler

from dash_config import APP_VERSION, python_exe
from dash_modules import MODULES, calendar_payload

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


def fb_raw_read():
    """读取 /dev/fb0 当前帧，返回 (w, h, bgra, stride)。"""
    base = "/sys/class/graphics/fb0"
    vs = open(os.path.join(base, "virtual_size")).read().strip()
    w, h = (int(x) for x in vs.split(",")[:2])
    bpp = int(open(os.path.join(base, "bits_per_pixel")).read().strip())
    if bpp != 32:
        raise RuntimeError("仅支持 32bpp 帧缓冲，当前 %dbpp" % bpp)
    stride_file = os.path.join(base, "stride")
    stride = max(w * 4,
                 int(open(stride_file).read().strip())
                 if os.path.exists(stride_file) else w * 4)
    import mmap
    fd = os.open("/dev/fb0", os.O_RDONLY)
    try:
        mm = mmap.mmap(fd, stride * h, access=mmap.ACCESS_READ)
        # 必须取到 (h-1)*stride + w*4：stride 有填充时末行数据超出 w*4*h
        raw = mm[:(h - 1) * stride + w * 4]
        mm.close()
    finally:
        os.close(fd)
    return w, h, raw, stride


def bgra_to_png(w, h, bgra, stride):
    """BGRA 帧 → PNG（RGB）。有 PIL 用 PIL；缺失时纯 zlib 编码，预览不依赖 PIL。"""
    try:
        from PIL import Image
    except ImportError:
        Image = None
    if Image is not None:
        import io as _io
        packed = bytearray(w * h * 4)
        for y in range(h):
            # 去除行填充后再交给 PIL（raw 解码要求紧排数据）
            packed[y * w * 4:(y + 1) * w * 4] = bgra[y * stride:y * stride + w * 4]
        img = Image.frombytes("RGBA", (w, h), bytes(packed), "raw", "BGRA")
        out = _io.BytesIO()
        img.convert("RGB").save(out, "PNG")
        return out.getvalue()
    import struct
    import zlib

    def chunk(typ, data):
        return (struct.pack(">I", len(data)) + typ + data
                + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    rows = bytearray()
    for y in range(h):
        row = bgra[y * stride: y * stride + w * 4]
        rgb = bytearray(w * 3)
        rgb[0::3] = row[2::4]           # R（源为 BGRA）
        rgb[1::3] = row[1::4]
        rgb[2::3] = row[0::4]
        rows += b"\x00" + rgb           # scanline filter 0
    idat = zlib.compress(bytes(rows), 6)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def fb_restart_needed(prev, cur):
    """仅显示器进程级配置变化才重启渲染进程；其余（模组、主题、强调色等）均热加载。"""
    return any(prev.get(k) != cur.get(k)
               for k in ("fb_enabled", "fb_rotate", "screen_inches"))


class Handler(BaseHTTPRequestHandler):
    server_version = "fnos-dashboard/" + APP_VERSION
    protocol_version = "HTTP/1.1"

    # 由 main() 注入
    web_root = "."
    stats = None
    config = None
    var_dir = "."
    etc_dir = "."
    ext = None  # ExtModules
    http_port = 0          # TCP 服务端口（fb_render 回源用）
    gateway_prefix = ""    # 统一网关前缀 /app/<appname>，main() 注入

    def log_message(self, fmt, *args):
        pass  # 静默访问日志，避免 app.log 膨胀

    # ---- 基础工具 ----
    def _strip_gateway_prefix(self, raw):
        """统一网关转发保留完整路径：/app/<appname>/api/status → /api/status。"""
        prefix = self.gateway_prefix
        if prefix and raw.startswith(prefix):
            rest = raw[len(prefix):]
            if rest == "" or rest.startswith("/") or rest.startswith("?"):
                raw = rest or "/"
        return raw

    def _via_gateway(self):
        # Unix Socket 连接 = 经飞牛统一网关（fnOS 已校验 NAS 登录态并注入用户 Header）
        return getattr(self.server, "address_family", socket.AF_INET) == socket.AF_UNIX

    def _conn_loopback(self):
        # TCP 回环：本地开发 / fb_render 回源
        try:
            return self.client_address[0] in ("127.0.0.1", "::1")
        except (IndexError, TypeError):
            return False

    def _host_local(self):
        """DNS rebinding 防护：TCP 管理请求的 Host 头必须指向本机。"""
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        if host.startswith("["):            # [::1]:8199
            name = host.split("]")[0] + "]"
        elif host.count(":") == 1:          # 127.0.0.1:8199
            name = host.split(":")[0]
        else:                                # 无端口或裸 IPv6
            name = host
        return name in ("127.0.0.1", "localhost", "::1", "[::1]")

    def _is_admin(self):
        """管理面身份判定：
        - 统一网关（Unix Socket）：以网关注入的 X-Trim-Isadmin 为准；
        - TCP：本机回环 + Host 头指向本机（防 DNS rebinding），
          或凭管理密码换取的 X-Admin-Token（端口直连场景）。"""
        if self._via_gateway():
            return self.headers.get("X-Trim-Isadmin", "").strip().lower() == "true"
        if self._conn_loopback() and self._host_local():
            return True
        return self._token_ok()

    def _admin_token(self):
        """由管理密码派生的访问令牌（密码改动即失效）；未设密码返回 None。"""
        import hashlib
        pw = self.config.get().get("admin_password") or ""
        if not pw:
            return None
        return hashlib.sha256(("fnos-dashboard-admin:v1:" + pw).encode(
            "utf-8")).hexdigest()

    def _token_ok(self):
        expect = self._admin_token()
        got = self.headers.get("X-Admin-Token", "")
        if not expect or not got:
            return False
        import hmac as _hmac
        return _hmac.compare_digest(got.strip(), expect)

    def _is_trusted(self):
        """登录用户（网关）或本机来源（回环），可用于只读数据；管理面另由 _is_admin 把关。"""
        if self._via_gateway():
            return True
        return self._conn_loopback()

    # ---- 相册模块（var/photos） ----
    PHOTO_EXTS = ("jpg", "jpeg", "png", "webp")

    def _photo_path(self):
        pdir = os.path.join(self.var_dir, "photos")
        try:
            for fn in sorted(os.listdir(pdir)):
                if fn.startswith("current."):
                    return os.path.join(pdir, fn)
        except OSError:
            pass
        return None

    def _photo_upload(self, body, ext):
        ext = (ext or "").lower().strip(".")
        if ext == "jpeg":
            ext = "jpg"
        if ext not in self.PHOTO_EXTS:
            return False, "仅支持 jpg / png / webp"
        if not body:
            return False, "缺少图片数据"
        if len(body) > 10 * 1024 * 1024:
            return False, "图片超过 10MB"
        pdir = os.path.join(self.var_dir, "photos")
        try:
            os.makedirs(pdir, exist_ok=True)
            for fn in os.listdir(pdir):
                if fn.startswith("current."):
                    os.unlink(os.path.join(pdir, fn))
            with open(os.path.join(pdir, "current." + ext), "wb") as f:
                f.write(body)
        except OSError as e:
            return False, "写入失败：%s" % e
        return True, ""

    _SECRET_KEY_RE = re.compile(r"key|token|secret|passw|^ak$|^sk$", re.I)

    MASK = "••••••••"

    def _public_cfg(self, cfg):
        """对外配置一律脱敏：API Key / 模组密钥 / 管理密码仅回掩码。

        公开数据接口（/api/status、/api/config、/api/modules）永远返回脱敏结果，
        与发起者身份无关（回环 / 局域网 / 网关一视同仁）——避免本机任意进程
        通过 127.0.0.1:<端口> 套取密钥。设置页（管理员）改走 GET /api/settings
        取完整配置。
        """
        cfg = json.loads(json.dumps(cfg))
        if cfg.get("qweather_key"):
            cfg["qweather_key"] = self.MASK
        if cfg.get("admin_password"):
            cfg["admin_password"] = self.MASK
        ext = cfg.get("ext_modules")
        if isinstance(ext, dict):
            for mc in ext.values():
                conf = mc.get("config") if isinstance(mc, dict) else None
                if isinstance(conf, dict):
                    for k in list(conf):
                        if self._SECRET_KEY_RE.search(str(k)) \
                                and conf[k] not in ("", None, False):
                            conf[k] = self.MASK
        return cfg

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, code, obj):
        self._send(code, obj)

    def _deny_local_only(self):
        self._send_json(403, {"ok": False,
                              "error": "设置页与管理接口仅限管理员"
                                       "（请通过飞牛桌面应用入口访问）"})

    def _read_body(self, limit=8 * 1024 * 1024):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length <= 0 or length > limit:
            return None
        return self.rfile.read(length)

    def _read_json(self, limit=65536):
        body = self._read_body(limit)
        if body is None:
            return None
        try:
            obj = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return obj if isinstance(obj, dict) else None

    def _static_path(self, rel):
        root = os.path.realpath(self.web_root)
        full = os.path.realpath(os.path.join(root, rel.lstrip("/")))
        if full != root and not full.startswith(root + os.sep):
            return None
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        if os.path.isfile(full):
            return full
        return None

    def _serve_static(self, rel):
        full = self._static_path(rel)
        if full is None:
            self._send_json(404, {"ok": False, "error": "Not Found"})
            return
        ext = os.path.splitext(full)[1].lower()
        ctype = MIME.get(ext, "application/octet-stream")
        try:
            with open(full, "rb") as f:
                body = f.read()
        except OSError:
            self._send_json(404, {"ok": False, "error": "Not Found"})
            return
        self._send(200, body, ctype=ctype)

    # ---- framebuffer 信息与预览 ----
    def _fb_restart(self):
        restart_fb_renderer(self.config, self.var_dir, self.http_port)

    def _fb_info(self):
        base = "/sys/class/graphics/fb0"
        info = {"exists": os.path.exists("/dev/fb0"), "w": 0, "h": 0,
                "bpp": 0, "pil": False, "renderer_running": False}
        if not info["exists"]:
            return info
        try:
            vs = open(os.path.join(base, "virtual_size")).read().strip()
            info["w"], info["h"] = (int(x) for x in vs.split(",")[:2])
            info["bpp"] = int(
                open(os.path.join(base, "bits_per_pixel")).read().strip())
        except (OSError, ValueError, IndexError):
            pass
        try:
            import PIL  # noqa
            info["pil"] = True
        except ImportError:
            pass
        pid_file = os.path.join(self.var_dir, "fb.pid")
        try:
            with open(pid_file) as f:
                pid = int(f.read().strip())
            os.kill(pid, 0)
            info["renderer_running"] = True
        except (OSError, ValueError):
            pass
        return info

    def _fb_dump_png(self):
        try:
            w, h, bgra, stride = fb_raw_read()
        except Exception:
            return None
        try:
            return bgra_to_png(w, h, bgra, stride)
        except Exception:
            return None

    # ---- GET ----
    def do_GET(self):
        # 网关入口的 url 不带尾斜杠（注册要求 url==gatewayPrefix），
        # 但页面内相对路径需要目录形态，此处 302 补齐
        if self.gateway_prefix and self.path.split("?", 1)[0] == self.gateway_prefix:
            self.send_response(302)
            self.send_header("Location", self.gateway_prefix + "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.path = self._strip_gateway_prefix(self.path)
        path = self.path.split("?", 1)[0].split("#", 1)[0]
        if path == "/api/status":
            cfg = self.config.get()
            self._send_json(200, {
                "ok": True,
                "version": APP_VERSION,
                "config": self._public_cfg(cfg),
                "stats": self.stats.snapshot(),
            })
            return
        if path == "/api/config":
            self._send_json(200, {"ok": True,
                                  "config": self._public_cfg(self.config.get())})
            return
        if path == "/api/modules":
            cfg = self.config.get()
            mods = cfg.get("modules") or {}
            out = {}
            if mods.get("calendar"):
                out["calendar"] = calendar_payload()
            if mods.get("weather"):
                out["weather"] = MODULES.weather(cfg)
            ext_out = {}
            for mid, mc in (cfg.get("ext_modules") or {}).items():
                if not mc.get("enabled"):
                    continue
                ext_out[mid] = self.ext.payload(mid, mc.get("config") or {})
            if ext_out:
                out["ext"] = ext_out
            self._send_json(200, {"ok": True, "modules": out,
                                  "config": self._public_cfg(cfg)})
            return

        # ---- 管理面：网关管理员（X-Trim-Isadmin）或本机回环（Host 须为本机） ----
        if not self._is_admin():
            if path == "/settings" or path.startswith("/settings/") or \
                    path.startswith("/api/fb/") or path.startswith("/api/ext/") or \
                    path.startswith("/api/photos/") or \
                    path == "/api/settings":
                self._deny_local_only()
                return

        if path == "/api/settings":
            # 管理员专用：读取完整配置（含明文密钥）供设置页编辑。
            # 公开数据接口 /api/status、/api/config、/api/modules 始终脱敏。
            self._send_json(200, {"ok": True, "config": self.config.get()})
            return
        if path == "/settings":
            return self._serve_static("/settings.html")
        if path == "/fb" or path == "/fb/":
            return self._serve_static("/fb.html")
        if path == "/api/fb/info":
            self._send_json(200, {"ok": True, "fb": self._fb_info()})
            return
        if path == "/api/fb/boot":
            # 直接探测真相：chrome 二进制在位 + 渲染进程在跑，不依赖状态文件
            # （状态文件只在 fb_render 生命周期内有效，进程没起过就是空）
            var_dir = self.var_dir
            chrome = None
            cands = [os.path.join(var_dir, "chrome",
                                  "chrome-headless-shell-linux64",
                                  "chrome-headless-shell")]
            import shutil as _shutil
            cands += [_shutil.which(n) for n in
                      ("chrome-headless-shell", "chromium", "google-chrome")]
            env_chrome = os.environ.get("FB_CHROME")
            if env_chrome:
                cands.insert(0, env_chrome)
            for c in cands:
                if c and os.path.isfile(c) and os.access(c, os.X_OK):
                    chrome = c
                    break
            renderer = False
            try:
                for name in os.listdir("/proc"):
                    if not name.isdigit():
                        continue
                    try:
                        with open("/proc/%s/cmdline" % name, "rb") as f:
                            cmd = f.read().replace(b"\x00", b" ").decode(
                                "utf-8", "replace")
                    except OSError:
                        continue
                    if "fb_render.py" in cmd:
                        renderer = True
                        break
            except OSError:
                pass
            boot = {}
            try:
                bp = os.path.join(var_dir, "boot_state.json")
                with open(bp, "r", encoding="utf-8") as f:
                    boot = json.load(f)
            except (OSError, ValueError):
                pass
            if boot.get("stage") == "error":
                state = "error"
            elif renderer or boot.get("stage") == "ready":
                state = "ready"                # 渲染管线已跑起来（fb_render 写的终态）
            elif boot.get("stage") in ("download", "extract", "probe"):
                state = boot["stage"]          # 后端 ensure 线程正在下载/解压
            elif chrome or boot.get("stage") == "chrome-ready":
                state = "chrome-ready"
            else:
                state = "pending"
            self._send_json(200, {"ok": True, "state": state,
                                  "boot": dict(boot, state=state),
                                  "chrome": bool(chrome),
                                  "renderer": renderer})
            return
        if path == "/api/fb/dump.png":
            png = self._fb_dump_png()
            if png is None:
                self._send_json(404, {"ok": False,
                                      "error": "帧缓冲不可用（未启用或无权限）"})
                return
            self._send(200, png, ctype="image/png")
            return
        if path == "/api/ext/modules":
            installed = self.ext.list()
            cfg = self.config.get()
            for m in installed:
                mc = (cfg.get("ext_modules") or {}).get(m["id"]) or {}
                m["enabled"] = bool(mc.get("enabled"))
                m["config"] = mc.get("config") or {}
            self._send_json(200, {"ok": True, "modules": installed})
            return
        if path == "/api/ext/keys":
            self._send_json(200, {"ok": True, "keys": self.ext.keys()})
            return
        if path == "/api/photos/current":
            pp = self._photo_path()
            if pp is None:
                self._send_json(404, {"ok": False, "error": "尚未上传相册图片"})
                return
            ctype = {"jpg": "image/jpeg", "jpeg": "image/jpeg",
                     "png": "image/png", "webp": "image/webp"}.get(
                         os.path.splitext(pp)[1].lower().lstrip("."),
                         "application/octet-stream")
            try:
                with open(pp, "rb") as f:
                    body = f.read()
            except OSError:
                self._send_json(404, {"ok": False, "error": "图片读取失败"})
                return
            self._send(200, body, ctype=ctype)
            return
        if path == "/api/photos/info":
            mode = self.config.get().get("album_mode")
            self._send_json(200, {"ok": True,
                                  "exists": self._photo_path() is not None,
                                  "mode": mode})
            return

        rel = path if path != "/" else "/index.html"
        self._serve_static(rel)

    # ---- POST / DELETE ----
    def do_POST(self):
        self.path = self._strip_gateway_prefix(self.path)
        path = self.path.split("?", 1)[0]
        if path == "/api/login":
            obj = self._read_json()
            pw = str((obj or {}).get("password") or "")
            configured = self.config.get().get("admin_password") or ""
            if not configured:
                self._send_json(400, {"ok": False,
                                      "error": "未设置管理密码（请经 SSH 隧道访问设置页设置）"})
                return
            import hmac as _hmac
            if not _hmac.compare_digest(pw, configured):
                self._send_json(403, {"ok": False, "error": "管理密码错误"})
                return
            self._send_json(200, {"ok": True, "token": self._admin_token()})
            return
        if not self._is_admin():
            if path == "/api/settings" or path == "/api/config" or \
                    path.startswith("/api/ext/") or path.startswith("/api/photos/"):
                self._deny_local_only()
                return
        if path == "/api/photos/upload":
            from urllib.parse import parse_qs
            q = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            ext = (q.get("ext") or [""])[0]
            data = self._read_body(10 * 1024 * 1024 + 1024)
            if data is None:
                self._send_json(400, {"ok": False, "error": "无效的图片数据"})
                return
            ok, err = self._photo_upload(data, ext)
            self._send_json(200 if ok else 400,
                            {"ok": ok, "error": err} if not ok else {"ok": True})
            return
        if path == "/api/settings" or path == "/api/config":
            patch = self._read_json()
            if patch is None:
                self._send_json(400, {"ok": False, "error": "无效的请求体"})
                return
            prev = self.config.get()
            ok, err = self.config.update(patch)
            if ok:
                cur = self.config.get()
                # 显示器进程级配置真正变化才重启渲染进程（避免无谓的杀进程/拉起）
                if fb_restart_needed(prev, cur):
                    self._fb_restart()
                self._send_json(200, {"ok": True, "config": cur})
            else:
                self._send_json(400, {"ok": False, "error": err})
            return
        if path == "/api/ext/install":
            q = self.path.split("?", 1)
            filename = ""
            if len(q) > 1:
                from urllib.parse import parse_qs
                filename = (parse_qs(q[1]).get("filename") or [""])[0]
            data = self._read_body()
            if data is None:
                self._send_json(400, {"ok": False, "error": "无效的包数据"})
                return
            try:
                manifest = self.ext.install(data, filename)
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": str(e)})
                return
            self._send_json(200, {"ok": True, "manifest": manifest})
            return
        if path == "/api/ext/uninstall":
            obj = self._read_json()
            if not obj or not obj.get("id"):
                self._send_json(400, {"ok": False, "error": "缺少模组 ID"})
                return
            try:
                self.ext.uninstall(str(obj["id"]))
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": str(e)})
                return
            mid = str(obj["id"])
            remaining = {k: v
                         for k, v in (self.config.get().get("ext_modules") or {}).items()
                         if k != mid}
            self.config.update({"ext_modules": remaining})
            self._send_json(200, {"ok": True})
            return
        if path == "/api/ext/enable":
            obj = self._read_json()
            if not obj or not obj.get("id"):
                self._send_json(400, {"ok": False, "error": "缺少模组 ID"})
                return
            cfg = self.config.get()
            ext = cfg.get("ext_modules") or {}
            mid = str(obj["id"])
            mc = ext.get(mid) or {"enabled": False, "config": {}}
            mc["enabled"] = bool(obj.get("enabled"))
            ext[mid] = mc
            ok, err = self.config.update({"ext_modules": ext})
            if ok:
                self._send_json(200, {"ok": True, "config": self.config.get()})
            else:
                self._send_json(400, {"ok": False, "error": err})
            return
        if path == "/api/ext/keys":
            obj = self._read_json()
            if not obj:
                self._send_json(400, {"ok": False, "error": "无效的请求体"})
                return
            try:
                kid = self.ext.keys_add(obj.get("name"), obj.get("public_key"))
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": str(e)})
                return
            self._send_json(200, {"ok": True, "key_id": kid})
            return
        self._send_json(405, {"ok": False, "error": "Method Not Allowed"})

    def do_DELETE(self):
        self.path = self._strip_gateway_prefix(self.path)
        path = self.path.split("?", 1)[0]
        if not self._is_admin():
            self._deny_local_only()
            return
        if path == "/api/ext/keys":
            obj = self._read_json()
            if not obj or not obj.get("key_id"):
                self._send_json(400, {"ok": False, "error": "缺少 key_id"})
                return
            self.ext.keys_delete(str(obj["key_id"]))
            self._send_json(200, {"ok": True})
            return
        if path == "/api/photos/current":
            pp = self._photo_path()
            if pp is not None:
                try:
                    os.unlink(pp)
                except OSError:
                    pass
            self._send_json(200, {"ok": True})
            return
        self._send_json(405, {"ok": False, "error": "Method Not Allowed"})


def restart_fb_renderer(config, var_dir, port):
    """重启显示器渲染进程（模块级，供设置接口与配置看门狗共用）：
    启用时拉起，关闭时仅清理。"""
    pid_file = os.path.join(var_dir, "fb.pid")

    def _scan_renderers():
        # pid 文件可能过期（手动拉起/升级遗留），按进程表全量清理
        found = []
        me = os.getpid()
        try:
            names = os.listdir("/proc")
        except OSError:
            return found
        for name in names:
            if not name.isdigit() or int(name) == me:
                continue
            try:
                with open("/proc/%s/cmdline" % name, "rb") as f:
                    cmd = f.read().replace(b"\x00", b" ").decode(
                        "utf-8", "replace")
            except OSError:
                continue
            if "fb_render.py" in cmd:
                found.append(int(name))
        return found

    def _reap():
        try:
            os.waitpid(-1, os.WNOHANG)
        except (ChildProcessError, OSError):
            pass

    def _log(msg):
        # 诊断写入 fb.log：真机上排障时 cat var/fb.log 即可看到重启过程
        try:
            with open(os.path.join(var_dir, "fb.log"), "a",
                      encoding="utf-8") as f:
                f.write("[backend %s] %s\n"
                        % (time.strftime("%m-%d %H:%M:%S"), msg))
        except OSError:
            pass

    old_pids = _scan_renderers()
    for pid in old_pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 2
    while time.time() < deadline:
        _reap()
        if not _scan_renderers():
            break
        time.sleep(0.1)
    for pid in _scan_renderers():
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    _reap()
    try:
        os.unlink(pid_file)
    except OSError:
        pass
    if old_pids:
        _log("restart: 已终止旧渲染进程 %s" % old_pids)

    cfg = config.get()
    if not cfg.get("fb_enabled") or not os.path.exists("/dev/fb0"):
        _log("restart: 未拉起（fb_enabled=%s, /dev/fb0=%s）"
             % (cfg.get("fb_enabled"), os.path.exists("/dev/fb0")))
        return
    fb_bin = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "fb_render.py")
    if not os.path.isfile(fb_bin):
        _log("restart: 未拉起（缺少 %s）" % fb_bin)
        return
    log_path = os.path.join(var_dir, "fb.log")
    try:
        log = open(log_path, "ab")
        env = dict(os.environ)
        env["TRIM_PKGVAR"] = var_dir
        env["TRIM_PKGETC"] = os.path.dirname(getattr(config, "path", "") or "")
        proc = subprocess.Popen(
            [python_exe(), fb_bin, "--fb", "/dev/fb0",
             "--api", "http://127.0.0.1:%d" % port],
            stdout=log, stderr=log, stdin=subprocess.DEVNULL,
            env=env, start_new_session=True)
        log.close()
    except OSError as e:
        _log("restart: 拉起失败 %r" % e)
        return
    _log("restart: 已拉起渲染进程 pid=%d (%s)"
         % (proc.pid, python_exe()))
    with open(pid_file, "w") as f:
        f.write(str(proc.pid))
