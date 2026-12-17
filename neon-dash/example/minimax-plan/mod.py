"""MiniMax M Plan / Token Plan 用量模组（官方接口）。

接口（官方文档 platform.minimax.cn/docs/m-plan/usage-rules「通过 API 查询」）：
  GET https://api.minimax.cn/backend/account/token_plan/remains_percent
  鉴权：Authorization: Bearer <订阅 Key>（M Plan / Token Plan 订阅页生成的专属 Key）
  返回：model_remains[]（额度池 general）：
    current_interval_used_percent / end_time / remains_time   → 5 小时窗口
    current_weekly_used_percent / weekly_end_time /
    weekly_remains_time                                       → 周窗口
    *_status：1 正常 / 2 已用尽 / 3 无此限制
"""

import json
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE = "https://api.minimax.cn"
PATH = "/backend/account/token_plan/remains_percent"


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
        raise RuntimeError("HTTP %s" % e.code)
    except URLError as e:
        reason = getattr(e, "reason", None)
        errno = getattr(reason, "errno", None)
        hint = {13: "网络出口被拒绝（防火墙/代理拦截了 NAS 的外网访问）"}.get(errno)
        raise RuntimeError("网络错误(api.minimax.cn)：%s%s"
                           % (reason, ("（%s）" % hint) if hint else ""))


def _fmt_reset(ts_ms):
    try:
        ts = int(ts_ms) / 1000.0
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def _pct(v):
    try:
        return round(float(str(v).rstrip("%")), 1)
    except (TypeError, ValueError):
        return 0.0


def _window(label, used_pct, remains_ms, end_ms, span_s):
    try:
        remain_s = max(0, int(float(remains_ms) / 1000.0))
    except (TypeError, ValueError):
        remain_s = 0
    return {"label": label, "pct": _pct(used_pct), "remain_s": remain_s,
            "reset_at": _fmt_reset(end_ms), "span_s": span_s}


def get_payload(config: dict) -> dict:
    """config: api_key（M Plan / Token Plan 订阅 Key，sk- 开头的订阅专属 Key）。"""
    key = (config.get("api_key") or "").strip()
    title = "MiniMax M Plan 用量"
    if not key:
        return {"title": title, "error": "未配置订阅 Key"}

    try:
        body = _get(key)
    except Exception as e:
        return {"title": title, "error": str(e)[:80]}

    resp = body.get("base_resp") or {}
    if resp.get("status_code", 0) != 0:
        return {"title": title,
                "error": "%s %s" % (resp.get("status_code"),
                                    resp.get("status_msg", ""))[:60]}

    items = body.get("model_remains") or []
    if not items:
        return {"title": title, "error": "返回缺少 model_remains"}

    it = items[0]
    windows = []
    if it.get("current_interval_status") != 3:
        windows.append(_window("5 小时窗口",
                               it.get("current_interval_used_percent"),
                               it.get("remains_time"), it.get("end_time"),
                               18000))
    if it.get("current_weekly_status") != 3:
        windows.append(_window("周窗口",
                               it.get("current_weekly_used_percent"),
                               it.get("weekly_remains_time"),
                               it.get("weekly_end_time"), 604800))
    if not windows:
        return {"title": title, "error": "额度池无窗口数据"}

    used_up = any((w.get("status") == 2) for w in [])  # 预留
    return {
        "title": title,
        "subtitle": "更新 %s · 额度池 %s" % (time.strftime("%H:%M"),
                                             it.get("model_name", "general")),
        "windows": windows,
        "lines": [[w["label"], "%.1f%%" % w["pct"]] for w in windows],
        "bars": [[w["label"], w["pct"]] for w in windows],
        "text": "",
        "source": "official",
    }

# 显示模式声明：Plan 类模组固定半宽拼卡（含报错时也保持半宽，不掉进全宽 legacy 页）
_orig_get_payload = get_payload


def get_payload(config: dict) -> dict:
    d = _orig_get_payload(config)
    if isinstance(d, dict):
        d.setdefault("layout", "half")
    return d
