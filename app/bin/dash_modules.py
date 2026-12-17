#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fnOS 状态监视 —— 可选模组层。

- 内置模组：日历 / 天气（Open-Meteo 免费源 + 和风天气，统一 current/daily 模型）
- 扩展模组（.neon-dash）：安装 / ed25519 签名验证 / 独立子进程加载执行
- WMO_TEXT / WMO_EN 为 Open-Meteo 天气码正本，fb_render.py 亦从此导入
"""

import calendar as _calendar
import datetime as _dt
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor

import neon_crypto
from dash_config import _ID_RE, python_exe

WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

WMO_TEXT = {
    0: "晴", 1: "多云", 2: "局部多云", 3: "阴", 45: "雾", 48: "雾凇",
    51: "毛毛雨", 53: "毛毛雨", 55: "浓毛毛雨", 61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "强冻雨", 71: "小雪", 73: "中雪", 75: "大雪", 77: "霰",
    80: "阵雨", 81: "中阵雨", 82: "强阵雨", 85: "小阵雪", 86: "大阵雪",
    95: "雷阵雨", 96: "雷雨伴冰雹", 99: "强雷雨伴冰雹",
}
WMO_EN = {0: "SUNNY", 1: "M.CLD", 2: "P.CLD", 3: "CLOUDY", 45: "FOG", 48: "FOG",
          51: "DRIZ", 53: "DRIZ", 55: "DRIZ", 61: "RAIN", 63: "RAIN", 65: "RAIN",
          66: "SLEET", 67: "SLEET", 71: "SNOW", 73: "SNOW", 75: "SNOW", 77: "SNOW",
          80: "SHWR", 81: "SHWR", 82: "SHWR", 85: "SNOW", 86: "SNOW",
          95: "STORM", 96: "STORM", 99: "STORM"}

# 和风天气文字 → Open-Meteo WMO 码（供双后端图标复用，未知返回 None）
_QW_TEXT_WMO = (
    (("雷",), 95), (("冰雹",), 96), (("暴雨", "大雨"), 65),
    (("中雨",), 63), (("小雨", "阵雨", "雨"), 61), (("雪",), 73),
    (("雾", "霾"), 45), (("阴",), 3), (("多云",), 2), (("晴",), 0),
)


def _num_or_none(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        s = str(v).strip()
        return float(s) if s else None
    except (TypeError, ValueError):
        return None


def calendar_payload():
    today = _dt.date.today()
    first_wd, days = _calendar.monthrange(today.year, today.month)  # 周一=0
    weeks = []
    week = [None] * first_wd
    for d in range(1, days + 1):
        week.append({"d": d,
                     "today": (d == today.day)})
        if len(week) == 7:
            weeks.append(week)
            week = []
    if week:
        weeks.append(week + [None] * (7 - len(week)))
    return {
        "year": today.year,
        "month": today.month,
        "day": today.day,
        "weekday": WEEKDAY_ZH[today.weekday()],
        "weeks": weeks,
    }


def _weather_key(cfg):
    return json.dumps({k: cfg.get(k) for k in (
        "weather_provider", "qweather_host", "qweather_key",
        "weather_location", "qweather_indices", "weather_city")},
        sort_keys=True, ensure_ascii=False)


class ModuleCache:
    """天气 30 分钟缓存：键与结果一起发布；同键请求单飞合并，跨配置互不污染。"""

    def __init__(self):
        self._cache = {}           # key -> (fetched_monotonic, payload)
        self._inflight = {}        # key -> threading.Event
        self._geo = {}             # (host, city) -> (ts, location_str, name)
        self._lock = threading.Lock()

    @staticmethod
    def _http_json(url, headers=None, timeout=8):
        req = urllib.request.Request(
            url, headers=headers or {"User-Agent": "fnos-dashboard/1.0"})
        req.add_header("Accept-Encoding", "identity")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            # 带上服务端错误体（如和风 {"error":{"code":...}}），便于定位
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:120]
            except Exception:
                pass
            raise RuntimeError("HTTP %s %s" % (e.code, body)) from e
        # 和风专属 API 域名会无视 identity 强制返回 gzip
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8", "replace"))

    def weather(self, cfg):
        """cfg 为全量配置；30 分钟缓存，配置变更立即刷新且只回填对应键。"""
        key = _weather_key(cfg)
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < 1800:
                return json.loads(json.dumps(hit[1]))
            ev = self._inflight.get(key)
            if ev is None:
                ev = threading.Event()
                self._inflight[key] = ev
                owner = True
            else:
                owner = False
        if not owner:
            ev.wait(timeout=20)
            with self._lock:
                hit = self._cache.get(key)
                if hit:
                    return json.loads(json.dumps(hit[1]))
            return {"provider": cfg.get("weather_provider") or "open-meteo",
                    "city": cfg.get("weather_city") or "", "current": {},
                    "daily": [], "fetched_at": time.time(),
                    "error": "天气获取超时"}
        try:
            prev = hit[1] if hit else None
            provider = cfg.get("weather_provider")
            if provider == "qweather" and cfg.get("qweather_key"):
                payload = self._qweather(cfg)
            else:
                payload = self._open_meteo(cfg, time.time())
            if payload.get("error") and prev and not prev.get("error"):
                old = json.loads(json.dumps(prev))
                old["stale"] = True
                old["error"] = payload.get("error", "")
                payload = old
            with self._lock:
                self._cache[key] = (time.monotonic(), payload)
            return payload
        finally:
            with self._lock:
                self._inflight.pop(key, None)
                ev.set()

    # ---- Open-Meteo（免密钥回退源）----
    def _open_meteo(self, cfg, now):
        city = cfg.get("weather_city") or "北京"
        try:
            geo = self._http_json(
                "https://geocoding-api.open-meteo.com/v1/search?%s"
                % urllib.parse.urlencode(
                    {"name": city, "count": 1, "language": "zh", "format": "json"}))
            hits = geo.get("results") or []
            if not hits:
                raise ValueError("未找到城市：%s" % city)
            loc = hits[0]
            data = self._http_json(
                "https://api.open-meteo.com/v1/forecast?%s" % urllib.parse.urlencode({
                    "latitude": loc["latitude"],
                    "longitude": loc["longitude"],
                    "current": "temperature_2m,weather_code",
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min",
                    "timezone": "auto",
                    "forecast_days": 5,
                }))
            daily = data.get("daily") or {}
            return {
                "provider": "open-meteo",
                "city": loc.get("name", city),
                "current": {
                    "temp": (data.get("current") or {}).get("temperature_2m"),
                    "code": (data.get("current") or {}).get("weather_code"),
                    "text": WMO_TEXT.get((data.get("current") or {}).get("weather_code"), ""),
                },
                "daily": [
                    {"date": (daily.get("time") or [""])[i],
                     "code": (daily.get("weather_code") or [0])[i],
                     "text": WMO_TEXT.get((daily.get("weather_code") or [0])[i], ""),
                     "max": (daily.get("temperature_2m_max") or [None])[i],
                     "min": (daily.get("temperature_2m_min") or [None])[i]}
                    for i in range(min(5, len(daily.get("time") or [])))
                ],
                "fetched_at": now,
                "error": "",
            }
        except Exception as e:
            return {"provider": "open-meteo", "city": city, "current": {},
                    "daily": [], "fetched_at": now, "error": str(e)[:120]}

    # ---- 和风天气 ----
    COORD_RE = re.compile(r"^-?[\d.]+,-?[\d.]+$")

    def _qweather_loc(self, cfg, qkey):
        """解析位置 → (location_str, 显示名)。支持 坐标/LocationID/城市名。"""
        loc = (cfg.get("weather_location") or "").strip()
        if loc:
            if self.COORD_RE.fullmatch(re.sub(r"\s+", "", loc)):
                a, b = [s.strip() for s in loc.split(",")]
                # 和风 v7 约定 经度,纬度；用户常填 纬度,经度——第二段>90 不可能是纬度，自动交换
                if abs(float(b)) > 90 >= abs(float(a)):
                    a, b = b, a
                return "%s,%s" % (a, b), cfg.get("weather_city") or loc
            if loc.isdigit():
                return loc, cfg.get("weather_city") or loc
        city = cfg.get("weather_city") or "北京"
        host = cfg.get("qweather_host") or "devapi.qweather.com"
        gkey = (host, city)
        with self._lock:
            cached = self._geo.get(gkey)
            if cached and time.time() - cached[0] < 86400:
                return cached[1], cached[2]
        data = self._http_json(
            "https://%s/v2/city/lookup?%s" % (host, urllib.parse.urlencode(
                {"location": city, "number": 1, "lang": "zh"})),
            headers={"X-QW-Api-Key": qkey})
        if str(data.get("code")) != "200" or not data.get("location"):
            raise ValueError("GeoAPI 查询失败：%s" % data.get("code"))
        hit = data["location"][0]
        loc_str = "%s,%s" % (hit.get("lon"), hit.get("lat"))
        name = hit.get("name", city)
        with self._lock:
            self._geo[gkey] = (time.time(), loc_str, name)
        return loc_str, name

    def _qweather_hourly(self, cfg, qkey, loc_str):
        host = cfg.get("qweather_host") or "devapi.qweather.com"
        headers = {"X-QW-Api-Key": qkey}
        data = None
        m = re.fullmatch(r"(-?[\d.]+),(-?[\d.]+)", loc_str)
        if m:  # 新版坐标接口优先
            lng, lat = m.group(1), m.group(2)
            try:
                data = self._http_json(
                    "https://%s/weather/v1/hourly/%s/%s?hours=12&lang=zh&localTime=true"
                    % (host, lat, lng), headers=headers)
                if not isinstance(data, dict) or not data.get("hours"):
                    data = None
            except Exception:
                data = None
        if data is None:  # v7 回退（坐标 / LocationID 均可）
            data = self._http_json(
                "https://%s/v7/weather/24h?%s" % (host, urllib.parse.urlencode(
                    {"location": loc_str, "lang": "zh"})), headers=headers)
        out = []
        hours = data.get("hours") or data.get("hourly") or []
        for h in hours:
            if "forecastTime" in h:      # 新版结构
                t = h.get("forecastTime", "")
                temp = (h.get("temperature") or {}).get("value")
                text = (h.get("condition") or {}).get("text", "")
                hum = h.get("humidity")
                pop = (h.get("precipitation") or {}).get("probability")
            else:                         # v7 结构（字符串值）
                t = h.get("fxTime", "")
                temp = h.get("temp")
                text = h.get("text", "")
                hum = h.get("humidity")
                pop = h.get("pop")
            temp = _num_or_none(temp)
            if temp is None:
                continue
            try:
                hh = _dt.datetime.fromisoformat(
                    t.replace("Z", "+00:00")).strftime("%H:%M")
            except ValueError:
                hh = t[11:16] if len(t) >= 16 else t
            hum_f = _num_or_none(hum)
            hum = int(round(hum_f * (100 if hum_f is not None and hum_f <= 1 else 1))) \
                if hum_f is not None else None
            pop_f = _num_or_none(pop)
            pop = int(round(pop_f * (100 if pop_f is not None and pop_f <= 1 else 1))) \
                if pop_f is not None else None
            out.append({"time": hh, "temp": round(temp, 1), "text": text[:20],
                        "humidity": hum, "pop": pop, "fxTime": t})
            if len(out) >= 6:
                break
        if not out:
            raise ValueError("小时预报为空")
        return out

    def _qweather_daily(self, cfg, qkey, loc_str):
        """拉取 3 天预报（部分免费订阅无权限时返回空列表，由小时数据推导）。"""
        host = cfg.get("qweather_host") or "devapi.qweather.com"
        data = self._http_json(
            "https://%s/v7/weather/3d?%s" % (host, urllib.parse.urlencode(
                {"location": loc_str, "lang": "zh"})),
            headers={"X-QW-Api-Key": qkey})
        if str(data.get("code")) != "200":
            return []
        out = []
        for d in (data.get("daily") or [])[:5]:
            text = (d.get("textDay") or d.get("textNight") or "")[:20]
            code = next((c for keys, c in _QW_TEXT_WMO
                         if any(k in text for k in keys)), None)
            out.append({"date": d.get("fxDate", ""), "code": code, "text": text,
                        "max": _num_or_none(d.get("tempMax")),
                        "min": _num_or_none(d.get("tempMin"))})
        return out

    def _qweather_indices(self, cfg, qkey, loc_str):
        host = cfg.get("qweather_host") or "devapi.qweather.com"
        ids = cfg.get("qweather_indices") or "7"
        data = self._http_json(
            "https://%s/v7/indices/1d?%s" % (host, urllib.parse.urlencode(
                {"type": ids, "location": loc_str, "lang": "zh"})),
            headers={"X-QW-Api-Key": qkey})
        if str(data.get("code")) != "200":
            raise ValueError("指数接口失败：%s" % data.get("code"))
        return [{"type": str(d.get("type", ""))[:8], "name": str(d.get("name", ""))[:20],
                 "level": str(d.get("level", ""))[:20],
                 "category": str(d.get("category", ""))[:30],
                 "text": str(d.get("text") or "")[:80]}
                for d in (data.get("daily") or [])][:6]

    @staticmethod
    def _derive_daily_from_hourly(hourly):
        by_day = {}
        for h in hourly:
            fx = h.get("fxTime") or ""
            day = fx[:10] if len(fx) >= 10 else ""
            if not day:
                continue
            slot = by_day.setdefault(day, [])
            if isinstance(h.get("temp"), (int, float)):
                slot.append(h["temp"])
        out = []
        for day, vals in by_day.items():
            if vals:
                out.append({"date": day, "code": None,
                            "text": "", "max": max(vals), "min": min(vals)})
        return out

    def _qweather(self, cfg):
        city = cfg.get("weather_city") or "北京"
        qkey = cfg.get("qweather_key") or ""
        try:
            if not qkey:
                raise ValueError("未配置和风天气 API Key")
            loc_str, name = self._qweather_loc(cfg, qkey)
            # 逐小时 / 逐天 / 生活指数并行拉取
            with ThreadPoolExecutor(max_workers=3) as pool:
                fh = pool.submit(self._qweather_hourly, cfg, qkey, loc_str)
                fd = pool.submit(self._qweather_daily, cfg, qkey, loc_str)
                fi = pool.submit(self._qweather_indices, cfg, qkey, loc_str)
                hourly = fh.result()
                try:
                    daily = fd.result()
                except Exception:
                    daily = []
                try:
                    indices = fi.result()
                except Exception:
                    indices = []
            if not daily:
                daily = self._derive_daily_from_hourly(hourly)
            cur_text = hourly[0]["text"] if hourly else ""
            cur_code = next((c for keys, c in _QW_TEXT_WMO
                             if any(k in cur_text for k in keys)), None)
            current = {
                "temp": hourly[0]["temp"] if hourly else None,
                "text": cur_text,
                "code": cur_code,
                "humidity": hourly[0].get("humidity") if hourly else None,
            }
            return {"provider": "qweather", "city": name,
                    "current": current, "daily": daily,
                    "hourly": hourly, "indices": indices,
                    "error": "", "fetched_at": time.time()}
        except Exception as e:
            return {"provider": "qweather", "city": city,
                    "current": {}, "daily": [], "hourly": [],
                    "indices": [], "error": str(e)[:120], "fetched_at": time.time()}


MODULES = ModuleCache()


# --------------------------------------------------------------------------
# 扩展模组（.neon-dash）：安装 / 签名验证 / 加载执行
# --------------------------------------------------------------------------

# 随项目内置信任的官方签名者公钥（neon-dash/keys/neon.pub）。
# 用户信任列表（etc/trusted_keys.json）可自行增删，内置项不受 API 影响。
BUILTIN_TRUSTED = [
    {
        "key_id": "SHA256:9002f14abbf7506c",
        "name": "neon (fnos-dashboard)",
        "public_key": "N4R81vfhxqaNH5uwDFrW5mHkW6+lhEAs3UKm8Su+gDk=",
        "builtin": True,
    },
]


# 官方 Plan 类模组：固定半宽拼卡。服务端在 payload 上兜底 layout=half——
# 不依赖模组自身（旧版本模组 / 子进程兜底 error payload 没有 layout 字段），
# 否则 fb.html 的 buildPages 会把它们归进 legacy 全宽页。
OFFICIAL_PLAN_IDS = ("volc-plan", "glm-plan", "minimax-plan", "kimi-plan")


def _clean_str(v, limit=40):
    return str(v if v is not None else "")[:limit]


def normalize_ext_payload(data, mod_id):
    """输出契约规范化：嵌套数值强制收敛为数值或 None，字符串截断。"""
    if not isinstance(data, dict):
        return {"title": mod_id, "error": "模组返回格式无效"}
    out = {}
    for k in ("title", "subtitle", "error", "layout"):
        if k in data:
            out[k] = _clean_str(data[k], 80)
    if out.get("layout") not in ("half", "full", None, ""):
        out.pop("layout", None)
    if "windows" in data:
        wins = []
        if isinstance(data["windows"], list):
            for w in data["windows"][:8]:
                if not isinstance(w, dict):
                    continue
                pct = _num_or_none(w.get("pct"))
                if pct is not None:
                    pct = round(min(100.0, max(0.0, pct)), 1)
                wins.append({
                    "label": _clean_str(w.get("label"), 24),
                    "pct": pct,
                    "reset": _clean_str(w.get("reset"), 32),
                    "detail": _clean_str(w.get("detail"), 60),
                })
        out["windows"] = wins
    if "bars" in data:
        bars = []
        if isinstance(data["bars"], list):
            for b in data["bars"][:4]:
                if not isinstance(b, dict):
                    continue
                val = _num_or_none(b.get("value", b.get("pct")))
                bars.append({
                    "label": _clean_str(b.get("label"), 24),
                    "value": min(100.0, max(0.0, val)) if val is not None else None,
                    "text": _clean_str(b.get("text"), 40),
                })
        out["bars"] = bars
    if "lines" in data:
        lines = data["lines"]
        if isinstance(lines, list):
            out["lines"] = [_clean_str(x, 80) for x in lines[:8]]
    return out


class ExtModules:
    """var/modules/<id>/ 目录形式管理，安装时完成签名验证。"""

    MAX_PKG_BYTES = 64 * 1024 * 1024

    def __init__(self, var_dir, etc_dir):
        self.root = os.path.join(var_dir, "modules")
        self.etc_dir = etc_dir
        self._payload = {}       # (mod_id, gen, conf_fp) -> (ts, payload)
        self._last_good = {}     # (mod_id, conf_fp) -> payload
        self._inflight = {}      # key -> threading.Event
        self._gen = {}           # mod_id -> int（安装/卸载代次）
        self._payload_ttl = 30
        self._lock = threading.Lock()
        self._sem = threading.BoundedSemaphore(4)   # 限制并发模组子进程数
        self._id_locks = {}

    def _id_lock(self, mod_id):
        with self._lock:
            lk = self._id_locks.get(mod_id)
            if lk is None:
                lk = threading.Lock()
                self._id_locks[mod_id] = lk
            return lk

    def _mod_dir(self, mod_id):
        if not _ID_RE.fullmatch(mod_id):
            raise ValueError("非法模组 ID")
        return os.path.join(self.root, mod_id)

    def list(self):
        out = []
        try:
            ids = sorted(os.listdir(self.root))
        except OSError:
            ids = []
        for mid in ids:
            if not _ID_RE.fullmatch(mid):
                continue
            mdir = os.path.join(self.root, mid)
            manifest_path = os.path.join(mdir, "manifest.json")
            if not os.path.isfile(manifest_path):
                continue
            try:
                with open(manifest_path, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
            except (OSError, ValueError):
                continue
            verify = {}
            vpath = os.path.join(mdir, ".verify.json")
            try:
                with open(vpath, "r", encoding="utf-8") as f:
                    verify = json.load(f)
            except (OSError, ValueError):
                pass
            out.append({"id": mid,
                        "name": manifest.get("name", mid),
                        "version": manifest.get("version", ""),
                        "author": manifest.get("author", ""),
                        "desc": manifest.get("desc", ""),
                        "config_schema": manifest.get("config_schema", []),
                        "verify": verify})
        return out

    def installed_ids(self):
        return {m["id"] for m in self.list()}

    def install(self, data, filename):
        """安装 .neon-dash（zip bytes）。返回 manifest dict。"""
        if not filename or not filename.endswith(".neon-dash"):
            raise ValueError("仅支持 .neon-dash 包")
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise ValueError("无效的 zip 包")
        # 先在目录层校验解压总量与条目数，避免先把 zip 炸弹读进内存
        total = 0
        files = 0
        for info in zf.infolist():
            if info.is_dir():
                continue
            files += 1
            total += info.file_size
            if files > 512 or total > self.MAX_PKG_BYTES:
                raise ValueError("包解压总量超过 64MB 或条目过多（疑似 zip 炸弹）")
        entries = []
        for info in zf.infolist():
            n = info.filename
            if info.is_dir() or n.endswith("/"):
                continue
            parts = n.replace("\\", "/").split("/")
            if "__pycache__" in parts or n.endswith((".pyc", ".pyo")):
                continue
            entries.append((n, zf.read(info)))
        if "manifest.json" not in dict(entries):
            raise ValueError("缺少 manifest.json")
        manifest = {}
        try:
            manifest = json.loads(dict(entries)["manifest.json"].decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ValueError("manifest.json 解析失败")
        if not isinstance(manifest, dict):
            raise ValueError("manifest.json 应为对象")
        mod_id = str(manifest.get("id", ""))
        if not _ID_RE.fullmatch(mod_id):
            raise ValueError("manifest.id 非法（限 a-z0-9_-，≤32 字符）")
        if manifest.get("entry", "mod.py") not in dict(entries):
            raise ValueError("缺少入口文件 %r" % manifest.get("entry"))

        # 签名验证：invalid 直接拒绝（防篡改）；unsigned/untrusted 警示放行
        entry_map = dict(entries)
        sig_entry = entry_map.get("signature.json")
        trusted = self.keys()
        payload = [(n, c) for n, c in entries if n != "signature.json"]
        sig_digest = hashlib.sha256(
            json.dumps(json.loads(sig_entry.decode("utf-8")), sort_keys=True)
            .encode("utf-8")).hexdigest() if sig_entry is not None else ""
        if sig_entry is not None:
            try:
                sig_obj = json.loads(sig_entry.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise ValueError("signature.json 解析失败")
            status, info = neon_crypto.verify_package(payload, sig_obj, trusted)
            if status == "invalid":
                raise ValueError("签名验证失败，已拒绝安装：%s"
                                 % info.get("reason", ""))
        else:
            status, info = "unsigned", {}

        pkg_digest = neon_crypto.payload_digest(payload)
        with self._id_lock(mod_id):
            mdir = self._mod_dir(mod_id)
            os.makedirs(self.root, exist_ok=True)
            suffix = "%d.%d" % (os.getpid(), threading.get_ident())
            tmp = "%s.tmp.%s" % (mdir, suffix)
            bak = "%s.bak.%s" % (mdir, suffix)
            shutil.rmtree(tmp, ignore_errors=True)
            os.makedirs(tmp, exist_ok=False)
            swapped = False
            try:
                tmp_real = os.path.realpath(tmp)
                for n, c in payload:
                    dest = os.path.realpath(os.path.join(tmp, n))
                    if dest == tmp_real or not dest.startswith(tmp_real + os.sep):
                        raise ValueError("包内路径非法：%r" % n)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    with open(dest, "wb") as f:
                        f.write(c)
                with open(os.path.join(tmp, ".verify.json"), "w", encoding="utf-8") as f:
                    json.dump({"status": status, "at": time.time(),
                               "pkg_digest": pkg_digest, "sig_digest": sig_digest,
                               **info}, f, ensure_ascii=False)
                if os.path.isdir(mdir):
                    os.replace(mdir, bak)
                    swapped = True
                os.replace(tmp, mdir)
            except BaseException:
                shutil.rmtree(tmp, ignore_errors=True)
                if swapped and not os.path.exists(mdir) and os.path.exists(bak):
                    os.replace(bak, mdir)
                raise
            shutil.rmtree(bak, ignore_errors=True)
            with self._lock:
                self._gen[mod_id] = self._gen.get(mod_id, 0) + 1
                self._payload = {k: v for k, v in self._payload.items()
                                 if k[0] != mod_id}
                self._last_good = {k: v for k, v in self._last_good.items()
                                   if k[0] != mod_id}
        manifest["_verify"] = {"status": status, **info}
        return manifest

    def uninstall(self, mod_id):
        """原子移除模组目录：先改名到隔离区，配置落盘失败可回滚。返回回滚令牌。"""
        mdir = self._mod_dir(mod_id)
        with self._id_lock(mod_id):
            if not os.path.isdir(mdir):
                raise ValueError("模组未安装")
            trash = "%s.trash.%d.%d" % (mdir, os.getpid(), threading.get_ident())
            os.replace(mdir, trash)
            with self._lock:
                self._gen[mod_id] = self._gen.get(mod_id, 0) + 1
                self._payload = {k: v for k, v in self._payload.items()
                                 if k[0] != mod_id}
                self._last_good = {k: v for k, v in self._last_good.items()
                                   if k[0] != mod_id}
        return trash

    @staticmethod
    def finalize_uninstall(trash):
        shutil.rmtree(trash, ignore_errors=True)

    @staticmethod
    def rollback_uninstall(trash, mod_id):
        mdir = os.path.join(os.path.dirname(trash), mod_id)
        if os.path.isdir(trash) and not os.path.exists(mdir):
            os.replace(trash, mdir)

    def payload(self, mod_id, mod_conf):
        """调用模组 get_payload：缓存键含配置指纹与安装代次；同键单飞；并发上限 4。"""
        now = time.monotonic()
        conf = dict(mod_conf or {})
        conf_fp = hashlib.sha256(json.dumps(
            conf, sort_keys=True, ensure_ascii=False, default=str
        ).encode("utf-8")).hexdigest()[:16]
        with self._lock:
            gen = self._gen.get(mod_id, 0)
        key = (mod_id, gen, conf_fp)
        with self._lock:
            cached = self._payload.get(key)
            if cached and now - cached[0] < self._payload_ttl:
                return json.loads(json.dumps(cached[1]))
            ev = self._inflight.get(key)
            if ev is None:
                ev = threading.Event()
                self._inflight[key] = ev
                owner = True
            else:
                owner = False
            stale = self._payload.get((mod_id, 0, conf_fp))
        if not owner:
            ev.wait(timeout=18)
            with self._lock:
                hit = self._payload.get(key)
                if hit:
                    return json.loads(json.dumps(hit[1]))
            return {"title": mod_id, "error": "模组执行超时"}
        try:
            with self._sem:
                data = self._run_module(mod_id, conf)
            data = normalize_ext_payload(data, mod_id)
            if mod_id in OFFICIAL_PLAN_IDS:
                data.setdefault("layout", "half")
            good_key = (mod_id, conf_fp)
            if data.get("error"):
                with self._lock:
                    prev_good = self._last_good.get(good_key)
                if prev_good is not None:
                    stale = json.loads(json.dumps(prev_good))
                    stale["stale"] = True
                    stale["error"] = data["error"]
                    return stale
            else:
                with self._lock:
                    self._last_good[good_key] = json.loads(json.dumps(data))
            with self._lock:
                self._payload[key] = (time.monotonic(), data)
            return data
        finally:
            with self._lock:
                self._inflight.pop(key, None)
                ev.set()

    def _run_module(self, mod_id, conf):
        data = {"title": mod_id, "error": "模组不可用"}
        try:
            mdir = self._mod_dir(mod_id)
            with open(os.path.join(mdir, "manifest.json"), "r",
                      encoding="utf-8") as f:
                manifest = json.load(f)
            entry = str(manifest.get("entry", "mod.py"))
            runner = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "neon_mod_runner.py")
            # 凭据经 stdin 传入子进程，不出现在 /proc/<pid>/cmdline
            conf_bytes = json.dumps(conf, ensure_ascii=False).encode("utf-8")
            proc = subprocess.run(
                [python_exe(), runner, mdir, entry],
                input=conf_bytes, capture_output=True, timeout=15)
            out = proc.stdout.decode("utf-8", "replace").strip()
            parsed = None
            if out:
                try:
                    parsed = json.loads(out)
                except ValueError:
                    for line in reversed(out.splitlines()):
                        try:
                            parsed = json.loads(line)
                            break
                        except ValueError:
                            continue
            if isinstance(parsed, dict):
                data = parsed
            else:
                err_lines = proc.stderr.decode("utf-8", "replace").strip().splitlines()
                err = err_lines[-1].strip() if err_lines else ""
                data = {"title": mod_id,
                        "error": (err or "exit %s" % proc.returncode)[:100]}
        except subprocess.TimeoutExpired:
            data = {"title": mod_id, "error": "模组执行超时（15s），已终止"}
        except Exception as e:
            data = {"title": mod_id, "error": str(e)[:100]}
        return data

    @staticmethod
    def _pkg_digest(zf):
        """预装包内容摘要（payload 各文件，排除 signature.json 与缓存）。"""
        entries = []
        for n in sorted(zf.namelist()):
            if n.endswith("/") or n == "signature.json":
                continue
            parts = n.replace("\\", "/").split("/")
            if "__pycache__" in parts or n.endswith((".pyc", ".pyo")):
                continue
            entries.append((n, zf.read(n)))
        return neon_crypto.payload_digest(entries)

    @staticmethod
    def _pkg_sig_digest(zf):
        try:
            obj = json.loads(zf.read("signature.json").decode("utf-8"))
            return hashlib.sha256(
                json.dumps(obj, sort_keys=True).encode("utf-8")).hexdigest()
        except (KeyError, ValueError, UnicodeDecodeError):
            return ""

    @staticmethod
    def _dir_digest(mdir):
        """已装模组目录的同样口径摘要（排除 .verify.json 与缓存）。"""
        h = hashlib.sha256()
        found = []
        for root, dirs, names in os.walk(mdir):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for n in names:
                if n.endswith((".pyc", ".pyo")):
                    continue
                rel = os.path.relpath(os.path.join(root, n), mdir)
                rel = rel.replace(os.sep, "/")
                if rel == ".verify.json":
                    continue
                found.append(rel)
        for rel in sorted(found):
            with open(os.path.join(mdir, rel), "rb") as f:
                h.update(rel.encode("utf-8") + b"\0")
                h.update(f.read() + b"\0")
        return h.hexdigest()

    def preinstall(self, bundled_dir):
        """把应用自带（官方签名）的 .neon-dash 预装到本地。

        版本变化、内容变化或签名变化（同版本补签）时覆盖；三者皆同才跳过。
        """
        try:
            files = sorted(f for f in os.listdir(bundled_dir)
                           if f.endswith(".neon-dash"))
        except OSError:
            return
        for fn in files:
            path = os.path.join(bundled_dir, fn)
            try:
                with zipfile.ZipFile(path) as zf:
                    manifest = json.loads(zf.read("manifest.json")
                                          .decode("utf-8"))
                    digest = self._pkg_digest(zf)
                    sig_digest = self._pkg_sig_digest(zf)
                mod_id = str(manifest.get("id", ""))
                if not _ID_RE.fullmatch(mod_id):
                    continue
                mdir = self._mod_dir(mod_id)
                cur = os.path.join(mdir, "manifest.json")
                if os.path.isfile(cur):
                    try:
                        with open(cur, "r", encoding="utf-8") as f:
                            same_ver = (json.load(f).get("version")
                                        == manifest.get("version"))
                        with open(os.path.join(mdir, ".verify.json"),
                                  "r", encoding="utf-8") as f:
                            ver = json.load(f)
                        if (same_ver and ver.get("pkg_digest") == digest
                                and ver.get("sig_digest", "") == sig_digest
                                and self._dir_digest(mdir) == digest):
                            continue  # 同版本、同内容、同签名，已预装
                    except (OSError, ValueError):
                        pass
                with open(path, "rb") as f:
                    self.install(f.read(), fn)
                print("[ext] 预装模组 %s v%s"
                      % (mod_id, manifest.get("version")), flush=True)
            except (OSError, ValueError, zipfile.BadZipFile) as e:
                print("[ext] 预装 %s 失败：%s" % (fn, e), flush=True)

    def keys(self):
        """内置信任 + 用户信任列表合并（按 key_id 去重）。"""
        seen = set()
        out = []
        for k in BUILTIN_TRUSTED + neon_crypto.load_trusted_keys(self.etc_dir):
            kid = k.get("key_id")
            if kid and kid not in seen:
                seen.add(kid)
                out.append(k)
        return out

    def keys_add(self, name, public_key_b64):
        try:
            pub = neon_crypto.b64d(public_key_b64)
        except Exception:
            raise ValueError("公钥 base64 无效")
        if len(pub) != 32:
            raise ValueError("公钥应为 32 字节 ed25519 raw key")
        keys = self.keys()
        kid = neon_crypto.key_id(pub)
        if any(k.get("key_id") == kid for k in keys):
            raise ValueError("该密钥已存在")
        keys.append({"key_id": kid, "name": str(name or "")[:64],
                     "public_key": neon_crypto.b64e(pub),
                     "added_at": time.time()})
        neon_crypto.save_trusted_keys(self.etc_dir, keys)
        return kid

    def keys_delete(self, key_id):
        builtin_ids = {k.get("key_id") for k in BUILTIN_TRUSTED}
        if key_id in builtin_ids:
            raise ValueError("内置信任密钥不可移除")
        keys = [k for k in self.keys() if k.get("key_id") != key_id]
        # 只落盘用户添加的密钥（内置项不写入 etc）
        neon_crypto.save_trusted_keys(
            self.etc_dir, [k for k in keys if not k.get("builtin")])
