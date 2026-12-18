#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fnOS 状态监视 —— 显示器（framebuffer）渲染器。

参考 lcdsimple 的实现原理：从后端拉取 JSON 快照，直接绘制到 /dev/fb0。
- 布局按实际分辨率自适应分档（标准 ar≥1.4 / 紧凑 ar<1.4），不再钉死 1280×800 基准
- 系统页 v2：三列等分（CPU ｜ 内存+网络 ｜ 温度+存储）或紧凑三行
  （CPU｜存储 → 内存｜网络 → 温度拉通）；CPU 展示最忙 4 核（柱顶该核温度、
  柱下核号与频率）+ 全核最高/最低/中位/平均；存储为「一圈一卷」圈格式（≤12 圈，
  超出前 11 按用量降序 + 第 12 圈 total 合计）
- 轮换：系统页 → 日历/天气 → 用量模组两两拼卡（windows schema v2，空半页按
  album_mode=filler 补相册）→ 独立相册页（album_mode=page/both）
- 字体：优先 PIL + 系统 CJK 字体，缺失时退回内置 5x7 ASCII 字体
"""

import argparse
import base64
import datetime
import fcntl
import json
import mmap
import os
import re
import signal
import socket
import statistics
import struct
import sys
import threading
import time
import urllib.request

# WMO_TEXT / WMO_EN 与 dashboard 后端共用一份正本（dash_modules）
from dash_modules import WMO_EN, WMO_TEXT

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

WEEKDAY_EN = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
WEEKDAY_ZH_SHORT = ("一", "二", "三", "四", "五", "六", "日")

# 内置 5x7 ASCII 字体（公有领域字形数据），用于无 PIL 环境的回退渲染
FONT5X7 = {
    ' ': (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00),
    '0': (0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E),
    '1': (0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E),
    '2': (0x0E, 0x11, 0x01, 0x02, 0x04, 0x08, 0x1F),
    '3': (0x1F, 0x02, 0x04, 0x02, 0x01, 0x11, 0x0E),
    '4': (0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02),
    '5': (0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E),
    '6': (0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E),
    '7': (0x1F, 0x02, 0x04, 0x02, 0x01, 0x11, 0x0E),
    '8': (0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E),
    '9': (0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C),
    'A': (0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    'B': (0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E),
    'C': (0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E),
    'D': (0x1C, 0x12, 0x11, 0x11, 0x11, 0x12, 0x1C),
    'E': (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F),
    'F': (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10),
    'G': (0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F),
    'H': (0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    'I': (0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    'K': (0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11),
    'L': (0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F),
    'M': (0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11),
    'N': (0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11),
    'O': (0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    'P': (0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10),
    'R': (0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11),
    'S': (0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E),
    'T': (0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    'U': (0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    'V': (0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04),
    'W': (0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11),
    'Y': (0x11, 0x11, 0x0A, 0x04, 0x04, 0x04, 0x04),
    'Z': (0x1F, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1F),
    '%': (0x19, 0x1A, 0x02, 0x04, 0x08, 0x0B, 0x13),
    '.': (0x00, 0x00, 0x00, 0x00, 0x00, 0x0C, 0x0C),
    ',': (0x00, 0x00, 0x00, 0x00, 0x0C, 0x04, 0x08),
    ':': (0x00, 0x0C, 0x0C, 0x00, 0x0C, 0x0C, 0x00),
    '-': (0x00, 0x00, 0x00, 0x1F, 0x00, 0x00, 0x00),
    '+': (0x00, 0x04, 0x04, 0x1F, 0x04, 0x04, 0x00),
    '/': (0x01, 0x01, 0x02, 0x04, 0x08, 0x10, 0x10),
    '(': (0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02),
    ')': (0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08),
    '^': (0x04, 0x0E, 0x15, 0x04, 0x04, 0x00, 0x00),
    'v': (0x00, 0x00, 0x04, 0x04, 0x15, 0x0E, 0x04),
    'G': (0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F),
    'J': (0x07, 0x02, 0x02, 0x02, 0x02, 0x12, 0x0C),
    'Q': (0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D),
    'X': (0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11),
}


def hex_rgb(s):
    s = s.lstrip("#")
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


def blend(c1, c2, t):
    """在 RGB 画布上模拟半透明：c1 为主色，向 c2 混合 t。"""
    return tuple(int(c1[i] * (1 - t) + c2[i] * t) for i in range(3))


def pct_color(pal, pct):
    return pal["accent"] if pct < 60 else (pal["warn"] if pct < 85 else pal["danger"])


def temp_color(pal, t):
    return pal["danger"] if t >= 80 else (pal["warn"] if t >= 65 else pal["dim"])


def human_bytes(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return "%.0f%s" % (n, u) if u != "B" else "%dB" % n
        n /= 1024
    return "%.1fPB" % n


def fmt_countdown(remain_s):
    try:
        r = max(0, int(remain_s))
    except (TypeError, ValueError):
        return "--"
    if r >= 86400:
        return "%dd %dh" % (r // 86400, (r % 86400) // 3600)
    if r >= 3600:
        return "%dh %dm" % (r // 3600, (r % 3600) // 60)
    return "%dm" % max(1, r // 60)


def short_vol_name(mount):
    """简化卷名：取挂载点尾段；/vol1 → v1、/mnt/data → data。"""
    tail = (mount or "").rstrip("/").split("/")[-1] or ""
    m = re.fullmatch(r"vol(\d+)", tail, re.I)
    if m:
        return "v" + m.group(1)
    if not tail or tail in (".", ".."):
        return "sys"
    return tail[:8]


# --------------------------------------------------------------------------
# 帧缓冲设备
# --------------------------------------------------------------------------
class FB:
    def __init__(self, path="/dev/fb0"):
        base = os.path.join("/sys/class/graphics",
                            os.path.basename(os.path.realpath(path)))
        vs = open(os.path.join(base, "virtual_size")).read().strip()
        self.w, self.h = (int(x) for x in vs.split(",")[:2])
        bpp = int(open(os.path.join(base, "bits_per_pixel")).read().strip())
        if bpp != 32:
            raise RuntimeError("仅支持 32bpp 帧缓冲，当前 %dbpp" % bpp)
        stride_file = os.path.join(base, "stride")
        self.stride = max(self.w * 4,
                          int(open(stride_file).read().strip())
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
        """bgra: W*H*4，按行写入（处理 stride 对齐）。"""
        if self.stride == self._row:
            self.mm[0:self._row * self.h] = bgra[:self._row * self.h]
            return
        for y in range(self.h):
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
# 绘图画布（PIL 后端：支持 CJK；ASCII 后端：内置 5x7 字体）
# --------------------------------------------------------------------------
# 内置字体（Noto Sans SC，SIL OFL 1.1，随应用打包）：跨设备字宽恒定、
# 不依赖系统是否安装字体；系统字体作后备
_BUNDLED_FONT = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "fonts",
    "NotoSansSC-Regular.otf"))
FONT_LATIN_CANDIDATES = (
    _BUNDLED_FONT,
    "/usr/share/fonts/truetype/noto/NotoSansMono-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Menlo.ttc",
    "/System/Library/Fonts/Helvetica.ttc",
)
FONT_CJK_CANDIDATES = (
    _BUNDLED_FONT,
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
)


class PilCanvas:
    name = "pil"

    def __init__(self, w, h):
        from PIL import Image, ImageDraw, ImageFont
        self._Image, self._ImageFont, self._ImageDraw = Image, ImageFont, ImageDraw
        self._font_cache = {}
        self.w, self.h = w, h
        self.img = Image.new("RGB", (w, h), (0, 0, 0))
        self.draw = ImageDraw.Draw(self.img)
        latin = next((p for p in FONT_LATIN_CANDIDATES if os.path.exists(p)), None)
        cjk = next((p for p in FONT_CJK_CANDIDATES if os.path.exists(p)), None)
        if not latin and not cjk:
            raise RuntimeError("未找到可用的系统字体")
        self.latin_path = latin or cjk
        self.cjk_path = cjk or latin

    def _font(self, size, cjk=False):
        size = max(8, int(size))
        key = (size, cjk)
        f = self._font_cache.get(key)
        if f is None:
            f = self._ImageFont.truetype(
                self.cjk_path if cjk else self.latin_path, size)
            self._font_cache[key] = f
        return f

    @staticmethod
    def _runs(s):
        """按 ASCII / 非 ASCII 分段，为各段选择合适字体。"""
        runs = []
        cur, cur_ascii = "", None
        for ch in str(s):
            a = ord(ch) < 128
            if cur_ascii is None or a == cur_ascii:
                cur += ch
                cur_ascii = a
            else:
                runs.append((cur, cur_ascii))
                cur, cur_ascii = ch, a
        if cur:
            runs.append((cur, cur_ascii))
        return runs

    def begin(self, bg):
        self.draw.rectangle([0, 0, self.w, self.h], fill=bg)

    def text(self, x, y, s, size, color, anchor="la"):
        runs = self._runs(s)
        widths = [self.draw.textlength(t, font=self._font(size, not a))
                  for t, a in runs]
        total = sum(widths)
        if anchor[0] == "r":
            x -= total
        elif anchor[0] in ("c", "m"):
            x -= total / 2
        va = anchor[1] if len(anchor) > 1 else "a"
        for (t, is_ascii), w in zip(runs, widths):
            self.draw.text((x, y), t, font=self._font(size, not is_ascii),
                           fill=color, anchor="l" + va)
            x += w

    def text_w(self, s, size):
        return self.draw.textlength(
            str(s), font=self._font(size, cjk=any(ord(ch) > 127 for ch in str(s))))

    def rect(self, x, y, w, h, color, radius=0, outline=None):
        if radius > 0:
            try:
                self.draw.rounded_rectangle([x, y, x + w, y + h], radius=radius,
                                            fill=color, outline=outline, width=2)
                return
            except AttributeError:
                pass
        self.draw.rectangle([x, y, x + w, y + h], fill=color, outline=outline)

    def line(self, x1, y1, x2, y2, color, width=2):
        self.draw.line([x1, y1, x2, y2], fill=color, width=width)

    def ellipse(self, x, y, w, h, color, outline=None):
        self.draw.ellipse([x, y, x + w, y + h], fill=color, outline=outline)

    def ring(self, cx, cy, r, lw, pct, color, track, tick=False):
        """环形仪表：PIL arc。tick=True 时画 85% 警戒刻度。"""
        self.draw.arc([cx - r, cy - r, cx + r, cy + r], 0, 359,
                      fill=track, width=lw)
        if pct > 0.3:
            self.draw.arc([cx - r, cy - r, cx + r, cy + r], -90,
                          -90 + 360 * min(100.0, pct) / 100.0,
                          fill=color, width=lw)
        if tick:
            import math
            a = 3.14 / 2 + 2 * math.pi * 0.85       # 85% 处（弧坐标）
            x1 = cx + (r + lw) * 0.809 * -1
            y1 = cy - (r + lw) * 0.588
            x2 = cx + (r + lw + 4) * 0.809 * -1
            y2 = cy - (r + lw + 4) * 0.588
            self.draw.line([x1, y1, x2, y2], fill=pal_danger_cache[0], width=max(2, lw // 4))

    def image_paste(self, img):
        self.img.paste(img, (0, 0))

    def ink_center_offset(self, s, size):
        s = str(s)
        f = self._font(size, cjk=any(ord(ch) > 127 for ch in s))
        pad = max(8, int(size))
        tmp = self._Image.new("RGBA", (int(size) * max(1, len(s)) + pad * 2,
                                       int(size) * 2 + pad * 2), (0, 0, 0, 0))
        self._ImageDraw.Draw(tmp).text((pad, pad), s, font=f, fill=(255, 255, 255))
        bbox = tmp.getbbox()
        if not bbox:
            return 0.0, 0.0
        adv = self.draw.textlength(s, font=f)
        asc, desc = f.getmetrics()
        acx = pad + adv / 2
        acy = pad + (asc + desc) / 2
        return (bbox[0] + bbox[2]) / 2 - acx, (bbox[1] + bbox[3]) / 2 - acy

    def to_bgra(self, rotate=0):
        img = self.img
        if rotate:
            rot = getattr(self._Image, "Transpose", self._Image)
            angle = {90: rot.ROTATE_90, 180: rot.ROTATE_180, 270: rot.ROTATE_270}.get(rotate)
            if angle is not None:
                img = img.transpose(angle)
        return img.convert("RGBA").tobytes("raw", "BGRA")


class AsciiCanvas:
    """无 PIL 时的回退画布：仅 ASCII，整数倍放大 5x7 字形。"""
    name = "ascii"

    def __init__(self, w, h):
        self.w, self.h = w, h
        self.buf = bytearray(w * h * 4)
        self._bg = None

    @staticmethod
    def _clamp(s):
        out = []
        for ch in s:
            if ch in FONT5X7:
                out.append(ch)
            elif ch.upper() in FONT5X7:
                out.append(ch.upper())
            else:
                out.append('?')
        return "".join(out)

    def begin(self, bg):
        b, g, r = bg
        self._bg = bytes((b, g, r, 255)) * (self.w * self.h)
        self.buf[:] = self._bg

    def _px(self, x, y, color):
        x, y = int(x), int(y)
        if 0 <= x < self.w and 0 <= y < self.h:
            i = (y * self.w + x) * 4
            self.buf[i:i + 4] = bytes((color[2], color[1], color[0], 255))

    def rect(self, x, y, w, h, color, radius=0, outline=None):
        for yy in range(max(0, int(y)), min(self.h, int(y + h))):
            row = yy * self.w
            for xx in range(max(0, int(x)), min(self.w, int(x + w))):
                i = (row + xx) * 4
                self.buf[i:i + 4] = bytes((color[2], color[1], color[0], 255))

    def line(self, x1, y1, x2, y2, color, width=2):
        x1, y1, x2, y2 = int(x1), int(y1), int(x2), int(y2)
        width = max(1, int(width))
        steps = max(abs(x2 - x1), abs(y2 - y1)) + 1
        for s in range(steps):
            x = x1 + (x2 - x1) * s // steps
            y = y1 + (y2 - y1) * s // steps
            self.rect(x, y, width, width, color)

    def ellipse(self, x, y, w, h, color, outline=None):
        cx, cy = x + w / 2, y + h / 2
        for yy in range(int(y), int(y + h)):
            for xx in range(int(x), int(x + w)):
                if ((xx - cx) / (w / 2)) ** 2 + ((yy - cy) / (h / 2)) ** 2 <= 1:
                    self._px(xx, yy, color)

    def ring(self, cx, cy, r, lw, pct, color, track, tick=False):
        """ASCII 近似：外圈实心 track + 内圆底色 + 中心数字（状态靠颜色区分）。"""
        self.ellipse(cx - r - lw, cy - r - lw, 2 * (r + lw), 2 * (r + lw), track)
        self.ellipse(cx - r, cy - r, 2 * r, 2 * r, (0, 0, 0))

    def text(self, x, y, s, size, color, anchor="la"):
        s = self._clamp(str(s))
        scale = max(1, int(round(size / 14.0)))
        adv = 6 * scale
        total = len(s) * adv
        if anchor[0] == "r":
            x -= total
        elif anchor[0] == "c":
            x -= total // 2
        if anchor[1] == "m":
            y -= 4 * scale
        elif anchor[1] == "b":
            y -= 8 * scale
        elif anchor[1] == "s":
            y -= 7 * scale      # 基线对齐（ASCII 字形 7 行高）
        for ch in s:
            rows = FONT5X7.get(ch)
            if rows:
                for ry, bits in enumerate(rows):
                    for rx in range(5):
                        if bits & (0x10 >> rx):
                            self.rect(x + rx * scale, y + ry * scale,
                                      scale, scale, color)
            x += adv

    def text_w(self, s, size):
        scale = max(1, int(round(size / 14.0)))
        return len(str(s)) * 6 * scale

    def ink_center_offset(self, s, size):
        return 0.0, 0.0

    def to_bgra(self, rotate=0):
        if not rotate:
            return bytes(self.buf)
        w, h = self.w, self.h
        px = memoryview(self.buf).cast("I")
        out = bytearray()
        if rotate == 90:
            for dy in range(w):
                out += px[w - 1 - dy::w].tobytes()
        elif rotate == 180:
            for dy in range(h):
                base = (h - 1 - dy) * w
                out += px[base:base + w][::-1].tobytes()
        else:
            for dy in range(w):
                out += px[dy::w][::-1].tobytes()
        return bytes(out)


pal_danger_cache = [(248, 113, 113)]   # ring tick 颜色，主循环每帧刷新


# --------------------------------------------------------------------------
# 页面绘制
# --------------------------------------------------------------------------
class Rect:
    def __init__(self, x, y, w, h):
        self.x, self.y, self.w, self.h = x, y, w, h


class Renderer:
    def __init__(self, canvas, W, H, scale):
        self.c = canvas
        self.W, self.H = W, H
        self.s = scale

    def header(self, pal, host, now, offline, page_name="", uptime_s=None):
        s = self.s
        c = self.c
        sub = str(host)[:24]
        if uptime_s and uptime_s >= 86400:
            sub = "%s · 运行 %d 天" % (sub, int(uptime_s) // 86400)
        # 三个元素共用同一条文字基线，避免不同字号导致的视觉错位
        base = 44 * s
        c.text(24 * s, base, sub, 24 * s, pal["dim"], anchor="ls")
        clock = now.strftime("%H:%M:%S")
        c.text(self.W - 24 * s, base, clock, 32 * s, pal["text"], anchor="rs")
        if page_name:
            c.text(self.W / 2, base, page_name, 20 * s, pal["dim"], anchor="ms")
        c.line(24 * s, 70 * s, self.W - 24 * s, 70 * s, pal["accent"], 2)
        if offline:
            c.text(self.W - 24 * s, 88 * s, "OFFLINE", 20 * s,
                   pal["danger"], anchor="rt")

    def footer(self, pal, pages, idx, rotate):
        s = self.s
        c = self.c
        n = len(pages)
        total_w = n * 18 * s
        x0 = self.W / 2 - total_w / 2
        dim = blend(pal["bg"], pal["dim"], 0.65)
        for i in range(n):
            c.ellipse(x0 + i * 18 * s, self.H - 34 * s, 10 * s, 10 * s,
                      pal["accent"] if i == idx else dim)
        remain = int(rotate - (time.time() % rotate))
        c.text(self.W - 24 * s, self.H - 44 * s, "%ds" % remain, 20 * s,
               pal["dim"], anchor="rt")

    # ---- 通用卡片框架 ----
    def card_frame(self, pal, rc, title, badge=""):
        """卡片底 + 标题行，返回内容区 Rect。"""
        s = self.s
        c = self.c
        c.rect(rc.x, rc.y, rc.w, rc.h,
               blend(pal["bg"], pal["dim"], 0.10), radius=max(6, int(12 * s)))
        c.text(rc.x + 12 * s, rc.y + 9 * s, title, 18 * s, pal["dim"])
        if badge:
            c.text(rc.x + rc.w - 12 * s, rc.y + 10 * s, str(badge)[:30],
                   14 * s, pal["dim"], anchor="rt")
        return Rect(rc.x + 12 * s, rc.y + 30 * s, rc.w - 24 * s, rc.h - 40 * s)

    def ring_gauge(self, pal, cx, cy, r, lw, pct, val, val_fs, unit,
                   tick85=False):
        c = self.c
        c.ring(cx, cy, r, lw, pct, pct_color(pal, pct),
               blend(pal["bg"], pal["dim"], 0.28), tick=tick85)
        c.text(cx, cy, str(val), val_fs, pal["text"], anchor="mm")
        if unit:
            c.text(cx + r * 0.45, cy - val_fs * 0.55, unit,
                   max(9, int(val_fs * 0.42)), pal["dim"], anchor="lm")

    def stat4(self, pal, rc, items, fs=None):
        """四格统计：items=[(k, v, color, who)]；who 仅在格子足够高时绘制。"""
        s = self.s
        c = self.c
        n = len(items)
        cw = rc.w / n
        fs = fs or max(11, int(18 * s))
        show_who = rc.h >= 42 * s
        for i, (kk, vv, col, who) in enumerate(items):
            x = rc.x + i * cw
            c.rect(x + 2 * s, rc.y, cw - 4 * s, rc.h,
                   blend(pal["bg"], pal["dim"], 0.16), radius=max(4, int(8 * s)))
            c.text(x + cw / 2, rc.y + 4 * s, kk, max(10, int(13 * s)),
                   pal["dim"], anchor="ma")
            v_fs = min(fs, int(rc.h * (0.42 if show_who else 0.52)))
            c.text(x + cw / 2, rc.y + rc.h * (0.52 if show_who else 0.55), str(vv),
                   v_fs, col or pal["text"], anchor="mm")
            if show_who and who and str(who) not in ("&nbsp;", " "):
                c.text(x + cw / 2, rc.y + rc.h - 4 * s, str(who)[:10],
                       max(9, int(12 * s)), pal["dim"], anchor="mb")

    # ---- 系统页 v2 ----
    def page_system_v2(self, pal, st, cfg, now):
        c = self.c
        W, H, s = self.W, self.H, self.s
        std = W / H >= 1.4
        hdr_h = 100 * s
        foot_h = 60 * s
        gap = 10 * s
        top = hdr_h + 6 * s
        avail_h = H - top - foot_h - gap * (3 if not std else 1)
        pad = 18 * s
        cpu = st.get("cpu") or {}
        mem = st.get("memory") or {}
        net = (st.get("net") or {}).get("ifaces") or []
        temps = (st.get("temps") or {}).get("sensors") or []
        disks = st.get("disks") or []

        if std:
            colw = (W - pad * 2 - gap * 2) / 3
            colh = avail_h
            cpu_rc = Rect(pad, top, colw, colh)
            mrc = Rect(pad + colw + gap, top, colw, (colh - gap) / 2)
            nrc = Rect(pad + colw + gap, top + (colh - gap) / 2 + gap, colw,
                       (colh - gap) / 2)
            trc = Rect(pad + (colw + gap) * 2, top, colw, (colh - gap) / 2)
            drc = Rect(pad + (colw + gap) * 2, top + (colh - gap) / 2 + gap,
                       colw, (colh - gap) / 2)
        else:
            r1h = avail_h * 0.42
            r2h = (avail_h - r1h - gap * 2) * 0.52
            r3h = avail_h - r1h - r2h - gap * 2
            cpu_rc = Rect(pad, top, (W - pad * 2 - gap) / 2, r1h)
            drc = Rect(pad + (W - pad * 2 - gap) / 2 + gap, top,
                       (W - pad * 2 - gap) / 2, r1h)
            mrc = Rect(pad, top + r1h + gap, (W - pad * 2 - gap) / 2, r2h)
            nrc = Rect(pad + (W - pad * 2 - gap) / 2 + gap, top + r1h + gap,
                       (W - pad * 2 - gap) / 2, r2h)
            trc = Rect(pad, top + r1h + r2h + gap * 2, W - pad * 2, r3h)

        self.cpu_card(pal, cpu_rc, cpu)
        self.mem_tile(pal, mrc, mem)
        self.net_tile(pal, nrc, net)
        self.temp_tile(pal, trc, temps)
        self.disk_grid(pal, drc, disks)

    def cpu_card(self, pal, rc, cpu):
        inner = self.card_frame(pal, rc, "CPU",
                                "%d 核" % cpu.get("core_count", 0))
        s = self.s
        c = self.c
        cores = list(cpu.get("cores") or [])
        freqs = cpu.get("freqs") or []
        ctemps = cpu.get("core_temps") or {}
        usage = cpu.get("usage") or 0.0

        # 最忙 4 核（垂直预算：大字区 → 柱区 → 频率两行 → 统计行）
        top = sorted(range(len(cores)), key=lambda i: -cores[i])[:4]
        stats_h = 56 * s
        freq_h = 52 * s
        big_fs = max(26, int(min(inner.w * 0.28, 64 * s)))
        c.text(inner.x, inner.y, "%.0f" % usage, big_fs, pct_color(pal, usage))
        c.text(inner.x + big_fs * 1.28, inner.y + big_fs * 0.82, "%",
               max(11, int(big_fs * 0.34)), pal["dim"])
        load = cpu.get("load") or [0, 0, 0]
        c.text(inner.x + inner.w, inner.y + big_fs * 0.30,
               "负载 %.2f %.2f %.2f" % tuple(load[:3]),
               max(11, int(15 * s)), pal["dim"], anchor="rt")
        by = inner.y + big_fs * 0.95 + 10 * s
        bh = max(30 * s, inner.y + inner.h - stats_h - freq_h - by)
        if not cores:
            c.text(inner.x + inner.w / 2, inner.y + inner.h * 0.5,
                   "--", 30 * s, pal["dim"], anchor="mm")
        else:
            bar_fs = max(10, int(13 * s))
            badge_fs = max(10, int(13 * s))
            ids_fs = max(10, int(13 * s))
            colw = min(inner.w * 0.34, 96 * s)
            total_w = colw * len(top) + 14 * s * (len(top) - 1)
            bx0 = inner.x + max(0, (inner.w - total_w) / 2)
            gap = 14 * s
            bx = bx0
            for ci in top:
                u = cores[ci]
                color = pct_color(pal, u)
                freq = freqs[ci] if ci < len(freqs) else 0
                temp = ctemps.get(ci)
                tcol = temp_color(pal, temp) if temp else blend(
                    pal["bg"], pal["dim"], 0.5)
                c.text(bx + colw / 2, by, ("%.0f℃" % temp) if temp else "--",
                       badge_fs, tcol, anchor="ma")
                track = blend(pal["bg"], pal["dim"], 0.16)
                c.rect(bx, by + 16 * s, colw, bh, track, radius=max(3, int(5 * s)))
                fh = max(0, min(bh, bh * u / 100.0))
                if fh >= 2 * s:
                    c.rect(bx, by + 16 * s + bh - fh, colw, fh, color,
                           radius=max(3, int(5 * s)))
                if bh >= 34 * s:
                    c.text(bx + colw / 2, by + 16 * s + bh - fh + 8 * s,
                           "%d%%" % round(u), bar_fs, pal["text"], anchor="ma")
                c.text(bx + colw / 2, by + 16 * s + bh + 5 * s,
                       "C%d" % ci, ids_fs, pal["text"], anchor="ma")
                c.text(bx + colw / 2, by + 16 * s + bh + 23 * s,
                       ("%.2fG" % (freq / 1000.0)) if freq else "--",
                       ids_fs - 1, pal["dim"], anchor="ma")
                bx += colw + gap

        # 全核统计
        if cores:
            med = statistics.median(cores)
            items = [("最高", "%.0f%%" % max(cores), pct_color(pal, max(cores)),
                      "C%d" % cores.index(max(cores))),
                     ("最低", "%.0f%%" % min(cores), pal["text"], ""),
                     ("中位", "%.0f%%" % med, pal["text"], ""),
                     ("平均", "%.0f%%" % (sum(cores) / len(cores)), pal["text"], "")]
            self.stat4(pal, Rect(inner.x, inner.y + inner.h - stats_h,
                                 inner.w, stats_h), items,
                       fs=max(11, int(14 * s)))

    def mem_tile(self, pal, rc, mem):
        inner = self.card_frame(pal, rc, "内存",
                                ("Swap %.0f%%" % (mem.get("swap_used", 1) /
                                                  max(1, mem.get("swap_total", 1)) * 100))
                                if mem.get("swap_total") else "")
        s = self.s
        c = self.c
        usage = mem.get("usage") or 0.0
        rs = min(inner.w, inner.h) * 0.42
        cx = inner.x + rs + 16 * s
        cy = inner.y + inner.h / 2
        lw = max(6, int(rs * 0.18))
        self.ring_gauge(pal, cx, cy, r=rs / 2, lw=lw, pct=usage,
                        val="%.0f" % usage, val_fs=int(rs * 0.34), unit="%")
        gb = 2 ** 30
        tx = cx + rs / 2 + 16 * s
        c.text(tx, cy - inner.h * 0.16, "已用 %s / %s"
               % (human_bytes(mem.get("used", 0)), human_bytes(mem.get("total", 0))),
               max(12, int(16 * s)), pal["text"])
        if mem.get("cached"):
            c.text(tx, cy + inner.h * 0.04, "缓存 %s · 可用 %s"
                   % (human_bytes(mem.get("cached", 0)),
                      human_bytes(mem.get("available", 0))),
                   max(11, int(14 * s)), pal["dim"])
        c.text(inner.x + inner.w / 2, inner.y + inner.h - 4 * s,
               "Swap %s / %s" % (human_bytes(mem.get("swap_used", 0)),
                                 human_bytes(mem.get("swap_total", 0)))
               if mem.get("swap_total") else "无 Swap",
               max(11, int(14 * s)), pal["dim"], anchor="mb")

    def net_tile(self, pal, rc, net):
        inner = self.card_frame(pal, rc, "网络",
                                net[0]["name"] if net else "")
        s = self.s
        c = self.c
        primary = net[0] if net else None
        down = primary.get("rx_rate", 0) if primary else 0
        up = primary.get("tx_rate", 0) if primary else 0
        cw = inner.w / 2
        rate_fs = max(16, int(26 * s))
        for i, (arrow, val, col, cum) in enumerate([
                ("↓", down, pal["down"], primary.get("rx", 0) if primary else 0),
                ("↑", up, pal["up"], primary.get("tx", 0) if primary else 0)]):
            x = inner.x + i * cw
            c.rect(x + 4 * s, inner.y + 6 * s, cw - 8 * s, inner.h - 12 * s,
                   blend(pal["bg"], pal["dim"], 0.16), radius=max(4, int(8 * s)))
            c.text(x + cw / 2, inner.y + inner.h * 0.24, arrow,
                   max(14, int(20 * s)), col, anchor="mm")
            c.text(x + cw / 2, inner.y + inner.h * 0.48,
                   "%s/s" % human_bytes(val), rate_fs, col, anchor="mm")
            c.text(x + cw / 2, inner.y + inner.h * 0.76,
                   "累计 %s" % human_bytes(cum), max(10, int(13 * s)),
                   pal["dim"], anchor="mm")

    def temp_tile(self, pal, rc, sensors, wide=False):
        title = "温度"
        badge = ("共 %d 个传感器 · 全列名" if len(sensors) <= 4
                 else "共 %d 个传感器 · 统计") % len(sensors) if sensors else ""
        inner = self.card_frame(pal, rc, title, badge)
        s = self.s
        c = self.c
        if not sensors:
            c.text(inner.x + inner.w / 2, inner.y + inner.h / 2, "--",
                   26 * s, pal["dim"], anchor="mm")
            return
        if len(sensors) <= 4 and not wide:
            # ≤4 个：全部列出（chips）
            cw = inner.w / len(sensors)
            for i, sen in enumerate(sensors[:4]):
                x = inner.x + i * cw
                tval = sen.get("celsius")
                col = pct_color(pal, (tval or 0) * 1.2)
                c.rect(x + 3 * s, inner.y + inner.h * 0.2, cw - 6 * s,
                       inner.h * 0.5, blend(pal["bg"], pal["dim"], 0.16),
                       radius=max(4, int(14 * s)))
                c.text(x + cw / 2, inner.y + inner.h * 0.33,
                       str(sen.get("label", ""))[:10], max(11, int(14 * s)),
                       pal["dim"], anchor="mm")
                c.text(x + cw / 2, inner.y + inner.h * 0.62,
                       "%.1f℃" % tval if tval is not None else "--",
                       max(14, int(20 * s)), col, anchor="mm")
            return
        # >4 个或拉通：最高环 + 统计
        vals = [x.get("celsius", 0) for x in sensors]
        hi = max(vals); lo = min(vals)
        med = statistics.median(vals)
        avg = sum(vals) / len(vals)
        hi_sen = max(sensors, key=lambda x: x.get("celsius", 0))
        ring_pct = min(100.0, hi)          # 按 100℃ 满刻度
        rs = min(inner.h * 0.48, inner.w * 0.24)
        lw = max(6, int(rs * 0.16))
        self.ring_gauge(pal, inner.x + rs / 2 + 4 * s,
                        inner.y + inner.h * 0.42,
                        r=rs / 2, lw=lw, pct=ring_pct,
                        val="%.0f℃" % hi, val_fs=int(rs * 0.30), unit="最高")
        tx = inner.x + rs + 20 * s
        c.text(tx, inner.y + inner.h * 0.32,
               "%s（%s）" % (str(hi_sen.get("label", ""))[:12],
                             str(hi_sen.get("chip", ""))[:10]),
               max(12, int(15 * s)), pal["dim"])
        items = [("最低", "%.1f℃" % lo, pal["down"] if pal.get("down") else pal["accent"],
                  str(min(sensors, key=lambda x: x.get("celsius", 0)).get("label", ""))[:8]),
                 ("平均", "%.1f℃" % avg, pal["text"], ""),
                 ("中位", "%.1f℃" % med, pal["text"], ""),
                 ("最高", "%.1f℃" % hi, pal["warn"], str(hi_sen.get("label", ""))[:8])]
        if wide:
            self.stat4(pal, Rect(tx + inner.w * 0.24, inner.y + 4 * s,
                                 inner.w - inner.w * 0.24, inner.h - 8 * s),
                       items, fs=max(14, int(18 * s)))
        else:
            self.stat4(pal, Rect(inner.x, inner.y + inner.h - 56 * s,
                                 inner.w, 56 * s), items, fs=max(12, int(15 * s)))

    def disk_grid(self, pal, rc, disks):
        n = len(disks)
        inner = self.card_frame(pal, rc, "存储",
                                ("共 %d 卷 · 85%% 警戒" % n)
                                + (" · 第 12 圈为全部卷合计" if n > 12 else ""))
        s = self.s
        c = self.c
        if not disks:
            c.text(inner.x + inner.w / 2, inner.y + inner.h / 2, "--",
                   24 * s, pal["dim"], anchor="mm")
            return
        cols = 3 if rc.w < rc.h * 1.35 else 4
        shown = disks
        if n > 12:
            shown = sorted(disks, key=lambda d: -d.get("usage", 0))[:11]
            tot = sum(d.get("total", 0) for d in disks)
            used = sum(d.get("used", 0) for d in disks)
            shown = shown + [{"mount": "total", "usage": round(used / tot * 100, 1),
                              "free": tot - used}]
        rows = (len(shown) + cols - 1) // cols
        cw = inner.w / cols
        ch = inner.h / rows
        rs = min(cw * 0.40, ch * 0.74)
        for i, d in enumerate(shown):
            gx = inner.x + (i % cols) * cw
            gy = inner.y + (i // cols) * ch
            name = short_vol_name(d.get("mount", ""))
            pct = d.get("usage", 0)
            free_tb = d.get("free", 0) / 2 ** 40 if d.get("free") else \
                (d.get("total", 0) - d.get("used", 0)) / 2 ** 40
            free_s = "%.1fT" % free_tb if free_tb >= 1 else "%.0fG" % (free_tb * 1024)
            self.ring_gauge(pal, gx + rs / 2 + 6 * s, gy + ch / 2,
                            r=rs / 2, lw=max(5, int(rs * 0.16)), pct=pct,
                            val="%.0f" % pct, val_fs=int(rs * 0.34), unit="%",
                            tick85=True)
            tx = gx + rs + 12 * s
            c.text(tx, gy + ch / 2 - 6 * s, name, max(12, int(16 * s)),
                   pal["text"] if name != "total" else pal["accent"])
            c.text(tx, gy + ch / 2 + 12 * s, "剩 %s" % free_s,
                   max(11, int(14 * s)), pal["dim"])

    # ---- 用量模组拼卡页 ----
    def plan_pair(self, pal, payload_a, payload_b, filler_photo=None):
        W, H, s = self.W, self.H, self.s
        pad, gap = 18 * s, 10 * s
        top = 100 * s
        avail = H - top - 60 * s
        cw = (W - pad * 2 - gap) / 2
        self.plan_cell(pal, Rect(pad, top, cw, avail), payload_a)
        if payload_b is None and filler_photo:
            self.album_half(pal, Rect(pad + cw + gap, top, cw, avail),
                            filler_photo)
        elif payload_b is not None:
            self.plan_cell(pal, Rect(pad + cw + gap, top, cw, avail), payload_b)

    def plan_cell(self, pal, rc, payload):
        inner = self.card_frame(pal, rc, str(payload.get("title", ""))[:26],
                                str(payload.get("subtitle", ""))[-18:])
        s = self.s
        c = self.c
        wins = payload.get("windows") or []
        if payload.get("error"):
            c.text(inner.x + inner.w / 2, inner.y + inner.h / 2,
                   "ERROR: %s" % payload["error"][:24], 20 * s,
                   pal["danger"], anchor="mm")
            return
        if not wins:
            # 旧 schema 兜底：渲染 lines/bars（截断）
            self.page_ext(payload, pal)
            return
        card_n = min(2, len(wins))
        wh = (inner.h - (len(wins) - card_n) * 18 * s) / card_n - 6 * s
        y = inner.y
        for i, w in enumerate(wins[:2]):
            self.window_row(pal, Rect(inner.x, y, inner.w, wh), w)
            y += wh + 6 * s
        # 其余窗口 + extra → 一行摘要
        extras = []
        for w in wins[2:]:
            extras.append("%s %.0f%% 重置 %s"
                          % (w.get("label", ""), w.get("pct", 0),
                             fmt_countdown(w.get("remain_s"))))
        for e in (payload.get("extra") or [])[:2]:
            extras.append(str(e)[:40])
        if extras:
            c.text(inner.x, inner.y + inner.h - 2 * s,
                   (" · ".join(extras))[:52], max(11, int(14 * s)),
                   pal["dim"], anchor="lb")

    def window_row(self, pal, rc, w):
        s = self.s
        c = self.c
        c.rect(rc.x, rc.y, rc.w, rc.h,
               blend(pal["bg"], pal["dim"], 0.16), radius=max(4, int(8 * s)))
        pct = float(w.get("pct") or 0)
        color = pct_color(pal, pct)
        rs = min(rc.h * 0.62, rc.w * 0.16)
        lw = max(5, int(rs * 0.16))
        self.ring_gauge(pal, rc.x + rs / 2 + 10 * s, rc.y + rc.h / 2,
                        r=rs / 2, lw=lw, pct=pct, val="%.0f" % pct,
                        val_fs=int(rs * 0.36), unit="%")
        tx = rc.x + rs + 20 * s
        lf = max(15, int(21 * s))
        c.text(tx, rc.y + rc.h * 0.16, str(w.get("label", ""))[:16],
               lf, pal["text"], anchor="la")
        c.text(tx, rc.y + rc.h * 0.52, "重置 %s 后（%s）"
               % (fmt_countdown(w.get("remain_s")),
                  str(w.get("reset_at", ""))[:10]),
               max(12, int(15 * s)), pal["dim"], anchor="la")
        # pace 徽章
        span = float(w.get("span_s") or 0)
        remain = float(w.get("remain_s") or 0)
        pace_txt, pace_col = "", blend(pal["bg"], pal["dim"], 0.4)
        if span > 0 and span > remain:
            elapsed_pct = (span - remain) / span * 100
            ratio = pct / max(1.0, elapsed_pct)
            if ratio > 1.15:
                pace_txt, pace_col = "消耗偏快", pal["warn"]
            elif ratio >= 0.85:
                pace_txt, pace_col = "节奏正常", pal["down"] if pal.get("down") else pal["accent"]
            else:
                pace_txt, pace_col = "平缓", pal["dim"]
        if pace_txt:
            c.rect(tx, rc.y + rc.h * 0.70, self.c.text_w(pace_txt, max(11, int(13 * s))) + 16 * s,
                   max(16, int(20 * s)), blend(pal["bg"], pal["dim"], 0.16),
                   radius=max(8, int(10 * s)))
            c.text(tx + 8 * s, rc.y + rc.h * 0.70 + max(8, int(10 * s)),
                   pace_txt, max(11, int(13 * s)), pace_col, anchor="la")
        used, total = w.get("used"), w.get("total")
        if used is not None and total:
            c.text(rc.x + rc.w - 8 * s, rc.y + rc.h - 6 * s,
                   "已用 %s / %s %s" % (used, total, w.get("unit", "")),
                   max(11, int(13 * s)), pal["dim"], anchor="rb")

    # ---- 相册 ----
    def album_full(self, pal, photo_img):
        c = self.c
        if photo_img is None:
            c.rect(0, 0, self.W, self.H, blend(pal["bg"], pal["dim"], 0.2))
            c.text(self.W / 2, self.H / 2, "NO PHOTO", 30 * self.s,
                   pal["dim"], anchor="mm")
            return
        c.image_paste(photo_img)

    def album_half(self, pal, rc, photo_img):
        c = self.c
        if photo_img is None:
            c.rect(rc.x, rc.y, rc.w, rc.h, blend(pal["bg"], pal["dim"], 0.2))
            return
        from PIL import Image as _PILImage
        fitted = photo_img.resize((int(rc.w), int(rc.h)))
        c.img.paste(fitted, (int(rc.x), int(rc.y)))
        c.rect(rc.x, rc.y, rc.w, rc.h, (0, 0, 0), outline=blend(
            pal["bg"], pal["dim"], 0.3))

    # ---- 旧版模组页（无 windows schema 的扩展模组 / 日历 / 天气） ----
    def page_calendar(self, cal, pal, ascii_mode=False):
        s = self.s
        c = self.c
        W = self.W
        lx = 36 * s
        c.text(lx, 120 * s, "%04d-%02d" % (cal["year"], cal["month"]), 64 * s,
               pal["text"])
        c.text(lx, 220 * s, "%02d" % cal["day"], 150 * s, pal["accent"])
        c.text(lx, 420 * s, cal.get("weekday", ""), 44 * s, pal["dim"])
        gx = W * 0.44
        gw = W - gx - 36 * s
        cell = gw / 7.0
        gy = 130 * s
        header = WEEKDAY_EN if ascii_mode else WEEKDAY_ZH_SHORT
        for i, wd in enumerate(header):
            c.text(gx + cell * i + cell / 2, gy, wd, 24 * s, pal["dim"], anchor="ma")
        gy += 44 * s
        for row in cal.get("weeks") or []:
            for i, cellitem in enumerate(row):
                if not cellitem:
                    continue
                cx = gx + cell * i + cell / 2
                cy = gy + 40 * s
                if cellitem.get("today"):
                    dx, dy = c.ink_center_offset(str(cellitem["d"]), 30 * s)
                    c.ellipse(cx - 26 * s + dx, cy - 26 * s + dy, 52 * s, 52 * s,
                              pal["accent"])
                    c.text(cx, cy, str(cellitem["d"]), 30 * s, pal["bg"],
                           anchor="mm")
                else:
                    c.text(cx, cy, str(cellitem["d"]), 30 * s, pal["text"],
                           anchor="mm")
            gy += 66 * s

    def page_weather(self, w, pal, ascii_mode=False):
        if str(w.get("provider")) == "open-meteo" or \
                (not w.get("hourly") and w.get("current") is not None):
            self.page_weather_openmeteo(w, pal, ascii_mode)
        else:
            self.page_weather_qweather(w, pal)

    def page_weather_qweather(self, w, pal):
        s = self.s
        c = self.c
        W = self.W
        lx = 36 * s
        c.text(lx, 110 * s, str(w.get("city", ""))[:12], 44 * s, pal["text"])
        if w.get("error"):
            c.text(lx, 180 * s, "ERROR: %s" % w["error"][:30], 24 * s,
                   pal["danger"])
            return
        hourly = w.get("hourly") or []
        if hourly:
            cur = hourly[0]
            c.text(lx, 190 * s, "NOW %s" % cur.get("time", ""), 22 * s,
                   pal["dim"])
            c.text(lx, 230 * s, "%d" % cur.get("temp", 0), 150 * s,
                   pal["accent"])
            c.text(lx, 410 * s, str(cur.get("text", ""))[:8], 36 * s,
                   pal["text"])
            extra = []
            if cur.get("humidity") is not None:
                extra.append("湿度 %d%%" % cur["humidity"])
            if cur.get("pop"):
                extra.append("降水 %d%%" % cur["pop"])
            c.text(lx, 470 * s, "  ".join(extra)[:24], 22 * s, pal["dim"])
        rx = W * 0.55
        c.text(rx, 190 * s, "逐小时预报" if not isinstance(self.c, AsciiCanvas)
               else "HOURLY", 24 * s, pal["dim"])
        y = 236 * s
        for h in hourly[1:6]:
            c.text(rx, y, h.get("time", ""), 24 * s, pal["dim"])
            c.text(rx + 110 * s, y, str(h.get("text", ""))[:4], 24 * s,
                   pal["text"])
            c.text(W - lx, y, "%d°" % h.get("temp", 0), 26 * s, pal["text"],
                   anchor="rt")
            y += 46 * s
        iy = max(520 * s, y + 20 * s)
        c.text(lx, iy, "生活指数", 24 * s, pal["dim"])
        iy += 40 * s
        for idx in (w.get("indices") or [])[:3]:
            allergy = str(idx.get("type")) == "7"
            c.text(lx, iy, str(idx.get("name", ""))[:10], 24 * s, pal["dim"])
            col = pal["accent"] if allergy else pal["text"]
            c.text(W - lx, iy, str(idx.get("category", ""))[:6], 30 * s, col,
                   anchor="rt")
            if allergy and idx.get("text"):
                c.text(lx, iy + 36 * s, idx["text"][:40], 19 * s, pal["dim"])
                iy += 30 * s
            iy += 52 * s

    def page_weather_openmeteo(self, w, pal, ascii_mode=False):
        s = self.s
        c = self.c
        W = self.W
        lx = 36 * s
        c.text(lx, 110 * s, str(w.get("city", ""))[:12], 44 * s, pal["text"])
        if w.get("error"):
            c.text(lx, 180 * s, "ERROR: %s" % w["error"][:30], 24 * s,
                   pal["danger"])
            return
        cur = w.get("current") or {}
        temp = cur.get("temp")
        code = cur.get("code")
        text = WMO_EN.get(code, "--") if ascii_mode else WMO_TEXT.get(code, "--")
        c.text(lx, 190 * s, "NOW", 22 * s, pal["dim"])
        c.text(lx, 230 * s, "%d" % round(temp) if temp is not None else "--",
               150 * s, pal["accent"])
        c.text(lx, 410 * s, str(text)[:8], 36 * s, pal["text"])
        c.text(lx, 470 * s, "OPEN-METEO", 22 * s, pal["dim"])
        rx = W * 0.55
        c.text(rx, 190 * s, "DAILY" if ascii_mode else "未来几日",
               24 * s, pal["dim"])
        y = 236 * s
        for d in (w.get("daily") or [])[:5]:
            try:
                wd = datetime.date.fromisoformat(
                    str(d.get("date", ""))[:10]).weekday()
                label = WEEKDAY_EN[wd] if ascii_mode else WEEKDAY_ZH_SHORT[wd]
            except ValueError:
                label = str(d.get("date", ""))[:10]
            dtext = WMO_EN.get(d.get("code"), "--") if ascii_mode \
                else WMO_TEXT.get(d.get("code"), "--")
            c.text(rx, y, label, 24 * s, pal["dim"])
            c.text(rx + 130 * s, y, str(dtext)[:6], 24 * s, pal["text"])
            c.text(W - lx, y, "%d°/%d°" % (round(d.get("max") or 0),
                                           round(d.get("min") or 0)),
                   24 * s, pal["text"], anchor="rt")
            y += 46 * s

    def page_ext(self, payload, pal):
        """旧 schema 扩展模组：title/subtitle/lines/bars/text。"""
        s = self.s
        c = self.c
        W = self.W
        lx = 36 * s
        track = blend(pal["bg"], pal["dim"], 0.35)
        if payload.get("error"):
            c.text(lx, 120 * s, str(payload.get("title", "模组"))[:20], 44 * s,
                   pal["text"])
            c.text(lx, 200 * s, "ERROR: %s" % payload["error"], 26 * s,
                   pal["danger"])
            return
        c.text(lx, 110 * s, str(payload.get("title", ""))[:24], 52 * s,
               pal["text"])
        if payload.get("subtitle"):
            c.text(lx, 190 * s, str(payload["subtitle"])[:40], 24 * s,
                   pal["dim"])
        y = 260 * s
        for item in (payload.get("lines") or [])[:8]:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            c.text(lx, y, str(item[0])[:16], 26 * s, pal["dim"])
            c.text(W - lx, y, str(item[1])[:24], 26 * s, pal["text"],
                   anchor="rt")
            y += 44 * s
        for item in (payload.get("bars") or [])[:4]:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            try:
                pct = max(0, min(100, float(item[1])))
            except (TypeError, ValueError):
                continue
            c.text(lx, y, str(item[0])[:16], 24 * s, pal["dim"])
            col = pal["accent"] if pct < 80 else pal["warn"]
            self.bar(lx + 180 * s, y, W - lx * 2 - 280 * s, 14 * s,
                     pct / 100.0, col, track)
            c.text(W - lx, y, "%d%%" % pct, 24 * s, pal["text"], anchor="rt")
            y += 44 * s
        text = str(payload.get("text") or "")
        if text and y < 700 * s:
            c.text(lx, min(y + 20 * s, 700 * s), text[:44], 22 * s, pal["dim"])

    def bar(self, x, y, w, h, frac, color, track):
        s = self.s
        c = self.c
        c.rect(x, y, w, h, track, radius=h // 2)
        if frac > 0.005:
            c.rect(x, y, max(h, int(w * min(1.0, frac))), h, color, radius=h // 2)


def fetch_json(url, timeout=6):
    req = urllib.request.Request(url, headers={"User-Agent": "fnos-dashboard-fb/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


class Fetcher(threading.Thread):
    """后台配置拉取：渲染主循环只需公开配置中的 fb_rotate / screen_inches。

    不再轮询 /api/status 与 /api/modules —— 页面在 Obscura 内自行按配置刷新，
    Python 侧重复拉全量状态会白白提高系统采集与扩展模组子进程频率。
    """

    def __init__(self, api, interval):
        super().__init__(daemon=True)
        self.api = api
        self.interval = max(1.0, interval)
        self.status = None
        self.modules = {}
        self.config = {}
        self.offline = True

    def run(self):
        while True:
            try:
                data = fetch_json(self.api + "/api/config", timeout=8)
                self.config = data.get("config") or {}
                self.offline = False
            except Exception:
                self.offline = True
            time.sleep(max(2.0, self.interval))


def rotate_bgra(buf, w, h, rotate):
    """画布尺寸 buf(w*h*4) → fb 方向帧。rotate 90/270 时画布为转置尺寸。"""
    if not rotate:
        return bytes(buf)
    px = memoryview(buf).cast("I")
    out = bytearray()
    if rotate == 90:
        for dy in range(w):
            out += px[w - 1 - dy::w].tobytes()
    elif rotate == 180:
        for dy in range(h):
            base = (h - 1 - dy) * w
            out += px[base:base + w][::-1].tobytes()
    else:
        for dy in range(w):
            out += px[dy::w][::-1].tobytes()
    return bytes(out)


def _png_to_bgra_py(png):
    """最小 PNG 解码（8bit RGB/RGBA，filter 0-4）→ BGRA。PIL 缺失时兜底。"""
    import struct, zlib
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    pos, w, h, ctype, idat = 8, 0, 0, None, b""
    while pos < len(png):
        ln, typ = struct.unpack(">I4s", png[pos:pos + 8])
        pos += 8
        data = png[pos:pos + ln]
        pos += ln + 4
        if typ == b"IHDR":
            w, h, depth, ctype = struct.unpack(">IIBB", data[:10])[:4]
            assert depth == 8 and ctype in (2, 6), "PNG %dbpp ct%d 不支持" % (depth, ctype)
        elif typ == b"IDAT":
            idat += data
        elif typ == b"IEND":
            break
    raw = zlib.decompress(idat)
    bpp = 4 if ctype == 6 else 3
    stride = w * bpp
    out = bytearray(w * h * 4)
    prev = bytearray(stride)
    p = 0
    for y in range(h):
        f = raw[p]
        p += 1
        line = bytearray(raw[p:p + stride])
        p += stride
        if f == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 255
        elif f == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 255
        elif f == 3:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 255
        elif f == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                pp = a + b - c
                pa, pb, pc = abs(pp - a), abs(pp - b), abs(pp - c)
                line[i] = (line[i] + (a if (pa <= pb and pa <= pc) else (b if pb <= pc else c))) & 255
        prev = line
        for x in range(w):
            o = (y * w + x) * 4
            i = x * bpp
            out[o] = line[i + 2]
            out[o + 1] = line[i + 1]
            out[o + 2] = line[i]
            out[o + 3] = line[i + 3] if bpp == 4 else 255
    return bytes(out)


def png_to_bgra(png, rotate=0):
    """PNG → BGRA（可选按 fb 方向旋转）。优先用 Pillow 的 C 解码/旋转；
    Pillow 缺失时回退纯 Python 实现（输出字节逐字节一致，已用测试对齐）。"""
    try:
        from PIL import Image
        import io as _io
    except ImportError:
        Image = None
    if Image is not None:
        tr = getattr(Image, "Transpose", Image)
        with Image.open(_io.BytesIO(png)) as im:
            rgba = im.convert("RGBA")
            if rotate == 90:
                rgba = rgba.transpose(tr.ROTATE_90)
            elif rotate == 180:
                rgba = rgba.transpose(tr.ROTATE_180)
            elif rotate == 270:
                rgba = rgba.transpose(tr.ROTATE_270)
            return rgba.tobytes("raw", "BGRA")
    raw = _png_to_bgra_py(png)
    if not rotate:
        return raw
    # 从 PNG 头部重新取画布 w/h（旋转前尺寸）
    w = int.from_bytes(png[16:20], "big")
    h = int.from_bytes(png[20:24], "big")
    return rotate_bgra(raw, w, h, rotate)


OBSCURA_VERSION = "0.2.9"
_ARCH_MAP = {"x86_64": "x86_64", "amd64": "x86_64", "x64": "x86_64",
             "aarch64": "aarch64", "arm64": "aarch64"}


def host_arch():
    """归一化当前 CPU 架构：x86_64 / aarch64；其他返回原值。"""
    import platform
    m = (platform.machine() or "").lower()
    return _ARCH_MAP.get(m, m or "unknown")


def app_root_dir():
    """app/ 目录（TRIM_APPDEST 安装后为应用根目录）。"""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def bundled_obscura_meta():
    path = os.path.join(app_root_dir(), "obscura", "build.json")
    with open(path, "r", encoding="utf-8") as f:
        meta = json.load(f)
    if not isinstance(meta, dict):
        raise RuntimeError("渲染内核元数据无效：%s" % path)
    return meta


def font_dirs(var_dir=None):
    """传给 obscura serve 的字体目录（含随包 CJK 字体与系统字体兜底）。"""
    cands = []
    if var_dir:
        cands.append(os.path.join(var_dir, "obscura", "fonts"))
    bundled = os.path.join(app_root_dir(), "fonts")
    if os.path.isdir(bundled):
        cands.append(bundled)
    env_dir = os.environ.get("FB_FONT_DIR", "")
    if env_dir:
        cands.extend([p for p in env_dir.split(os.pathsep) if p])
    cands += ["/usr/share/fonts", "/usr/local/share/fonts",
              os.path.expanduser("~/.local/share/fonts"),
              os.path.expanduser("~/.fonts")]
    out, seen = [], set()
    for d in cands:
        d = os.path.abspath(d)
        if d not in seen and os.path.isdir(d):
            seen.add(d)
            out.append(d)
    return out


def _file_sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def ensure_obscura(var_dir, progress=None):
    """校验并解包 FPK 内置的 Obscura 渲染内核到 var/obscura/，返回可执行路径。

    归档位于 app/obscura/<arch>.tar.gz，build.json 记录架构/版本/SHA256；
    不联网、只解包 obscura 与 obscura-worker 两个文件，校验摘要后原子替换。
    """
    import shutil
    import tarfile

    var_dir = var_dir or "/tmp"
    meta = bundled_obscura_meta()
    arch = host_arch()
    if meta.get("arch") != arch:
        raise RuntimeError("安装包内置渲染内核架构 %s 与当前设备 %s 不匹配，"
                           "请安装对应架构的安装包"
                           % (meta.get("arch") or "?", arch))
    dest_dir = os.path.join(var_dir, "obscura")
    binp = os.path.join(dest_dir, "obscura")
    worker = os.path.join(dest_dir, "obscura-worker")
    marker = os.path.join(dest_dir, ".ready.json")
    sha = str(meta.get("sha256") or "")
    try:
        with open(marker, "r", encoding="utf-8") as f:
            done = json.load(f)
        if (done.get("sha256") == sha and os.path.isfile(binp)
                and os.access(binp, os.X_OK) and os.path.isfile(worker)):
            if progress:
                progress("browser-ready", 100)
            return binp
    except (OSError, ValueError):
        pass

    archive = os.path.join(app_root_dir(), "obscura", str(meta.get("archive") or ""))
    if not os.path.isfile(archive):
        raise RuntimeError("安装包缺少渲染内核归档：%s" % archive)
    if progress:
        progress("extract", 0)
    actual = _file_sha256(archive)
    if not sha or actual != sha:
        raise RuntimeError("渲染内核归档摘要不匹配（期望 %s，实际 %s）"
                           % (sha[:16], actual[:16]))

    tmp_dir = "%s.tmp.%d" % (dest_dir, os.getpid())
    shutil.rmtree(tmp_dir, ignore_errors=True)
    os.makedirs(tmp_dir, exist_ok=False)
    try:
        found = set()
        with tarfile.open(archive, "r:gz") as tf:
            for m in tf.getmembers():
                name = m.name.lstrip("./")
                if name not in ("obscura", "obscura-worker") or not m.isfile():
                    continue
                target = os.path.join(tmp_dir, name)
                with open(target, "wb") as out_f:
                    src = tf.extractfile(m)
                    if src is None:
                        continue
                    shutil.copyfileobj(src, out_f, 1024 * 1024)
                os.chmod(target, 0o755)
                found.add(name)
        if found != {"obscura", "obscura-worker"}:
            raise RuntimeError("渲染内核归档不完整（缺少可执行文件）")
        with open(os.path.join(tmp_dir, ".ready.json"), "w", encoding="utf-8") as f:
            json.dump({"version": meta.get("version") or OBSCURA_VERSION,
                       "arch": arch, "sha256": sha}, f)
        old_dir = dest_dir + ".old.%d" % os.getpid()
        shutil.rmtree(old_dir, ignore_errors=True)
        if os.path.isdir(dest_dir):
            os.replace(dest_dir, old_dir)
        try:
            os.replace(tmp_dir, dest_dir)
        except OSError:
            if os.path.isdir(old_dir) and not os.path.isdir(dest_dir):
                os.replace(old_dir, dest_dir)
            raise
        shutil.rmtree(old_dir, ignore_errors=True)
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    if progress:
        progress("browser-ready", 100)
    print("[fb] 渲染内核就绪：%s (v%s, %s)" % (binp, meta.get("version"), arch),
          flush=True)
    return binp


class ObscuraDriver:
    """Obscura（Rust+V8）内置无头浏览器驱动：启动 `obscura serve`（CDP），
    通过浏览器级 WebSocket 建 target 会话，兼容现有 CDP 截图流程。"""

    @staticmethod
    def _system_tz_name():
        """推导系统 IANA 时区名，供 V8/ICU 使用——TZ 缺失或不可解析时 V8 会
        回退 UTC，导致页面时钟与系统时间不一致。
        优先级：TRIM_SYS_TIMEZONE（fnOS 宿主注入）→ /etc/localtime 软链
        → /etc/timezone。"""
        name = (os.environ.get("TRIM_SYS_TIMEZONE") or "").strip()
        if name and "\n" not in name:
            return name
        try:
            target = os.path.realpath("/etc/localtime")
            i = target.find("/zoneinfo/")
            if i >= 0:
                return target[i + len("/zoneinfo/"):].strip("/")
        except OSError:
            pass
        try:
            with open("/etc/timezone", "r", encoding="utf-8") as f:
                name = f.read().strip()
            if name:
                return name
        except OSError:
            pass
        return ""

    def __init__(self, obscura_bin, url, w, h, log_path, var_dir=None):
        import subprocess
        self.transport = "ws"
        self._ws_sock = None
        self._errf = None
        self.p = None
        self.buf = b""
        self.mid = 0
        self.session = None
        self.ws = None
        self._pending_events = []
        self._var_dir = var_dir or os.environ.get("TRIM_PKGVAR", "")
        self._ready_file = os.path.join(self._var_dir or "/tmp", "obscura.ready.json")
        try:
            os.unlink(self._ready_file)
        except OSError:
            pass
        argv = [obscura_bin, "serve", "--port", "0", "--host", "127.0.0.1",
                "--ready-file", self._ready_file, "--allow-private-network",
                "--quiet"]
        for d in font_dirs(self._var_dir):
            argv += ["--font-dir", d]
        try:
            self._errf = open(log_path, "wb")
            # 显式为渲染内核指定系统时区：宿主环境可能缺失或给出错误 TZ，
            # V8/ICU 拿不到可识别 TZ 时会回退 UTC，导致页面时钟与系统不一致。
            env = dict(os.environ)
            tz = self._system_tz_name()
            if tz:
                env["TZ"] = tz
            self.p = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                      stdout=self._errf, stderr=subprocess.STDOUT,
                                      start_new_session=True, env=env)
            try:
                import dash_proc
                dash_proc.write_group_meta(self._var_dir, "obscura", self.p.pid)
            except Exception:
                pass
            self._ws_connect()
            r = self.wait_response(self.cmd("Target.createTarget",
                                            {"url": "about:blank"}), 20)
            tid = (r.get("result") or {}).get("targetId")
            if not tid:
                raise RuntimeError("Obscura 创建页面 target 失败：%r" % (r,))
            r = self.wait_response(self.cmd("Target.attachToTarget",
                                            {"targetId": tid, "flatten": True}), 20)
            self.session = (r.get("result") or {}).get("sessionId")
            if not self.session:
                raise RuntimeError("Obscura 附加页面会话失败：%r" % (r,))
            self.cmd("Page.enable", session=self.session)
            self.resize(w, h)
            self.navigate(url)
        except BaseException:
            self.close()
            raise

    def _ws_connect(self):
        deadline = time.time() + 20
        info = None
        while time.time() < deadline:
            if self.p is not None and self.p.poll() is not None:
                raise RuntimeError("Obscura 进程提前退出（exit %s）" % self.p.returncode)
            try:
                with open(self._ready_file, "r", encoding="utf-8") as f:
                    info = json.load(f)
                if isinstance(info, dict) and info.get("port"):
                    break
            except (OSError, ValueError):
                pass
            info = None
            time.sleep(0.1)
        if not info:
            raise RuntimeError("未等到 Obscura 就绪（%s）" % self._ready_file)
        url = "ws://%s:%s%s" % (info.get("host") or "127.0.0.1", info["port"],
                                info.get("websocket_path") or "/devtools/browser")
        self._ws_open(url)
        print("[fb] Obscura CDP 连接：%s" % url, flush=True)

    def _ws_open(self, url):
        import socket
        u = url.replace("ws://", "")
        hostport, _, path = u.partition("/")
        host, _, port = hostport.partition(":")
        port = int(port or 80)
        self._ws_sock = socket.create_connection((host, port), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        req = ("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n") % ("/" + path, hostport, key)
        self._ws_sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            try:
                chunk = self._ws_sock.recv(4096)
            except OSError as e:
                raise ConnectionError("websocket 握手被关闭 (%s)" % e) from e
            if not chunk:
                raise ConnectionError("websocket 握手被关闭")
            resp += chunk
        assert b"101" in resp.split(b"\r\n")[0], resp[:200]
        self._ws_buf = b""

    def _ws_send(self, msg):
        data = json.dumps(msg, separators=(",", ":")).encode()
        mask = os.urandom(4)
        hdr = b""
        ln = len(data)
        if ln < 126:
            hdr = struct.pack(">BB", 0x81, 0x80 | ln)
        elif ln < 65536:
            hdr = struct.pack(">BBH", 0x81, 0x80 | 126, ln)
        else:
            hdr = struct.pack(">BBQ", 0x81, 0x80 | 127, ln)
        self._ws_sock.sendall(hdr + mask + bytes(
            b ^ mask[i % 4] for i, b in enumerate(data)))

    def _ws_read(self, n=65536):
        try:
            return self._ws_sock.recv(n)
        except (socket.timeout, TimeoutError):
            raise
        except OSError as e:
            raise ConnectionError("CDP websocket EOF (%s)" % e) from e

    def _ws_recv_msg(self):
        """读取一条完整文本消息；EOF/关闭帧立即抛 ConnectionError，不空转。

        支持服务端分片（FIN=0 续帧）与仅服务端未掩码帧（若带掩码则解掩码）。
        """
        frag = bytearray()
        frag_op = None
        while True:
            while len(self._ws_buf) < 2:
                chunk = self._ws_read()
                if not chunk:
                    raise ConnectionError("CDP websocket EOF")
                self._ws_buf += chunk
            b0, b1 = self._ws_buf[0], self._ws_buf[1]
            fin = bool(b0 & 0x80)
            op = b0 & 0x0F
            masked = bool(b1 & 0x80)
            ln = b1 & 0x7F
            off = 2
            if ln == 126:
                while len(self._ws_buf) < 4:
                    chunk = self._ws_read()
                    if not chunk:
                        raise ConnectionError("CDP websocket EOF")
                    self._ws_buf += chunk
                ln = struct.unpack(">H", self._ws_buf[2:4])[0]
                off = 4
            elif ln == 127:
                while len(self._ws_buf) < 10:
                    chunk = self._ws_read()
                    if not chunk:
                        raise ConnectionError("CDP websocket EOF")
                    self._ws_buf += chunk
                ln = struct.unpack(">Q", self._ws_buf[2:10])[0]
                off = 10
            if masked:
                off += 4
            need = off + ln
            while len(self._ws_buf) < need:
                chunk = self._ws_read()
                if not chunk:
                    raise ConnectionError("CDP websocket EOF")
                self._ws_buf += chunk
            if masked:
                mkey = self._ws_buf[off - 4:off]
                raw = self._ws_buf[off:need]
                payload = bytes(b ^ mkey[i % 4] for i, b in enumerate(raw))
            else:
                payload = self._ws_buf[off:need]
            self._ws_buf = self._ws_buf[need:]
            if op == 8:                 # close
                raise ConnectionError("CDP websocket closed by peer")
            if op == 9:                 # ping → pong
                self._ws_sock.sendall(struct.pack(">BB", 0x8A, len(payload)) + payload)
                continue
            if op == 10:                # pong
                continue
            if op in (1, 2):
                frag = bytearray(payload)
                frag_op = op
            elif op == 0:
                frag.extend(payload)
            else:
                continue
            if fin:
                if frag_op == 1:
                    return json.loads(bytes(frag).decode("utf-8", "replace"))
                frag = bytearray()
                frag_op = None

    def cmd(self, method, params=None, session=None):
        self.mid += 1
        msg = {"id": self.mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self._send(msg)
        return self.mid

    def _send(self, msg):
        if self.transport == "ws":
            self._ws_send(msg)
        else:
            os.write(self.a_w, json.dumps(msg, separators=(",", ":")).encode() + b"\x00")

    def read_msg(self):
        if self.transport == "ws":
            return self._ws_recv_msg()
        while b"\x00" not in self.buf:
            chunk = os.read(self.b_r, 65536)
            if not chunk:
                raise RuntimeError("browser pipe closed")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\x00", 1)
        return json.loads(line.decode("utf-8", "replace"))

    def wait_response(self, mid, timeout=15):
        return self._wait(lambda m: m.get("id") == mid, timeout)

    def wait_event(self, method, timeout=15):
        for i, ev in enumerate(self._pending_events):
            if ev.get("method") == method:
                return self._pending_events.pop(i)
        return self._wait(lambda m: m.get("method") == method, timeout)

    def _wait(self, pred, timeout):
        """按剩余超时等待匹配消息；EOF 与 CDP 错误响应立即上抛。"""
        deadline = time.time() + max(0.0, timeout)
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise RuntimeError("CDP 等待超时")
            if self.transport == "ws" and self._ws_sock is not None:
                try:
                    self._ws_sock.settimeout(remaining)
                except OSError:
                    pass
            try:
                m = self.read_msg()
            except (socket.timeout, TimeoutError):
                raise RuntimeError("CDP 等待超时")
            if "id" in m and "error" in m and "method" not in m:
                # 同 id 的错误响应也要交回调用方确认；其余错误直接抛
                if not pred(m):
                    raise RuntimeError("CDP 错误：%s" % (m.get("error") or ""))
            if pred(m):
                return m
            if "method" in m:
                if len(self._pending_events) >= 64:
                    self._pending_events.pop(0)
                self._pending_events.append(m)

    def navigate(self, url):
        mid = self.cmd("Page.navigate", {"url": url}, session=self.session)
        deadline = time.time() + 20
        resp = self._wait(lambda m: m.get("id") == mid, max(0.1, deadline - time.time()))
        if "error" in resp:
            raise RuntimeError("Page.navigate 失败：%s" % (resp.get("error") or ""))
        res = resp.get("result") or {}
        if res.get("errorText"):
            raise RuntimeError(res["errorText"])
        try:
            self.wait_event("Page.loadEventFired", max(0.5, deadline - time.time()))
        except Exception:
            pass
        time.sleep(0.4)

    def wait_ready(self, timeout=20):
        """先发查询、后读匹配响应。空闲通道也能收到第一条查询；
        单次响应可占满剩余时间（支持慢响应）；EOF/错误响应立即传播，
        超时只在总截止时间到达后报出。"""
        deadline = time.time() + timeout
        expr = "window.__fbReady ? (window.__fbReady()?1:0) : 0"
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise RuntimeError("页面就绪超时")
            mid = self.cmd("Runtime.evaluate",
                           {"expression": expr, "returnByValue": True},
                           session=self.session)
            try:
                m = self._wait(lambda m: m.get("id") == mid,
                               max(0.05, deadline - time.time()))
            except RuntimeError as e:
                if "超时" in str(e):
                    raise RuntimeError("页面就绪超时")
                raise
            if "error" in m:
                raise RuntimeError("Runtime.evaluate 失败：%s" % (m.get("error") or ""))
            v = m.get("result", {}).get("result", {}).get("value")
            if v == 1:
                return True
            time.sleep(min(0.3, max(0.0, deadline - time.time())))

    def resize(self, w, h):
        self.cmd("Emulation.setDeviceMetricsOverride",
                 {"width": w, "height": h, "deviceScaleFactor": 1, "mobile": False},
                 session=self.session)
        time.sleep(0.25)

    def screenshot(self):
        mid = self.cmd("Page.captureScreenshot", {"format": "png"}, session=self.session)
        r = self.wait_response(mid, 15)
        if "error" in r:
            raise RuntimeError("截屏失败：%s" % (r.get("error") or ""))
        return base64.b64decode(r["result"]["data"])

    def close(self):
        """关闭 ws / 日志，并回收整个浏览器进程组（含渲染/GPU 子进程）。"""
        try:
            if self._ws_sock is not None:
                self._ws_sock.close()
        except Exception:
            pass
        self._ws_sock = None
        if self.p is not None:
            pid = self.p.pid
            try:
                pgid = os.getpgid(pid)
                if pgid == pid and pgid != os.getpgid(0):
                    os.killpg(pgid, signal.SIGTERM)
                else:
                    self.p.terminate()
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    self.p.terminate()
                except Exception:
                    pass
            try:
                self.p.wait(timeout=3)
            except Exception:
                try:
                    pgid = os.getpgid(pid)
                    if pgid == pid and pgid != os.getpgid(0):
                        os.killpg(pgid, signal.SIGKILL)
                    else:
                        self.p.kill()
                except Exception:
                    pass
                try:
                    self.p.wait(timeout=1)
                except Exception:
                    pass
        try:
            if self._errf is not None:
                self._errf.close()
        except Exception:
            pass
        self._errf = None
        if self._var_dir:
            try:
                import dash_proc
                dash_proc.clear_group_meta(self._var_dir, "obscura")
            except Exception:
                pass
        try:
            os.unlink(self._ready_file)
        except OSError:
            pass


def render_loop(fb, driver, fetcher, W, H, var_dir=None):
    rotate = 0
    canvas_w, canvas_h = W, H
    last = None
    first_frame = True
    last_stream_ts = 0.0
    pid = os.getpid()
    while True:
        now = time.time()
        cfg = fetcher.config or {}
        nr = cfg.get("fb_rotate") if cfg.get("fb_rotate") in (0, 90, 180, 270) else 0
        if nr != rotate:
            rotate = nr
            canvas_w, canvas_h = (H, W) if rotate in (90, 270) else (W, H)
            driver.resize(canvas_w, canvas_h)
            time.sleep(0.3)
            last = None
        if driver.p.poll() is not None:
            raise RuntimeError("Obscura 进程退出")
        png = driver.screenshot()
        frame = png_to_bgra(png, rotate=rotate)
        if frame != last:
            fb.blit(frame)
            last = frame
            if first_frame or now - last_stream_ts >= 5.0:
                stage = "first-frame" if first_frame else "streaming"
                first_frame = False
                last_stream_ts = now
                write_boot_state_file(var_dir or "/tmp", {
                    "stage": stage, "pct": 100, "error": "",
                    "pid": pid, "ts": now,
                })
        time.sleep(max(0.2, 1.0 - (time.time() - now)))


def get_photo(photos_dir):
    if not os.path.isdir(photos_dir):
        return None
    try:
        files = sorted(f for f in os.listdir(photos_dir)
                       if f.startswith("current."))
    except OSError:
        return None
    if not files:
        return None
    path = os.path.join(photos_dir, files[0])
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.convert("RGB").copy()
    except Exception as e:
        print("[fb] 相册图片加载失败：%r" % e, flush=True)
        return None


def write_boot_state_file(var_dir, boot_state):
    """启动状态落盘（后端与渲染进程共用；dict 形态）。"""
    try:
        with open(os.path.join(var_dir or "/tmp", "boot_state.json"), "w") as f:
            json.dump(boot_state, f)
    except OSError:
        pass


def write_boot_state(var_dir, stage, pct=0, error=""):
    """便捷入口（kv 形态），供后端主进程写下载进度。"""
    write_boot_state_file(var_dir, {"stage": stage, "pct": pct, "error": error})


class _StopRequested(Exception):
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


def main():
    ap = argparse.ArgumentParser(description="fnOS 状态监视 显示器渲染器")
    ap.add_argument("--fb", default="/dev/fb0")
    ap.add_argument("--api", default="http://127.0.0.1:8199")
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--photos", default="",
                    help="相册图片目录（默认 TRIM_PKGVAR/photos）")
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
    time.sleep(0.5)

    var_dir = os.environ.get("TRIM_PKGVAR", "/tmp")
    renderer_pid = os.getpid()
    _install_stop_handlers()
    write_boot_state_file(var_dir, {
        "stage": "starting", "pct": 0, "error": "",
        "pid": renderer_pid, "ts": time.time(),
    })
    # 启动前清理上次异常退出遗留的渲染内核进程组
    try:
        import dash_proc
        dash_proc.cleanup_group(var_dir, "obscura")
    except Exception:
        pass

    # 内置渲染内核：校验摘要并解包 FPK 里的 Obscura 归档（无网络下载）
    try:
        with dash_proc.instance_lock(var_dir, "obscura-ensure"):
            obscura_bin = ensure_obscura(
                var_dir, progress=lambda st, p: write_boot_state(var_dir, st, p))
    except Exception as e:
        msg = "渲染内核初始化失败：%s" % e
        write_boot_state_file(var_dir, {
            "stage": "unsupported" if "架构" in str(e) else "error",
            "pct": 0, "error": str(e)[:100],
            "pid": renderer_pid, "ts": time.time(),
        })
        print("[fb] %s" % msg, flush=True)
        return

    # 渲染页携带只读能力令牌（相册读取用，不授予管理能力）
    token = ""
    try:
        with open(os.path.join(var_dir, "fb.token"), "r", encoding="ascii") as f:
            token = f.read().strip()
    except OSError:
        pass
    page_url = "%s/fb" % args.api
    if token:
        page_url += "?fb_token=%s" % token

    # HTML 渲染管线（失败自动重试：内核崩溃/启动失败 5 秒后再拉）
    log_path = os.path.join(var_dir, "obscura.log")
    driver = None
    try:
        while True:
            try:
                driver = ObscuraDriver(obscura_bin, page_url, W, H, log_path,
                                       var_dir=var_dir)
                _register_driver(driver)
                driver.wait_ready(30)
                write_boot_state_file(var_dir, {
                    "stage": "ready", "pct": 100, "error": "",
                    "pid": renderer_pid, "ts": time.time(),
                })
                print("[fb] HTML 渲染管线就绪：%s" % obscura_bin, flush=True)
                render_loop(fb, driver, fetcher, W, H, var_dir=var_dir)
            except _StopRequested:
                raise
            except Exception as e:
                print("[fb] Obscura 管线异常：%r" % e, flush=True)
                try:
                    if driver:
                        driver.close()
                except Exception:
                    pass
                driver = None
                _register_driver(None)
                write_boot_state_file(var_dir, {
                    "stage": "error", "pct": 0, "error": str(e)[:100],
                    "pid": renderer_pid, "ts": time.time(),
                })
                # 附带内核自身 stderr 尾部（崩溃原因在里面）
                try:
                    with open(log_path, "rb") as fh:
                        tail = fh.read()[-600:].decode("utf-8", "replace")
                    print("[fb] obscura.log 尾部：%s"
                          % tail.replace("\n", " | ")[-600:], flush=True)
                except OSError:
                    pass
                print("[fb] 5 秒后重试 Obscura 渲染…", flush=True)
                time.sleep(5)
    except _StopRequested:
        print("[fb] 收到停止信号，回收渲染子进程…", flush=True)
    finally:
        try:
            if driver:
                driver.close()
        except Exception:
            pass
        _register_driver(None)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
