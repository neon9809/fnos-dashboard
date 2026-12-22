"""Persistent Rust renderer. Only the Python parent writes the framebuffer."""
import json
import math
import os
import select
import struct
import subprocess
import time


# Match the panel / panel2 colors of the web style.css, including the light themes.
PANELS = {
    "midnight": ("#0f1b30", "#12203a"),
    "graphite": ("#171b22", "#1c2028"),
    "emerald": ("#0b3226", "#0e3a2c"),
    "solar": ("#2b1c08", "#33210b"),
    "sakura": ("#ffffff", "#f8e6ef"),
    "light": ("#ffffff", "#e8eef7"),
}


def request(width, height, stats, config, palettes, offline=False, clock=None):
    theme = config.get("theme", "midnight")
    if theme not in PANELS:
        theme = "midnight"
    panel, panel2 = PANELS[theme]
    palette = dict(palettes[theme], panel=panel, panel2=panel2)
    if config.get("accent"):
        palette["accent"] = config["accent"]
    return {"width": width, "height": height, "status": stats or {},
            "clock": clock or time.strftime("%H:%M:%S"), "offline": offline,
            "palette": palette, "unit": config.get("temp_unit", "C"),
            "inches": config.get("screen_inches", 0)}


def _transfer(fd, view, reading, deadline):
    while view:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("原生渲染器通信超时")
        r, w, _ = select.select([fd] if reading else [], [] if reading else [fd],
                                [], remaining)
        if not (r or w):
            raise TimeoutError("原生渲染器通信超时")
        try:
            n = os.readv(fd, [view]) if reading else os.write(fd, view)
        except BlockingIOError:
            continue
        if not n:
            raise EOFError("原生渲染器管道关闭")
        view = view[n:]


def _known(value):
    """NaN and Infinity are not JSON; the renderer shows them as unknown (None)."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _known(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_known(v) for v in value]
    return value


class NativeDriver:
    """JSON lines in, u32 little-endian byte count + BGRA rows out.

    The memoryview is valid until the next render. No previous frame copy.
    """
    def __init__(self, binary, font, timeout=8, photos=""):
        self.timeout = timeout
        self.buffer = bytearray()
        self.size = None
        self.p = subprocess.Popen([binary, font, photos], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, bufsize=0,
                                  env=dict(os.environ, RAYON_NUM_THREADS="1"))
        try:
            os.set_blocking(self.p.stdin.fileno(), False)
            os.set_blocking(self.p.stdout.fileno(), False)
        except BaseException:
            self.close()
            raise

    def render(self, req, partial=False):
        w, h = req["width"], req["height"]
        partial = partial and self.size == (w, h)
        payload = (json.dumps(_known(dict(req, partial=partial)), ensure_ascii=False,
                              allow_nan=False, separators=(",", ":")) + "\n") \
            .encode("utf-8", "replace")
        deadline = time.monotonic() + self.timeout
        _transfer(self.p.stdin.fileno(), memoryview(payload), False, deadline)
        header = bytearray(4)
        fd = self.p.stdout.fileno()
        _transfer(fd, memoryview(header), True, deadline)
        size, = struct.unpack("<I", header)
        full = w * h * 4
        if (not size or size > full or size % (w * 4)
                or (size != full and not partial)):
            raise ValueError("原生渲染帧长度异常 %d / %d" % (size, full))
        if self.size != (w, h):
            self.buffer = bytearray(full)
        frame = memoryview(self.buffer)[:size]
        _transfer(fd, frame, True, deadline)
        self.size = (w, h)
        return frame

    def close(self):
        self.p.stdin.close()
        self.p.stdout.close()
        try:
            self.p.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()


def native_binary(machine=None):
    """Normalize only supported Linux architectures, never run a foreign ELF."""
    import platform
    arch = (machine or platform.machine()).lower()
    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(arch, arch)
    if arch not in ("x86_64", "aarch64"):
        raise RuntimeError("不支持的显示器架构 %s" % arch)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "native",
                        arch, "fnos-native-renderer")


def photo_upload_error(data):
    """Run the packaged renderer's JPEG decoder before publishing the new photo."""
    try:
        result = subprocess.run([native_binary(), "--check-jpeg"], input=data,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env=dict(os.environ, RAYON_NUM_THREADS="1"), timeout=15)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return "图片校验失败，请稍后重试"
    if result.returncode == 0:
        return ""
    if result.returncode == 2:
        return "JPG 图片损坏或无法解码"
    if result.returncode == 3:
        return "图片超过 3200 万像素，请缩小尺寸后再上传"
    return "图片校验失败，请稍后重试"


def photo_version(directory):
    """Only the JPEG published by the backend is accepted by the renderer.

    Uploads are capped lower, but a JPEG left by an older version still shows.
    """
    for ext in ("jpg", "jpeg"):
        path = os.path.join(directory, "current." + ext)
        try:
            stat = os.stat(path, follow_symlinks=False)
            if not os.path.islink(path) and 0 < stat.st_size <= 10 * 1024 * 1024:
                return "%s:%d:%d" % (ext, stat.st_ino, stat.st_mtime_ns)
        except OSError:
            pass
    return ""


def build_pages(modules, mode, photo):
    pages = [{"kind": "system"}]
    cal, wx = modules.get("calendar"), modules.get("weather")
    if cal or wx:
        pages.append({"kind": "calwx", "calendar": cal, "weather": wx})
    plans, legacy = [], []
    for key, payload in sorted((modules.get("ext") or {}).items()):
        if not isinstance(payload, dict):
            continue
        if payload.get("windows") or payload.get("layout") == "half":
            plans.append(payload)
        else:
            legacy.append({"kind": "legacy", "payload": payload})
    for i in range(0, len(plans), 2):
        pair = plans[i:i+2]
        pages.append({"kind": "plans", "list": pair,
                      "photo": photo if len(pair) == 1 and mode != "page" else ""})
    pages.extend(legacy)
    if photo and mode in ("page", "both"):
        pages.append({"kind": "album", "photo": photo})
    return pages


class Slideshow:
    def __init__(self):
        self.index = 0
        self.period = self.deadline = 0
        self.count = 0

    def select(self, pages, period, now):
        if self.index >= len(pages):
            self.index = 0
        if self.period != period or self.count != len(pages):
            self.count, self.period, self.deadline = len(pages), period, now + period
        if now >= self.deadline:
            self.index = (self.index + 1) % len(pages)
            self.deadline = now + period
        remaining = max(1, int(self.deadline - now + 0.999))
        return dict(pages[self.index], index=self.index + 1, count=len(pages),
                    remaining=remaining)
