#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fnOS 原生显示器驱动。Rust 通过管道输出 BGRA，Python 负责采集、轮播和设备。
"""

import argparse
import fcntl
import json
import mmap
import os
import signal
import threading
import time
import urllib.request

import fb_kms
import fb_modes

# 与 Web 端 style.css 保持一致的 6 套主题调色板
# （bg = style.css 各主题的 --bg1；新增主题时三处需同步：style.css / web js THEMES / 此处）
PALETTES = {
    "midnight": {"bg": "#0a1322", "text": "#e8eefb", "dim": "#93a5c4",
                 "accent": "#3b82f6", "warn": "#f59e0b", "danger": "#f87171",
                 "down": "#34d399", "up": "#fbbf24"},
    "graphite": {"bg": "#0e1013", "text": "#e7eaf0", "dim": "#9aa3b2",
                 "accent": "#2dd4bf", "warn": "#f59e0b", "danger": "#fb7185",
                 "down": "#4ade80", "up": "#fbbf24"},
    "emerald":  {"bg": "#04231a", "text": "#e4f7ee", "dim": "#8fc4ad",
                 "accent": "#34d399", "warn": "#fbbf24", "danger": "#fb7185",
                 "down": "#5eead4", "up": "#fcd34d"},
    "solar":    {"bg": "#1c1204", "text": "#fdf3e0", "dim": "#c9a878",
                 "accent": "#f59e0b", "warn": "#fbbf24", "danger": "#f87171",
                 "down": "#4ade80", "up": "#60a5fa"},
    "sakura":   {"bg": "#fdf1f6", "text": "#402a35", "dim": "#8c5d70",
                 "accent": "#ec4899", "warn": "#d97706", "danger": "#e11d48",
                 "down": "#10b981", "up": "#8b5cf6"},
    "light":    {"bg": "#f1f4f9", "text": "#1e293b", "dim": "#526077",
                 "accent": "#2563eb", "warn": "#d97706", "danger": "#dc2626",
                 "down": "#059669", "up": "#d97706"},
}

class FB:
    def __init__(self, path="/dev/fb0"):
        base = os.path.join("/sys/class/graphics",
                            os.path.basename(os.path.realpath(path)))
        def property_value(name):
            with open(os.path.join(base, name)) as f:
                return f.read().strip()
        vs = property_value("virtual_size")
        self.w, self.h = (int(x) for x in vs.split(",")[:2])
        bpp = int(property_value("bits_per_pixel"))
        if bpp != 32:
            raise RuntimeError("仅支持 32bpp 帧缓冲，当前 %dbpp" % bpp)
        stride_file = os.path.join(base, "stride")
        self.stride = max(self.w * 4,
                          int(property_value("stride"))
                          if os.path.exists(stride_file) else self.w * 4)
        self.fd = os.open(path, os.O_RDWR)
        # 文件锁保证同一帧缓冲只有一个渲染进程。后端保存设置时会先杀旧进程再拉起，
        # 存在锁释放竞态——这里等待拿锁而不是退出，否则屏幕会冻结在最后一帧
        deadline = time.time() + 15
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() >= deadline:
                    os.close(self.fd)
                    raise RuntimeError("另一个渲染进程正在使用 " + path)
                print("[fb] 等待帧缓冲锁释放…", flush=True)
                time.sleep(0.5)
        self.mm = mmap.mmap(self.fd, self.stride * self.h)
        self._row = self.w * 4

    def blit(self, bgra):
        """写完整帧或顶部连续整行，保留 stride 填充和其余各行。"""
        rows, extra = divmod(len(bgra), self._row)
        if extra or not 0 < rows <= self.h:
            raise ValueError("无效帧缓冲长度")
        if self.stride == self._row:
            self.mm[:len(bgra)] = bgra
            return
        for y in range(rows):
            off = y * self.stride
            self.mm[off:off + self._row] = \
                bgra[y * self._row:(y + 1) * self._row]

    def close(self):
        try:
            self.mm.close()
            os.close(self.fd)
        except OSError:
            pass


# --------------------------------------------------------------------------
_BUNDLED_FONT = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "fonts",
    "NotoSansSC-Regular.otf"))


def fetch_json(url, timeout=6):
    req = urllib.request.Request(url, headers={"User-Agent": "fnos-dashboard-fb/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


class Fetcher(threading.Thread):
    """独立采集，慢天气服务不会阻塞状态、时钟或轮播。"""

    def __init__(self, api, interval):
        super().__init__(daemon=True)
        self.api = api
        self.interval = max(1.0, interval)
        self.modules = {}
        self.snapshot = ({}, {}, True)
        self.ready = threading.Event()

    def _modules(self):
        while True:
            try:
                data = fetch_json(self.api + "/api/modules", timeout=30)
                if isinstance(data.get("modules"), dict):
                    self.modules = data["modules"]
            except Exception:
                pass
            time.sleep(max(2, self.snapshot[0].get("refresh", self.interval)))

    def run(self):
        threading.Thread(target=self._modules, daemon=True).start()
        url = self.api + "/api/status"
        while True:
            try:
                data = fetch_json(url, timeout=5)
                cfg = data["config"]
                stats = data["stats"]
                if not isinstance(cfg, dict) or not isinstance(stats, dict):
                    raise ValueError("无效的显示数据")
                delay = cfg.get("refresh", self.interval)
                self.snapshot = (cfg, stats, False)
            except Exception:
                cfg, stats, _ = self.snapshot
                self.snapshot = (cfg, stats, True)
                delay = 2
            self.ready.set()
            time.sleep(max(1, min(60, delay)))


def write_boot_state_file(var_dir, boot_state):
    """Publish a complete status record to the API in one atomic rename."""
    target = os.path.join(var_dir, "boot_state.json")
    tmp = target + ".%d.tmp" % os.getpid()
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(boot_state, f)
        os.replace(tmp, target)
    except OSError as exc:
        print("[fb] 无法记录显示状态 %s" % exc, flush=True)


class _StopRequested(BaseException):
    pass


_ACTIVE_DRIVER = None


def _register_driver(driver):
    global _ACTIVE_DRIVER
    _ACTIVE_DRIVER = driver


def _close_active_driver():
    global _ACTIVE_DRIVER
    d = _ACTIVE_DRIVER
    _ACTIVE_DRIVER = None
    if d is not None:
        try:
            d.close()
        except Exception:
            pass


def _install_stop_handlers():
    import atexit
    atexit.register(_close_active_driver)

    def _on_signal(signum, frame):
        raise _StopRequested()
    try:
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)
    except (ValueError, OSError):
        pass


class _OutputChanged(Exception):
    pass


def allow_partial(rotate, force_full, generation, last_gen):
    return not rotate and not force_full and generation == last_gen


def native_loop(controller, fetcher, var_dir, photos):
    import fb_native
    slides = fb_native.Slideshow()
    restart_delay = 0
    first_report = True
    while True:
        if restart_delay:
            time.sleep(restart_delay)
        driver = None
        force_full = True
        try:
            driver = fb_native.NativeDriver(fb_native.native_binary(), _BUNDLED_FONT, photos=photos)
            _register_driver(driver)
            print("[fb] 原生渲染器 pid=%d" % driver.p.pid, flush=True)
            last_page = None
            last_report = 0
            last_gen = None
            while True:
                start = time.monotonic()
                cfg, stats, offline = fetcher.snapshot
                rotate = cfg.get("fb_rotate", 0)
                fw, fh, generation = controller.geometry()
                w, h = (fh, fw) if rotate in (90, 270) else (fw, fh)
                pages = fb_native.build_pages(fetcher.modules, cfg.get("album_mode", "filler"),
                                              fb_native.photo_version(photos))
                page = slides.select(pages, cfg.get("rotate_seconds", 15), start)
                req = fb_native.request(w, h, stats, cfg, PALETTES, offline)
                req["page"] = page
                req["rotate"] = rotate
                # A generation change must draw a full frame even when w/h stay
                # identical (e.g. 800x600@60 -> 800x600@56 and back): Rust's cached
                # baseline belongs to another physical buffer otherwise.
                partial = allow_partial(rotate, force_full, generation, last_gen)
                pixels = driver.render(req, partial=partial)
                if not controller.write_frame(pixels, generation):
                    force_full = True
                    raise _OutputChanged()
                force_full = False
                last_gen = generation
                current_page = (page["index"], page["kind"], len(pages))
                if first_report or current_page != last_page or start - last_report >= 5:
                    write_boot_state_file(var_dir, {
                        "stage": "first-frame" if first_report else "streaming",
                        "pid": os.getpid(), "pct": 100, "ts": time.time(),
                        "backend": "native", "error": "", "offline": offline,
                        "page": page["kind"], "index": page["index"], "pages": len(pages),
                        "worker": driver.p.pid,
                    })
                    first_report = False
                    last_report = start
                    last_page = current_page
                time.sleep(max(0.05, 1 - (time.monotonic() - start)))
        except _OutputChanged:
            # A mode switch happened while Rust was drawing: immediately draw a
            # complete frame at the new geometry instead of sleeping 5 seconds.
            restart_delay = 0
            continue
        except _StopRequested:
            raise
        except Exception as exc:
            restart_delay = 5
            print("[fb] 原生渲染失败，5 秒后重试：%r" % exc, flush=True)
            write_boot_state_file(var_dir, {
                "stage": "error", "pid": os.getpid(), "ts": time.time(),
                "backend": "native", "error": str(exc)[:150], "pct": 0,
            })
        finally:
            if driver:
                driver.close()
            _register_driver(None)
        restart_delay = 5


def main():
    ap = argparse.ArgumentParser(description="fnOS 状态监视 显示器渲染器")
    ap.add_argument("--fb", default="/dev/fb0")
    ap.add_argument("--api", default="http://127.0.0.1:8199")
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--photos", default="",
                    help="相册图片目录（默认 TRIM_PKGVAR/photos）")
    ap.add_argument("--config", default=os.environ.get("TRIM_FB_CONFIG", ""),
                    help="config.json 路径，用于启动时读取已确认的原生分辨率")
    args = ap.parse_args()

    try:
        fb = FB(args.fb)
    except RuntimeError as e:
        print("[fb] %s" % e, flush=True)
        return
    W, H = fb.w, fb.h
    print("[fb] %dx%d stride=%d" % (W, H, fb.stride), flush=True)

    fetcher = Fetcher(args.api, args.interval)
    fetcher.start()
    fetcher.ready.wait(timeout=0.5)

    var_dir = os.environ.get("TRIM_PKGVAR", "/tmp")
    saved_mode = fb_modes.load_saved_mode_file(args.config)
    if saved_mode is None and not args.config:
        raw_saved = os.environ.get("TRIM_FB_OUTPUT_MODE", "")
        if raw_saved:
            try:
                candidate = json.loads(raw_saved)
                if fb_kms.valid_descriptor(candidate):
                    saved_mode = candidate
            except ValueError:
                pass
    controller = None
    server = None
    renderer_pid = os.getpid()
    _install_stop_handlers()
    try:
        controller = fb_modes.DisplayController(fb, var_dir, saved_mode=saved_mode)
        server = fb_modes.DisplayControlServer(controller)
        server.start()
        write_boot_state_file(var_dir, {
            "stage": "starting", "pct": 0, "error": "",
            "pid": renderer_pid, "ts": time.time(),
        })
        native_loop(controller, fetcher, var_dir, args.photos or os.path.join(var_dir, "photos"))
    except _StopRequested:
        print("[fb] 停止原生渲染", flush=True)
    finally:
        if server is not None:
            server.close()
        if controller is not None:
            controller.close()
        else:
            fb.close()


if __name__ == "__main__":
    main()
