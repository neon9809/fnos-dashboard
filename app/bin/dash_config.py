#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fnOS 状态监视 —— 配置层（etc/config.json 读写与白名单校验）。

从 dashboard.py 拆出；主题调色板正本在 web/assets/style.css 的
body[data-theme] 变量（fb_render 与前端 THEMES[].bg 均以 --bg1 锚定）。
"""

import copy
import json
import os
import re
import shutil
import sys
import threading

APP_VERSION = "0.4.0"
MASK = "••••••••"
THEMES = ("midnight", "graphite", "emerald", "solar", "sakura", "light")
CARD_KEYS = ("cpu", "memory", "disk", "diskio", "network", "temperature", "info")
DEFAULT_CARDS = {k: True for k in CARD_KEYS}
MODULE_KEYS = ("calendar", "weather")

# 公开接口（/api/status、/api/config、/api/modules）只下发显示所需字段。
# 凭据（qweather_key / admin_password / ext_modules.*.config）、精确位置
# （weather_location）与和风接口参数一律不出后端，不按字段名正则猜测。
PUBLIC_CFG_KEYS = (
    "theme", "accent", "refresh", "temp_unit", "cards",
    "fb_enabled", "rotate_seconds", "screen_inches", "fb_rotate",
    "modules", "weather_city", "weather_provider", "album_mode",
)

DEFAULT_CONFIG = {
    "theme": "midnight",
    "accent": "",
    "refresh": 2,
    "temp_unit": "C",
    "cards": dict(DEFAULT_CARDS),
    # 显示器（framebuffer）模式
    "fb_enabled": False,
    "rotate_seconds": 15,
    "screen_inches": 0,          # 0=按分辨率自适应；>0 时按 PPI 估算缩放
    "fb_rotate": 0,              # 显示方向：0/90/180/270
    "fb_output_mode": None,      # 已确认的原生 DRM mode 指纹；None=跟随系统 fb
    "modules": {"calendar": True, "weather": False},
    "weather_city": "北京",
    # 和风天气（qweather）配置
    "weather_provider": "open-meteo",   # open-meteo | qweather
    "qweather_host": "devapi.qweather.com",
    "qweather_key": "",
    "weather_location": "",             # "经度,纬度" / LocationID / 城市名（空=用 weather_city）
    "qweather_indices": "7,9",          # 生活指数 type ID（逗号分隔），7=花粉过敏 9=感冒
                                        # 类型表见 https://dev.qweather.com/docs/api/indices/indices-type/
    # 扩展模组（.neon-dash）：id -> {"enabled": bool, "config": {...}}
    "ext_modules": {},
    # 相册模块（显示器轮换）：filler=只补 Plan 拼卡页空半页；
    # page=独立整屏轮换页；both=两者都启用
    "album_mode": "filler",
    # 设置页管理密码（空=未启用，设置页仅限本机/SSH 隧道；
    # 设置后局域网可凭密码换取 X-Admin-Token 访问管理面）
    "admin_password": "",
}


def _clean_fb_output_mode(value):
    if value is None:
        return None
    from fb_kms import valid_descriptor
    if not valid_descriptor(value):
        raise ValueError("显示器原生分辨率描述无效")
    return copy.deepcopy(value)


def to_bool(v):
    """严格布尔转换：字符串 "false"/"0"/"no"/"off" 不得被当作真。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on", "y", "t")
    return False


def public_config(cfg):
    """生成公开显示配置（严格白名单，不含任何凭据或扩展模组配置）。

    直接构造新 dict（不做 JSON 往返），嵌套 dict 仅复制白名单内已知键。
    """
    data = cfg if isinstance(cfg, dict) else {}
    out = {}
    for k in PUBLIC_CFG_KEYS:
        if k not in data:
            continue
        v = data[k]
        if k in ("cards", "modules") and isinstance(v, dict):
            out[k] = {str(kk): to_bool(vv) for kk, vv in v.items()}
        else:
            out[k] = v
    return out


def python_exe():
    """当前 Python 解释器可执行文件路径（带回退）。

    真机实证：cmd/main 以裸 `python3`（经 PATH 解析）拉起应用时，进程内
    sys.executable 可能为空串（argv[0] 无目录且自身解析失败）——此时
    subprocess.run([sys.executable, ...]) 会抛
    PermissionError: [Errno 13] Permission denied: ''，
    所有模组都显示 errno 13。回退顺序：sys.executable → _base_executable →
    PATH 里的 python3 → 常见绝对路径。
    """
    cands = [sys.executable, getattr(sys, "_base_executable", "") or ""]
    try:
        w = shutil.which("python3")
    except Exception:
        w = None
    if w:
        cands.append(w)
    cands += ["/usr/bin/python3", "/usr/local/bin/python3",
              "/var/apps/python312/target/bin/python3"]
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return sys.executable or "python3"


_ID_RE = re.compile(r"[a-z0-9_-]{1,32}")


def _writable_dir(path):
    try:
        os.makedirs(path, exist_ok=True)
        return os.access(path, os.W_OK)
    except OSError:
        return False


def _clip_conf_val(v):
    """扩展模组配置值白名单化：仅保留 bool/数值/短字符串。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v
    return str(v)[:300]


def _clean_ext_map(ext):
    clean = {}
    if not isinstance(ext, dict):
        return clean
    for mid, mc in list(ext.items())[:64]:
        if not isinstance(mid, str) or not _ID_RE.fullmatch(mid):
            continue
        mc = mc if isinstance(mc, dict) else {}
        mconf = mc.get("config") if isinstance(mc.get("config"), dict) else {}
        clean[mid] = {
            "enabled": to_bool(mc.get("enabled")),
            "config": {str(k)[:64]: _clip_conf_val(v)
                       for k, v in list(mconf.items())[:32]},
        }
    return clean


class Config:
    def __init__(self, etc_path, var_dir):
        self.var_dir = var_dir
        self.etc_path = etc_path
        self.path = etc_path if _writable_dir(os.path.dirname(etc_path)) \
            else os.path.join(var_dir, "config.json")
        self.ext_root = os.path.join(var_dir, "modules")
        self._lock = threading.RLock()
        self._version = 0
        self._load_error = ""
        self._public_cache = (None, None)
        self._data = self._sanitize({})
        loaded = self._load()
        if loaded is not None:
            self._data = loaded

    @staticmethod
    def _read_file_ex(path):
        """返回 (status, data)，status ∈ ok / missing / error。"""
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read()
        except FileNotFoundError:
            return "missing", None
        except OSError:
            return "error", None
        try:
            patch = json.loads(raw)
        except ValueError:
            return "error", None
        if not isinstance(patch, dict):
            return "error", None
        return "ok", patch

    def _load(self):
        """从 etc/config.json 读取配置。

        - 文件明确不存在且处于旧版迁移布局（etc 路径可写）时，才读取
          var/config.json 并落盘到 etc；
        - 文件存在但解析失败时保留文件与最近有效配置，返回 None 供调用方
          保留现状并报告错误，绝不把旧 var 配置写回覆盖。
        """
        status, patch = self._read_file_ex(self.path)
        if status == "ok":
            self._load_error = ""
            return self._sanitize(patch)
        if status == "error":
            self._load_error = "配置文件解析失败，已保留最近有效配置：%s" % self.path
            return None
        # status == "missing"
        var_cfg = os.path.normpath(os.path.join(self.var_dir, "config.json"))
        if os.path.normpath(self.path) != var_cfg and \
                os.path.dirname(self.path) == os.path.dirname(self.etc_path) and \
                not os.path.exists(self.path):
            vstatus, legacy = self._read_file_ex(var_cfg)
            if vstatus == "ok":
                data = self._sanitize(legacy)
                try:
                    self._write_disk(data)
                    self._load_error = ""
                except OSError as e:
                    self._load_error = "迁移旧配置写盘失败：%s" % e
                return data
        self._load_error = ""
        return self._sanitize({})

    @property
    def load_error(self):
        with self._lock:
            return self._load_error

    @property
    def load_status(self):
        with self._lock:
            return "error" if self._load_error else "ok"

    def _write_disk(self, data):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = "%s.%d.%d.tmp" % (self.path, os.getpid(), threading.get_ident())
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            raise

    @staticmethod
    def _sanitize(data):
        out = json.loads(json.dumps(DEFAULT_CONFIG))
        if not isinstance(data, dict):
            return out
        for k, v in data.items():
            if k not in ("cards", "modules", "ext_modules"):
                out[k] = v
        cards = data.get("cards")
        if isinstance(cards, dict):
            for k in CARD_KEYS:
                if k in cards:
                    out["cards"][k] = to_bool(cards[k])
        mods = data.get("modules")
        if isinstance(mods, dict):
            for k in MODULE_KEYS:
                if k in mods:
                    out["modules"][k] = to_bool(mods[k])
        out["ext_modules"] = _clean_ext_map(data.get("ext_modules"))

        if out.get("theme") not in THEMES:
            out["theme"] = DEFAULT_CONFIG["theme"]
        accent = out.get("accent") or ""
        if not isinstance(accent, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
            accent = ""
        out["accent"] = accent.lower()
        try:
            out["refresh"] = min(60, max(1, int(out.get("refresh", 2))))
        except (TypeError, ValueError):
            out["refresh"] = 2
        if out.get("temp_unit") not in ("C", "F"):
            out["temp_unit"] = "C"
        out["fb_enabled"] = to_bool(out.get("fb_enabled"))
        try:
            rotate = int(out.get("fb_rotate", 0))
        except (TypeError, ValueError):
            rotate = 0
        out["fb_rotate"] = rotate if rotate in (0, 90, 180, 270) else 0
        try:
            out["rotate_seconds"] = min(300, max(5, int(out.get("rotate_seconds", 15))))
        except (TypeError, ValueError):
            out["rotate_seconds"] = 15
        try:
            out["screen_inches"] = min(200.0, max(0.0, float(out.get("screen_inches", 0))))
        except (TypeError, ValueError):
            out["screen_inches"] = 0.0
        try:
            out["fb_output_mode"] = _clean_fb_output_mode(out.get("fb_output_mode"))
        except ValueError:
            out["fb_output_mode"] = None
        city = str(out.get("weather_city") or "").strip()[:40]
        out["weather_city"] = city or DEFAULT_CONFIG["weather_city"]
        out["weather_provider"] = "qweather" \
            if out.get("weather_provider") == "qweather" else "open-meteo"
        host = str(out.get("qweather_host") or "").strip().lower()
        # 只允许合法 host 字符，防 SSRF
        out["qweather_host"] = host if re.fullmatch(
            r"[a-z0-9.-]{3,100}", host) else DEFAULT_CONFIG["qweather_host"]
        out["qweather_key"] = str(out.get("qweather_key") or "").strip()[:128]
        out["weather_location"] = str(out.get("weather_location") or "").strip()[:64]
        ids = str(out.get("qweather_indices") or "").strip()
        keep = []
        for s in re.split(r"[^0-9]+", ids):
            if s and 0 < int(s) <= 30:
                keep.append(s)
        # 显示屏天气卡最多展示 4 个指数，超出部分截断
        out["qweather_indices"] = ",".join(list(dict.fromkeys(keep))[:4]) or "7,9"
        mode = str(out.get("album_mode") or "filler")
        out["album_mode"] = mode if mode in ("filler", "page", "both") else "filler"
        out["admin_password"] = str(out.get("admin_password") or "")[:64]
        return out

    def get(self):
        with self._lock:
            return copy.deepcopy(self._data)

    def public(self):
        """缓存版公开配置：按配置版本缓存，避免每次请求反复构造 JSON。"""
        with self._lock:
            ver, cached = self._public_cache
            if ver == self._version and cached is not None:
                return cached
            cached = public_config(self._data)
            self._public_cache = (self._version, cached)
            return cached

    @property
    def version(self):
        with self._lock:
            return self._version

    def reload(self):
        """从磁盘重新加载配置（配置向导/手动覆盖后同步内存态）。

        读盘与提交在同一把锁内完成；坏配置不覆盖最近有效配置。
        返回 (prev, cur) 供调用方判断 fb 进程级配置是否变化。
        """
        with self._lock:
            prev = self._data
            data = self._load()
            if data is not None and data != prev:
                self._data = data
                self._version += 1
            return prev, self._data

    def _is_installed(self, mid, installed_ids=None):
        if installed_ids is None:
            return True
        return mid in installed_ids

    def set_ext_enabled(self, mid, enabled, config=None, installed_ids=None):
        """在锁内完成单个扩展模组的启用/停用（可选同时保存该模组配置）。"""
        if not isinstance(mid, str) or not _ID_RE.fullmatch(mid):
            return False, "非法模组 ID"
        with self._lock:
            if not self._is_installed(mid, installed_ids):
                return False, "模组未安装"
            data = copy.deepcopy(self._data)
            ext = data.setdefault("ext_modules", {})
            mc = ext.get(mid) or {"enabled": False, "config": {}}
            mc["enabled"] = to_bool(enabled)
            if isinstance(config, dict):
                merged = dict(mc.get("config") or {})
                for k, v in list(config.items())[:32]:
                    if v == MASK:
                        continue     # 掩码绝不写入/覆盖真值
                    merged[str(k)[:64]] = _clip_conf_val(v)
                mc["config"] = merged
            ext[mid] = mc
            data = self._sanitize(data)
            try:
                self._write_disk(data)
            except OSError as e:
                return False, "配置写入失败：%s" % e
            self._data = data
            self._version += 1
            return True, ""

    def add_ext_defaults(self, mid, defaults, installed_ids=None):
        """新装模组时在锁内补齐默认配置（已存在字段不覆盖）。"""
        if not isinstance(mid, str) or not _ID_RE.fullmatch(mid):
            return False, "非法模组 ID"
        with self._lock:
            if not self._is_installed(mid, installed_ids):
                return False, "模组未安装"
            data = copy.deepcopy(self._data)
            ext = data.setdefault("ext_modules", {})
            mc = ext.get(mid) or {"enabled": False, "config": {}}
            conf = dict(mc.get("config") or {})
            for k, v in (defaults or {}).items():
                if k not in conf:
                    conf[str(k)[:64]] = _clip_conf_val(v)
            mc["config"] = conf
            ext[mid] = mc
            data = self._sanitize(data)
            try:
                self._write_disk(data)
            except OSError as e:
                return False, "配置写入失败：%s" % e
            self._data = data
            self._version += 1
            return True, ""

    def remove_ext(self, mid):
        """在锁内移除已卸载模组的配置残留。"""
        with self._lock:
            if mid not in (self._data.get("ext_modules") or {}):
                return True, ""
            data = copy.deepcopy(self._data)
            data["ext_modules"].pop(mid, None)
            try:
                self._write_disk(data)
            except OSError as e:
                return False, "配置写入失败：%s" % e
            self._data = data
            self._version += 1
            return True, ""

    def update(self, patch, installed_ids=None, allow_fb_mode=False):
        """校验并合并补丁，原子写盘。返回 (ok, error)。"""
        if not isinstance(patch, dict):
            return False, "无效的配置补丁"
        clean = {}
        if "theme" in patch:
            if patch["theme"] not in THEMES:
                return False, "不支持的主题：%r" % (patch["theme"],)
            clean["theme"] = patch["theme"]
        if "accent" in patch:
            a = patch["accent"] or ""
            if not isinstance(a, str) or (a != "" and not re.fullmatch(r"#[0-9a-fA-F]{6}", a)):
                return False, "强调色格式无效，应为 #RRGGBB 或空"
            clean["accent"] = a.lower()
        if "fb_enabled" in patch:
            clean["fb_enabled"] = to_bool(patch["fb_enabled"])
        if "fb_rotate" in patch:
            try:
                rotate = int(patch["fb_rotate"])
            except (TypeError, ValueError):
                return False, "显示方向无效"
            if rotate not in (0, 90, 180, 270):
                return False, "显示方向仅支持 0/90/180/270"
            clean["fb_rotate"] = rotate
        if "ext_modules" in patch:
            ext = patch["ext_modules"]
            if not isinstance(ext, dict):
                return False, "扩展模组配置无效"
            clean_ext = _clean_ext_map(ext)
            with self._lock:
                old_ext = self._data.get("ext_modules") or {}
                merged_ext = {}
                for mid, mc in old_ext.items():
                    if self._is_installed(mid, installed_ids):
                        merged_ext[mid] = copy.deepcopy(mc)
                for mid, mc in clean_ext.items():
                    # 安装状态由服务端文件系统决定，拒绝客户端复活已卸载模组
                    if not self._is_installed(mid, installed_ids):
                        continue
                    old_conf = (merged_ext.get(mid) or {}).get("config") or {}
                    conf = dict(old_conf)
                    for k, v in mc["config"].items():
                        if v == MASK:
                            continue
                        conf[k] = v
                    merged_ext[mid] = {"enabled": to_bool(mc["enabled"]),
                                       "config": conf}
                clean["ext_modules"] = merged_ext
        if "rotate_seconds" in patch:
            try:
                clean["rotate_seconds"] = min(300, max(5, int(patch["rotate_seconds"])))
            except (TypeError, ValueError):
                return False, "轮换间隔无效"
        if "screen_inches" in patch:
            try:
                clean["screen_inches"] = min(200.0, max(0.0, float(patch["screen_inches"])))
            except (TypeError, ValueError):
                return False, "屏幕尺寸无效"
        if "fb_output_mode" in patch:
            if not allow_fb_mode:
                return False, "分辨率需通过“测试后确认”流程设置"
            try:
                clean["fb_output_mode"] = _clean_fb_output_mode(patch["fb_output_mode"])
            except ValueError as e:
                return False, str(e)
        if "modules" in patch:
            mods = patch["modules"]
            if not isinstance(mods, dict):
                return False, "模组配置无效"
            clean["modules"] = {k: to_bool(mods[k]) for k in MODULE_KEYS if k in mods}
        if "weather_city" in patch:
            city = str(patch["weather_city"] or "").strip()
            if len(city) > 40:
                return False, "城市名过长"
            clean["weather_city"] = city
        if "weather_provider" in patch:
            clean["weather_provider"] = "qweather" \
                if patch["weather_provider"] == "qweather" else "open-meteo"
        if "qweather_host" in patch:
            host = str(patch["qweather_host"] or "").strip().lower()
            if not re.fullmatch(r"[a-z0-9.-]{3,100}", host):
                return False, "API Host 格式无效"
            clean["qweather_host"] = host
        if "qweather_key" in patch:
            v = str(patch["qweather_key"] or "").strip()
            if v != MASK:          # 掩码表示“未修改”，不覆盖原值
                clean["qweather_key"] = v[:128]
        if "weather_location" in patch:
            clean["weather_location"] = str(
                patch["weather_location"] or "").strip()[:64]
        if "qweather_indices" in patch:
            ids = str(patch["qweather_indices"] or "").strip()
            keep = [s for s in re.split(r"[^0-9]+", ids) if s and 0 < int(s) <= 30]
            # 与设置页一致：最多保留 4 个指数类型
            clean["qweather_indices"] = ",".join(list(dict.fromkeys(keep))[:4]) or "7,9"
        if "album_mode" in patch:
            mode = str(patch["album_mode"] or "filler")
            if mode not in ("filler", "page", "both"):
                return False, "相册模式无效"
            clean["album_mode"] = mode
        if "admin_password" in patch:
            v = str(patch["admin_password"] or "")
            if v != MASK:
                v = v.strip()
                if v and len(v) < 6:
                    return False, "管理密码至少 6 位"
                clean["admin_password"] = v[:64]
        if "refresh" in patch:
            try:
                clean["refresh"] = min(60, max(1, int(patch["refresh"])))
            except (TypeError, ValueError):
                return False, "刷新间隔无效"
        if "temp_unit" in patch:
            if patch["temp_unit"] not in ("C", "F"):
                return False, "温度单位无效"
            clean["temp_unit"] = patch["temp_unit"]
        if "cards" in patch:
            cards = patch["cards"]
            if not isinstance(cards, dict):
                return False, "卡片配置无效"
            clean["cards"] = {k: to_bool(cards[k]) for k in CARD_KEYS if k in cards}

        with self._lock:
            data = copy.deepcopy(self._data)
            for k, v in clean.items():
                if k in ("cards", "modules") and isinstance(v, dict):
                    merged = dict(data.get(k) or {})
                    merged.update(v)
                    data[k] = merged
                else:
                    data[k] = v
            data = self._sanitize(data)
            try:
                self._write_disk(data)
            except OSError as e:
                return False, "配置写入失败：%s" % e
            if data != self._data:
                self._data = data
                self._version += 1
        return True, ""
