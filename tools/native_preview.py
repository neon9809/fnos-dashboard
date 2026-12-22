#!/usr/bin/env python3
"""Render deterministic system screenshots with the production native protocol."""
import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app/bin"))
import dash_modules
import dash_http
import fb_native
import fb_render


def example(count=3):
    gb = 1024 ** 3
    return {
        "host": {"hostname": "fnOS · 家庭存储", "uptime": 41 * 86400},
        "cpu": {"usage": 46, "core_count": 8, "cores": [32, 91, 48, 68, 11, 22, 57, 39],
                "freqs": [3300, 4050, 3400, 3600, 3250, 3210, 3860, 3010],
                "core_temps": {str(i): 46 + i * 3 for i in range(8)},
                "load": [1.82, 1.26, 0.94]},
        "memory": {"total": 32*gb, "used": 14*gb, "usage": 43.75, "cached": 8*gb,
                   "available": 18*gb, "swap_total": 4*gb, "swap_used": gb//5},
        "net": {"ifaces": [{"name": "enp2s0", "rx_rate": 124000000, "tx_rate": 9280000,
                            "rx": 950*gb, "tx": 257*gb}]},
        "temps": {"sensors": [{"label": k, "celsius": t} for k, t in
                              [("CPU 封装", 63.5), ("主板", 40), ("NVMe 1", 52), ("NVMe 2", 48)]]},
        "disks": [{"mount": "/vol%d" % (i+1), "usage": u, "total": 8000*gb,
                   "used": u*80*gb, "free": (100-u)*80*gb}
                  for i, u in enumerate(([42, 76, 89, 13, 35, 52]*3)[:count])],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", type=Path, default=ROOT / "dist/previews")
    ap.add_argument("--binary", type=Path, default=ROOT / "native-renderer/target/release/fnos-native-renderer")
    args = ap.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    driver = fb_native.NativeDriver(args.binary, fb_render._BUNDLED_FONT, timeout=30)
    try:
        for w, h, theme, count in [(1280, 800, "midnight", 3), (800, 600, "light", 13),
                                    (1024, 768, "graphite", 1), (600, 1024, "emerald", 6),
                                    (1920, 1080, "solar", 12), (480, 800, "sakura", 2)]:
            stats = example(count)
            if count > 12:
                stats["host"]["hostname"] = "超长中文主机名称测试" * 9
                stats["temps"]["sensors"] *= 2
            req = fb_native.request(w, h, stats, {"theme": theme}, fb_render.PALETTES,
                                    clock="19:28:06")
            pixels = driver.render(req)
            path = args.output / ("%dx%d-%s.png" % (w, h, theme))
            path.write_bytes(dash_http.bgra_to_png(w, h, pixels, w*4))
            print(path)
        # Sideways-mounted displays: Rust turns the canvas, so each file is
        # already in display orientation (800x600) and can be eyeballed as-is.
        for angle in (90, 180, 270):
            cw, ch = (600, 800) if angle in (90, 270) else (800, 600)
            req = fb_native.request(cw, ch, example(3), {"theme": "midnight"},
                                    fb_render.PALETTES, clock="19:28:06")
            req["rotate"] = angle
            pixels = driver.render(req)
            path = args.output / ("800x600-rotate%d.png" % angle)
            path.write_bytes(dash_http.bgra_to_png(800, 600, pixels, 800*4))
            print(path)
        wx = {"city": "杭州", "current": {"text": "晴", "temp": 24, "humidity": 58, "code": 0},
              "daily": [{"date": "2026-06-%02d" % (i+5), "min": 14+i,
                         "max": 23+i, "code": code} for i,code in enumerate([0,2,61,80,95])],
              "hourly": [{"time": "%d:00" % (15+i), "temp": 26-i, "text": "多云"}
                         for i in range(6)],
              "indices": [{"name": "紫外线", "category": "中等"}, {"name": "花粉", "category": "较少"}]}
        plan = {"title":"开发计划", "subtitle":"月度用量", "windows":[
            {"label":"5 小时", "pct":48, "span_s":18000, "remain_s":9500,
             "reset_at":"18:00", "used":"48", "total":"100", "unit":"次"},
            {"label":"本周", "pct":83, "span_s":604800, "remain_s":234567}]}
        legacy = {"title":"媒体服务", "lines":[["在线设备", "3 台"], ["共享文件", "2,349"]],
                  "bars":[["同步任务", 76],["媒体索引", 94]],"text":"定时备份已完成"}
        cases = {"calwx":{"kind":"calwx","calendar":dash_modules.calendar_payload(),"weather":wx},
                 "weather":{"kind":"calwx","weather":dict(wx, error="timeout", stale=True)},
                 "offline":{"kind":"calwx","weather":{"city":"杭州","error":"天气服务暂不可用"}},
                 "plans":{"kind":"plans","list":[plan,dict(plan,title="团队计划")]},
                 "legacy":{"kind":"legacy","payload":legacy}}
        for w,h in [(800,600), (600,1024)]:
            for key, page in cases.items():
                req = fb_native.request(w,h,example(),{},fb_render.PALETTES,clock="15:24:12")
                req["page"] = dict(page,index=2,count=5,remaining=13)
                pixels = driver.render(req)
                path = args.output / ("%dx%d-%s.png" % (w,h,key))
                path.write_bytes(dash_http.bgra_to_png(w,h,pixels,w*4))
                print(path)
    finally:
        driver.close()


if __name__ == "__main__":
    main()
