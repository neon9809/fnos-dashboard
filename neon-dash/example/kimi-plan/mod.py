"""Kimi Code Plan 用量模组（Kimi 会员 Coding Plan）。

接口（社区工具 kimi-code-usage / cc-switch 同口径，Kimi Code 控制台 Key）：
  GET https://api.kimi.com/coding/v1/usages
  鉴权：Authorization: Bearer <sk-kimi-…>（Kimi Code 控制台创建的 API Key，
        与开放平台 platform.kimi.com 的 sk- Key 不通用）
  返回：顶层 usage = 周配额（百分比）；limits[] 中 window.duration=300 分钟
        为 5 小时滚动窗口；used/limit 为百分比；resetTime 为 ISO8601。
"""

import json
import time
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE = "https://api.kimi.com/coding/v1"
PATH = "/usages"


def _get(key):
    req = Request(BASE + PATH, headers={
        "Authorization": "Bearer %s" % key,
        "Accept": "application/json",
        "User-Agent": "fnos-dashboard/1.0",
    })
    try:
        with urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except HTTPError as e:
        raise RuntimeError("HTTP %s%s" % (e.code, "（Key 无效或过期）" if e.code in (401, 403) else ""))
    except URLError as e:
        reason = getattr(e, "reason", None)
        errno = getattr(reason, "errno", None)
        hint = {13: "网络出口被拒绝（防火墙/代理拦截了 NAS 的外网访问）"}.get(errno)
        raise RuntimeError("网络错误(api.kimi.com)：%s%s"
                           % (reason, ("（%s）" % hint) if hint else ""))


def _parse_iso(ts):
    """ISO8601 → (epoch 秒, 本地展示串)。"""
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return 0.0, ""
    return dt.timestamp(), dt.astimezone().strftime("%m-%d %H:%M")


def _pct(used, limit):
    u, l = _num(used), _num(limit)
    if u is None or l is None or l == 0:
        return None      # 缺分母/缺已用量 → 未知，不能显示成 0%
    return round(u / l * 100, 1)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def get_payload(config: dict) -> dict:
    """config: api_key（Kimi Code 控制台创建的 sk-kimi- 开头 Key）。"""
    key = (config.get("api_key") or "").strip()
    title = "Kimi Coding Plan 用量"
    if not key:
        return {"title": title, "error": "未配置 API Key（sk-kimi-）"}

    try:
        body = _get(key)
    except Exception as e:
        return {"title": title, "error": str(e)[:80]}

    if not isinstance(body, dict):
        return {"title": title, "error": "响应格式异常"}

    now = time.time()
    windows, extras = [], []

    # 5 小时滚动窗口：limits[] 中 duration=300 分钟的条目
    for lim in body.get("limits") or []:
        win = lim.get("window") or {}
        detail = lim.get("detail") or {}
        try:
            dur = int(win.get("duration") or 0)
        except (TypeError, ValueError):
            dur = 0
        unit = str(win.get("timeUnit") or "")
        if not (unit == "TIME_UNIT_MINUTE" and dur == 300):
            continue
        epoch, at = _parse_iso(detail.get("resetTime"))
        windows.append({"label": "5 小时窗口",
                        "pct": _pct(detail.get("used"), detail.get("limit")),
                        "remain_s": max(0, int(epoch - now)) if epoch else 0,
                        "reset_at": at, "span_s": 18000})
        break

    # 周配额：顶层 usage
    usage = body.get("usage") or {}
    epoch_w, at_w = _parse_iso(usage.get("resetTime"))
    if usage:
        windows.append({"label": "周窗口",
                        "pct": _pct(usage.get("used"), usage.get("limit")),
                        "remain_s": max(0, int(epoch_w - now)) if epoch_w else 0,
                        "reset_at": at_w, "span_s": 604800})

    if not windows:
        return {"title": title,
                "error": "未识别到窗口字段（%s）" % ",".join(list(body.keys())[:4])}

    level = ((body.get("user") or {}).get("membership") or {}).get("level", "")
    if level:
        extras.append("档位 %s" % level.replace("LEVEL_", ""))

    return {
        "title": title,
        "subtitle": "更新 %s" % time.strftime("%H:%M"),
        "windows": windows,
        "lines": [[w["label"], ("%.1f%%" % w["pct"]) if w["pct"] is not None else "--"]
                  for w in windows],
        "bars": [[w["label"], w["pct"]] for w in windows if w["pct"] is not None],
        "text": " · ".join(extras),
        "source": "official",
    }

# 显示模式声明：Plan 类模组固定半宽拼卡（含报错时也保持半宽，不掉进全宽 legacy 页）
_orig_get_payload = get_payload


def get_payload(config: dict) -> dict:
    d = _orig_get_payload(config)
    if isinstance(d, dict):
        d.setdefault("layout", "half")
    return d
