#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fnOS 状态监视 —— HTTP 层（API + 静态页 + framebuffer 重启/预览）。

访问模型（从 dashboard.py 拆出）：
  - 统一网关（Unix Socket，校验 SO_PEERCRED 非本应用用户）：以 X-Trim-Isadmin 为准
  - 设置页与全部管理接口要求管理员身份（网关管理员或 X-Admin-Token）；
    TCP 回环仅在非 fnOS 本地开发环境（未设 TRIM_APPDEST）或显式开启时视为管理员
  - 公开接口（/api/status、/api/config、/api/modules）只下发白名单显示字段
"""

import hashlib
import hmac
import json
import os
import pwd
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import dash_proc
import fb_modes
import fb_native
from dash_config import APP_VERSION, MASK, public_config, python_exe
from dash_modules import MODULES, calendar_payload

_PHOTO_LOCK = threading.Lock()
_FB_MODE_LOCK = threading.Lock()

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

_GATEWAY_UIDS = None


def _gateway_uids():
    """解析可能承担统一网关的系统账户 UID（root + trim/nginx/www-data 等）。"""
    global _GATEWAY_UIDS
    if _GATEWAY_UIDS is not None:
        return _GATEWAY_UIDS
    uids = {0}
    env_uid = os.environ.get("TRIM_GATEWAY_UID", "")
    if env_uid.isdigit():
        uids.add(int(env_uid))
    for name in ("trim", "nginx", "www-data", "http", "caddy"):
        try:
            uids.add(pwd.getpwnam(name).pw_uid)
        except KeyError:
            pass
    _GATEWAY_UIDS = uids
    return uids


def fb_raw_read():
    """读取 /dev/fb0 当前帧，返回 (w, h, bgra, stride)。"""
    base = "/sys/class/graphics/fb0"
    with open(os.path.join(base, "virtual_size")) as f:
        vs = f.read().strip()
    w, h = (int(x) for x in vs.split(",")[:2])
    with open(os.path.join(base, "bits_per_pixel")) as f:
        bpp = int(f.read().strip())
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
    import struct as _struct
    import zlib

    def chunk(typ, data):
        return (_struct.pack(">I", len(data)) + typ + data
                + _struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))

    ihdr = _struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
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


def fb_bin_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "fb_render.py")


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
    allow_loopback_admin = False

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

    def _peer_cred(self):
        srv = getattr(self, "server", None)
        peers = getattr(srv, "peers", None)
        if peers is None:
            return None
        return peers.get(id(self.request))

    def _via_gateway(self):
        """仅认可 AF_UNIX 且对端 UID 在网关白名单内的连接（显式校验）。"""
        if getattr(self.server, "address_family", socket.AF_INET) != socket.AF_UNIX:
            return False
        cred = self._peer_cred()
        if cred is None:
            return False      # 取不到对端凭据时默认拒绝
        _pid, uid, _gid = cred
        if uid == os.geteuid():
            return False      # 本应用自身进程不得冒充网关
        return uid in _gateway_uids()

    def _conn_loopback(self):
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
        - 统一网关（AF_UNIX + SO_PEERCRED 校验）：X-Trim-Isadmin=true；
        - 管理密码换取的 X-Admin-Token（常量时间比较）；
        - TCP 回环仅在本地开发模式（--allow-loopback-admin）放行。
        """
        if self._via_gateway():
            return self.headers.get("X-Trim-Isadmin", "").strip().lower() == "true"
        if self._token_ok():
            return True
        return bool(self.allow_loopback_admin
                    and self._conn_loopback() and self._host_local())

    def _admin_token(self):
        """由管理密码派生的访问令牌（密码改动即失效）；未设密码返回 None。"""
        pw = self.config.get().get("admin_password") or ""
        if not pw:
            return None
        return hashlib.sha256(("fnos-dashboard-admin:v1:" + pw).encode(
            "utf-8")).hexdigest()

    def _token_ok(self):
        expect = self._admin_token()
        got = (self.headers.get("X-Admin-Token") or "").strip()
        if not expect or not got:
            return False
        return hmac.compare_digest(got.encode("ascii", "ignore"),
                                   expect.encode("ascii"))

    # ---- 相册模块（var/photos） ----
    # 只收 JPEG：渲染器只需一种解码器，2MB 也足以覆盖常见屏幕的封面裁切。
    PHOTO_EXTS = ("jpg", "jpeg")
    PHOTO_MAGIC = {"jpg": (b"\xff\xd8\xff",), "jpeg": (b"\xff\xd8\xff",)}
    PHOTO_MAX_BYTES = 2 * 1024 * 1024

    def _photo_path(self):
        pdir = os.path.join(self.var_dir, "photos")
        try:
            for fn in sorted(os.listdir(pdir)):
                if fn.startswith("current.") and fn.rsplit(".", 1)[-1] in self.PHOTO_EXTS:
                    return os.path.join(pdir, fn)
        except OSError:
            pass
        return None

    def _photo_upload(self, body, ext):
        ext = (ext or "").lower().strip(".")
        if ext == "jpeg":
            ext = "jpg"
        if ext not in self.PHOTO_EXTS:
            return False, "仅支持 JPG 格式图片"
        if not body:
            return False, "缺少图片数据"
        if len(body) > self.PHOTO_MAX_BYTES:
            return False, "图片超过 2MB"
        if not any(body.startswith(m) for m in self.PHOTO_MAGIC[ext]):
            return False, "文件内容与 JPG 格式不符"
        pdir = os.path.join(self.var_dir, "photos")
        target = os.path.join(pdir, "current." + ext)
        tmp = "%s.%d.%d.tmp" % (target, os.getpid(), threading.get_ident())
        # 发布新图与清理旧格式必须串行：并发上传不同格式时，清理阶段
        # 不能删掉对方刚发布的有效文件。
        with _PHOTO_LOCK:
            # 串行解码，限制并发上传的峰值内存。校验通过前不改动现有相册。
            error = fb_native.photo_upload_error(body)
            if error:
                return False, error
            try:
                os.makedirs(pdir, exist_ok=True)
                with open(tmp, "wb") as f:
                    f.write(body)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, target)   # 先原子落盘新图，成功后再清理旧格式文件
            except OSError as e:
                try:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
                except OSError:
                    pass
                return False, "写入失败：%s" % e
            try:
                for fn in os.listdir(pdir):
                    if fn.startswith("current.") and fn != "current." + ext:
                        try:
                            os.unlink(os.path.join(pdir, fn))
                        except OSError:
                            pass
            except OSError:
                pass
        return True, ""

    _SECRET_KEY_RE = re.compile(r"key|token|secret|passw|^ak$|^sk$", re.I)
    MASK = MASK

    def _mask_ext_config(self, mod_id, conf):
        """按安装包 config_schema（type=password）+ 字段名正则对扩展配置脱敏。"""
        if not isinstance(conf, dict):
            return {}
        secret_keys = set()
        try:
            mdir = self.ext._mod_dir(mod_id)
            with open(os.path.join(mdir, "manifest.json"), "r", encoding="utf-8") as f:
                manifest = json.load(f)
            for field in manifest.get("config_schema") or []:
                if isinstance(field, dict) and field.get("type") == "password":
                    secret_keys.add(str(field.get("field")
                                        or field.get("key") or field.get("name") or ""))
        except (OSError, ValueError, AttributeError):
            pass
        out = {}
        for k, v in conf.items():
            ks = str(k)
            if (ks in secret_keys or self._SECRET_KEY_RE.search(ks)) \
                    and v not in ("", None, False):
                out[k] = self.MASK
            else:
                out[k] = v
        return out

    def _admin_cfg(self, cfg):
        """管理员设置页读取：保留可编辑结构，凭据一律掩码返回。"""
        cfg = json.loads(json.dumps(cfg))
        if cfg.get("qweather_key"):
            cfg["qweather_key"] = self.MASK
        if cfg.get("admin_password"):
            cfg["admin_password"] = self.MASK
        ext = cfg.get("ext_modules")
        if isinstance(ext, dict):
            for mid, mc in ext.items():
                if isinstance(mc, dict):
                    mc["config"] = self._mask_ext_config(mid, mc.get("config"))
        return cfg

    def _public_cfg(self, cfg=None):
        """公开接口只下发显示所需白名单字段（按配置版本缓存）。"""
        if hasattr(self.config, "public"):
            return self.config.public()
        return public_config(self.config.get() if cfg is None else cfg)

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
        if length <= 0:
            return None
        if length > limit:
            # 先读完并丢弃再应答，客户端才能收到错误信息而不是发送途中连接被断开；
            # 超过这个量级直接断开，避免为一个注定被拒的请求长时间占用线程。
            if length > 65 * 1024 * 1024:
                self.close_connection = True
                return None
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 1024 * 1024))
                if not chunk:
                    self.close_connection = True
                    break
                remaining -= len(chunk)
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

    def _owned_fb_pids(self):
        return dash_proc.owned_pids(self.var_dir, "fb", fb_bin_path())

    def _handle_fb_mode_post(self, path):
        if path == "/api/fb/mode/test":
            body = self._read_json()
            token = body.get("token") if isinstance(body, dict) else None
            if not isinstance(token, str) or not token or len(token) > 128:
                self._send_json(400, {"ok": False, "error": "模式标识无效"})
                return
            r = self._fb_mode_call("test", token=token)
            if r.get("ok"):
                r["saved"] = self.config.get().get("fb_output_mode")
            self._send_json(200 if r.get("ok") else 400, r)
            return
        if path == "/api/fb/mode/cancel":
            r = self._fb_mode_call("cancel")
            self._send_json(200 if r.get("ok") else 400, r)
            return
        # /api/fb/mode/confirm: persist only against a still-active pending test,
        # and roll the config back if the display process rejects commit.
        st = self._fb_mode_call("status", timeout=2.0)
        pending = (st.get("status") or {}).get("pending") if st.get("ok") else None
        if not st.get("ok") or not pending or not pending.get("test_id"):
            self._send_json(400, {"ok": False, "error": "测试已结束或已超时，请重新测试"})
            return
        desc = pending.get("descriptor")
        old_desc = self.config.get().get("fb_output_mode")
        ok, err = self.config.update({"fb_output_mode": desc},
                                     installed_ids=self.ext.installed_ids(),
                                     allow_fb_mode=True)
        if not ok:
            self._send_json(500, {"ok": False, "error": err or "保存分辨率配置失败"})
            return
        r = self._fb_mode_call("confirm", test_id=pending["test_id"])
        if not r.get("ok"):
            self.config.update({"fb_output_mode": old_desc},
                               installed_ids=self.ext.installed_ids(),
                               allow_fb_mode=True)
            self._send_json(409, r)
            return
        r["saved"] = self.config.get().get("fb_output_mode")
        self._send_json(200, r)

    def _fb_mode_call(self, cmd, timeout=8.0, **extra):
        try:
            return fb_modes.call_display(self.var_dir, cmd, timeout=timeout, **extra)
        except Exception as exc:
            return {"ok": False, "error": "显示器模式控制不可用（请先启用显示器输出）：%s" % exc}

    def _fb_info(self):
        base = "/sys/class/graphics/fb0"
        info = {"exists": os.path.exists("/dev/fb0"), "w": 0, "h": 0,
                "bpp": 0, "pil": False, "renderer_running": False}
        if not info["exists"]:
            return info
        try:
            with open(os.path.join(base, "virtual_size")) as f:
                vs = f.read().strip()
            info["w"], info["h"] = (int(x) for x in vs.split(",")[:2])
            with open(os.path.join(base, "bits_per_pixel")) as f:
                info["bpp"] = int(f.read().strip())
        except (OSError, ValueError, IndexError):
            pass
        try:
            import PIL  # noqa
            info["pil"] = True
        except ImportError:
            pass
        info["renderer_running"] = bool(self._owned_fb_pids())
        if os.path.exists(fb_modes.socket_path(self.var_dir)):
            st = self._fb_mode_call("status", timeout=1.0)
            if st.get("ok") and isinstance(st.get("status"), dict):
                info["display"] = st["status"]
                info["w"] = st["status"].get("w") or info["w"]
                info["h"] = st["status"].get("h") or info["h"]
        return info

    def _fb_dump_png(self):
        # Prefer the controller's last complete rendered frame: when DRM is driving
        # the CRTC directly, the old /dev/fb0 buffer is not what the screen shows.
        if os.path.exists(fb_modes.socket_path(self.var_dir)):
            r = self._fb_mode_call("preview", timeout=2.0)
            expected = os.path.realpath(fb_modes.preview_path(self.var_dir))
            try:
                w, h, stride = int(r.get("w")), int(r.get("h")), int(r.get("stride"))
                if (r.get("ok") and os.path.realpath(r.get("path") or "") == expected
                        and stride == w * 4 and 0 < w <= 8192 and 0 < h <= 8192):
                    with open(expected, "rb") as f:
                        raw = f.read()
                    if len(raw) == w * h * 4:
                        return bgra_to_png(w, h, raw, stride)
            except Exception:
                pass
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
                "pid": os.getpid(),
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
            ext_cfgs = {mid: mc for mid, mc in (cfg.get("ext_modules") or {}).items()
                        if isinstance(mc, dict) and mc.get("enabled")}
            tasks = {}
            with ThreadPoolExecutor(max_workers=max(1, min(5, (1 if mods.get("weather") else 0) + len(ext_cfgs) or 1))) as pool:
                if mods.get("weather"):
                    tasks["weather"] = pool.submit(MODULES.weather, cfg)
                for mid, mc in ext_cfgs.items():
                    tasks[("ext", mid)] = pool.submit(self.ext.payload, mid,
                                                      mc.get("config") or {})
                for key, fut in tasks.items():
                    try:
                        val = fut.result()
                    except Exception as e:
                        val = {"title": key if isinstance(key, str) else key[1],
                               "error": str(e)[:80]}
                    if isinstance(key, str):
                        out[key] = val
                    else:
                        out.setdefault("ext", {})[key[1]] = val
            self._send_json(200, {"ok": True, "modules": out,
                                  "config": self._public_cfg(cfg)})
            return

        # ---- 管理面：网关管理员（X-Trim-Isadmin）或有效 X-Admin-Token ----
        if not self._is_admin():
            if path == "/settings" or path.startswith("/settings/") or \
                    path.startswith("/api/fb/") or path.startswith("/api/ext/") or \
                    path.startswith("/api/photos/") or \
                    path == "/api/settings":
                self._deny_local_only()
                return

        if path == "/api/settings":
            self._send_json(200, {"ok": True,
                                  "config": self._admin_cfg(self.config.get())})
            return
        if path == "/settings":
            return self._serve_static("/settings.html")
        if path == "/api/fb/info":
            self._send_json(200, {"ok": True, "fb": self._fb_info()})
            return
        if path == "/api/fb/modes":
            r = self._fb_mode_call("list")
            if r.get("ok"):
                r["saved"] = self.config.get().get("fb_output_mode")
            self._send_json(200 if r.get("ok") else 400, r)
            return
        if path == "/api/fb/mode/status":
            r = self._fb_mode_call("status", timeout=2.0)
            if r.get("ok"):
                r["saved"] = self.config.get().get("fb_output_mode")
            self._send_json(200, r)
            return
        if path == "/api/fb/boot":
            # 跟踪原生进程、首帧写入和最近成功出帧。
            # ready 必须绑定本次受管渲染进程且出帧时间新鲜，历史 ready 不算数。
            var_dir = self.var_dir
            try:
                binary = fb_native.native_binary()
                kernel = os.path.isfile(binary) and os.access(binary, os.X_OK)
            except RuntimeError:
                kernel = False
            pids = self._owned_fb_pids()
            renderer = bool(pids)
            boot = {}
            try:
                bp = os.path.join(var_dir, "boot_state.json")
                with open(bp, "r", encoding="utf-8") as f:
                    boot = json.load(f)
            except (OSError, ValueError):
                pass
            if pids and boot.get("pid") not in (None, *pids):
                boot = {}       # 上一次运行的状态文件不属于当前实例
            age = time.time() - float(boot.get("ts") or 0)
            stage = boot.get("stage")
            if not renderer:
                state = "stopped" if stage in ("ready", "first-frame", "streaming") \
                    else (stage or "idle")
            elif stage in ("first-frame", "streaming") and age < 30:
                state = "ready"          # 仅真正写出首帧/持续出帧才算就绪
            elif stage == "error":
                state = "error"
            elif stage == "unsupported":
                state = "unsupported"
            elif stage == "starting":
                state = stage
            else:
                state = "starting"
            self._send_json(200, {"ok": True, "state": state,
                                  "boot": dict(boot, state=state),
                                  "backend": "native", "kernel": bool(kernel),
                                  "renderer": renderer,
                                  "frame_age": round(age, 1) if renderer and boot.get("ts") else None})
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
                m["config"] = self._mask_ext_config(m["id"], mc.get("config") or {})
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
            ctype = {"jpg": "image/jpeg", "jpeg": "image/jpeg"}.get(
                os.path.splitext(pp)[1].lower().lstrip("."),
                "image/jpeg")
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
                                      "error": "未设置管理密码（请经飞牛桌面入口访问设置页设置）"})
                return
            if not hmac.compare_digest(pw.encode("utf-8"),
                                       configured.encode("utf-8")):
                self._send_json(403, {"ok": False, "error": "管理密码错误"})
                return
            self._send_json(200, {"ok": True, "token": self._admin_token()})
            return
        if not self._is_admin():
            if path == "/api/settings" or path == "/api/config" or \
                    path.startswith("/api/fb/mode/") or \
                    path.startswith("/api/ext/") or path.startswith("/api/photos/"):
                self._deny_local_only()
                return
        if path.startswith("/api/fb/mode/") and path in (
                "/api/fb/mode/test", "/api/fb/mode/confirm", "/api/fb/mode/cancel"):
            with _FB_MODE_LOCK:
                self._handle_fb_mode_post(path)
            return
        if path == "/api/photos/upload":
            from urllib.parse import parse_qs
            q = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            ext = (q.get("ext") or [""])[0]
            data = self._read_body(self.PHOTO_MAX_BYTES + 1024)
            if data is None:
                try:
                    too_big = int(self.headers.get("Content-Length", "0")) > self.PHOTO_MAX_BYTES
                except ValueError:
                    too_big = False
                self._send_json(400, {"ok": False,
                                      "error": "图片超过 2MB" if too_big else "无效的图片数据"})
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
            ok, err = self.config.update(patch, installed_ids=self.ext.installed_ids())
            if ok:
                cur = self.config.get()
                # 显示器进程级配置真正变化才重启渲染进程（避免无谓的杀进程/拉起）
                if fb_restart_needed(prev, cur):
                    self._fb_restart()
                self._send_json(200, {"ok": True, "config": self._admin_cfg(cur)})
            else:
                self._send_json(400, {"ok": False, "error": err})
            return
        if path == "/api/ext/install":
            q = self.path.split("?", 1)
            filename = ""
            if len(q) > 1:
                from urllib.parse import parse_qs
                filename = (parse_qs(q[1]).get("filename") or [""])[0]
            # 与前端 64MiB / ExtModules.MAX_PKG_BYTES 保持一致
            data = self._read_body(64 * 1024 * 1024 + 1024 * 1024)
            if data is None:
                self._send_json(400, {"ok": False, "error": "无效的包数据"})
                return
            try:
                manifest = self.ext.install(data, filename, keep_backup=True)
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": str(e)})
                return
            mid = str(manifest.get("id") or "")
            defaults = {str(f.get("field") or f.get("key") or f.get("name")):
                        f.get("default", "")
                        for f in (manifest.get("config_schema") or [])
                        if isinstance(f, dict)
                        and (f.get("field") or f.get("key") or f.get("name"))}
            ok, err = self.config.add_ext_defaults(
                mid, defaults, installed_ids=self.ext.installed_ids())
            if not ok:
                self.ext.rollback_install(mid)
                self._send_json(500, {"ok": False,
                                      "error": "初始配置写入失败：%s" % err})
                return
            self.ext.commit_install(mid)
            cur_cfg = self.config.get()
            mc = (cur_cfg.get("ext_modules") or {}).get(mid) or {}
            module = {"id": mid, "enabled": bool(mc.get("enabled")),
                      "config": self._mask_ext_config(mid, mc.get("config") or {})}
            self._send_json(200, {"ok": True, "manifest": manifest,
                                  "module": module,
                                  "config": self._admin_cfg(cur_cfg)})
            return
        if path == "/api/ext/uninstall":
            obj = self._read_json()
            if not obj or not obj.get("id"):
                self._send_json(400, {"ok": False, "error": "缺少模组 ID"})
                return
            mid = str(obj["id"])
            try:
                trash = self.ext.uninstall(mid)
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": str(e)})
                return
            ok, err = self.config.remove_ext(mid)
            if not ok:
                self.ext.rollback_uninstall(trash, mid)
                self._send_json(500, {"ok": False, "error": err})
                return
            self.ext.finalize_uninstall(trash)
            self._send_json(200, {"ok": True,
                                  "config": self._admin_cfg(self.config.get())})
            return
        if path == "/api/ext/enable":
            obj = self._read_json()
            if not obj or not obj.get("id"):
                self._send_json(400, {"ok": False, "error": "缺少模组 ID"})
                return
            mid = str(obj["id"])
            conf = obj.get("config") if isinstance(obj.get("config"), dict) else None
            ok, err = self.config.set_ext_enabled(
                mid, bool(obj.get("enabled")), config=conf,
                installed_ids=self.ext.installed_ids())
            if ok:
                cur_cfg = self.config.get()
                mc = (cur_cfg.get("ext_modules") or {}).get(mid) or {}
                module = {"id": mid, "enabled": bool(mc.get("enabled")),
                          "config": self._mask_ext_config(mid, mc.get("config") or {})}
                self._send_json(200, {"ok": True, "module": module,
                                      "config": self._admin_cfg(cur_cfg)})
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
                with _PHOTO_LOCK:
                    try:
                        os.unlink(pp)
                    except FileNotFoundError:
                        pass
                    except OSError as e:
                        self._send_json(500, {"ok": False, "error": "删除失败：%s" % e})
                        return
            self._send_json(200, {"ok": True})
            return
        self._send_json(405, {"ok": False, "error": "Method Not Allowed"})


def restart_fb_renderer(config, var_dir, port):
    """按实例互斥地重启显示器渲染进程：
    只终止归属本实例的 fb_render.py（PID + 启动时间 + 脚本路径校验），
    停止等待退出后再按需拉起，并记录新的进程身份。"""
    fb_bin = fb_bin_path()
    with dash_proc.instance_lock(var_dir, "fb"):
        old_pids = dash_proc.owned_pids(var_dir, "fb", fb_bin)
        if old_pids:
            dash_proc.terminate_pids(old_pids, timeout=3.0)
            _fb_log(var_dir, "restart: 已终止旧渲染进程 %s" % old_pids)
        dash_proc.clear_proc_meta(var_dir, "fb")

        cfg = config.get()
        if not cfg.get("fb_enabled") or not os.path.exists("/dev/fb0"):
            _fb_log(var_dir, "restart: 未拉起（fb_enabled=%s, /dev/fb0=%s）"
                    % (cfg.get("fb_enabled"), os.path.exists("/dev/fb0")))
            return None
        if not os.path.isfile(fb_bin):
            _fb_log(var_dir, "restart: 未拉起（缺少 %s）" % fb_bin)
            return None
        log_path = os.path.join(var_dir, "fb.log")
        log = None
        try:
            log = open(log_path, "ab")
            env = dict(os.environ)
            env["TRIM_PKGVAR"] = var_dir
            env["TRIM_PKGETC"] = os.path.dirname(getattr(config, "path", "") or "")
            saved_mode = cfg.get("fb_output_mode")
            env["TRIM_FB_OUTPUT_MODE"] = json.dumps(saved_mode) if saved_mode else ""
            cmd = [python_exe(), fb_bin, "--fb", "/dev/fb0",
                   "--api", "http://127.0.0.1:%d" % port]
            if getattr(config, "path", ""):
                cmd.extend(["--config", config.path])
            proc = subprocess.Popen(
                cmd, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                env=env, start_new_session=True)
        except OSError as e:
            _fb_log(var_dir, "restart: 拉起失败 %r" % e)
            return None
        finally:
            if log is not None:
                log.close()
        dash_proc.write_proc_meta(var_dir, "fb", proc.pid, fb_bin)
        _fb_log(var_dir, "restart: 已拉起渲染进程 pid=%d (%s)"
                % (proc.pid, python_exe()))
        return proc.pid


def _fb_log(var_dir, msg):
    try:
        with open(os.path.join(var_dir, "fb.log"), "a", encoding="utf-8") as f:
            f.write("[backend %s] %s\n"
                    % (time.strftime("%m-%d %H:%M:%S"), msg))
    except OSError:
        pass
