#!/usr/bin/env python3
"""Linux E2E: real dashboard + supervised renderer + mmap + PNG preview.

The temporary app uses file-backed graphics devices and a local weather
fixture. No test switch or arbitrary device path in the production API.
"""
import argparse
import io
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
import json
import os
from pathlib import Path
import signal
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app/bin"))
import dash_proc
import fb_native

WIDTH, HEIGHT = 800, 600
STRIDE = WIDTH * 4 + 64


def log_pss(pids):
    """PSS snapshot for the display path, excluding test fixtures and short-lived modules."""
    try:
        samples = {}
        for label, pid in pids.items():
            lines = Path("/proc/%d/smaps_rollup" % pid).read_text().splitlines()
            samples[label] = next(int(line.split()[1]) for line in lines if line.startswith("Pss:"))
        print("PSS KiB", samples, "sum", sum(samples.values()), flush=True)
    except (OSError, StopIteration):
        pass


def eventually(probe, seconds=30):
    deadline = time.monotonic() + seconds
    last = None
    while time.monotonic() < deadline:
        try:
            last = probe()
            if last:
                return last
        except (OSError, ValueError) as exc:
            last = str(exc)
        time.sleep(0.2)
    raise AssertionError("timeout: %s (last=%r)" % (probe, last))


class WeatherFixture(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/v1/search?"):
            data = {"results": [{"name": "杭州", "latitude": 30.27, "longitude": 120.15}]}
        elif self.path.startswith("/v1/forecast?"):
            data = {"current": {"temperature_2m": 24, "weather_code": 0},
                    "daily": {"time": ["2026-06-%02d" % day for day in range(4, 9)],
                              "weather_code": [0, 1, 61, 80, 95],
                              "temperature_2m_max": [26, 27, 25, 24, 22],
                              "temperature_2m_min": [15, 16, 14, 14, 12]}}
        else:
            self.send_error(404)
            return
        raw = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


def run(tmp, app, binary, output, weather, qemu=None):
    bindir = tmp / "bin"
    var = tmp / "var"
    var.mkdir()
    bindir.mkdir()
    device = tmp / "fb0"
    device.write_bytes(b"\xA5" * (STRIDE * HEIGHT))
    sysfs = tmp / "graphics/fb0"
    sysfs.mkdir(parents=True)
    (sysfs / "virtual_size").write_text("%d,%d" % (WIDTH, HEIGHT))
    (sysfs / "bits_per_pixel").write_text("32")
    (sysfs / "stride").write_text(str(STRIDE))
    for path in (app / "bin").glob("*.py"):
        text = path.read_text().replace("/dev/fb0", str(device))
        text = text.replace("/sys/class/graphics", str(sysfs.parent))
        text = text.replace("https://geocoding-api.open-meteo.com", weather)
        text = text.replace("https://api.open-meteo.com", weather)
        if qemu and path.name == "fb_native.py":
            # Exercise the actual resolver under the emulated platform name.
            text = text.replace("platform.machine()", '"aarch64"')
        (bindir / path.name).write_text(text)
    target = bindir / Path(fb_native.native_binary("aarch64" if qemu else None)).relative_to(
        ROOT / "app/bin")
    target.parent.mkdir(parents=True)
    if qemu:
        target.write_text('#!/bin/sh\nexec %s "$@"\n' % shlex.join([qemu, str(binary)]))
        target.chmod(0o755)
    else:
        target.symlink_to(binary)
    for d in ("fonts", "web"):
        (tmp / d).symlink_to(app / d)
    fixtures = {
        "demo-plan": {"title": "用量测试", "layout": "half",
                      "windows": [{"label": "本周", "pct": 72, "span_s": 86400,
                                   "remain_s": 42000, "used": "72", "total": "100"}]},
        "demo-legacy": {"title": "自定义监控", "lines": [["服务", "在线"]],
                        "bars": [["缓存命中", 88]], "text": "本地测试"},
    }
    for key, payload in fixtures.items():
        directory = var / "modules" / key
        directory.mkdir(parents=True)
        (directory / "manifest.json").write_text(json.dumps(
            {"id": key, "version": "1", "entry": "mod.py", "name": key}))
        (directory / "mod.py").write_text("def get_payload(config): return " + repr(payload))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = "http://127.0.0.1:%d/api/" % port

    def api(path, patch=None):
        data = None if patch is None else json.dumps(patch).encode()
        req = urllib.request.Request(base + path, data, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            if path.endswith(".png"):
                return Image.open(io.BytesIO(resp.read())).convert("RGB")
            return json.load(resp)

    def ready(kind):
        data = api("fb/boot")
        if data["state"] == "error":
            raise AssertionError(data)
        if data["backend"] == kind and data["state"] == "ready" and data["renderer"]:
            return data["boot"]["pid"]

    def switch(**patch):
        data = api("settings", patch)
        assert data["ok"], data
        return data["config"]

    def verify_preview():
        img = api("fb/dump.png")
        assert img.size == (WIDTH, HEIGHT)
        assert len(img.getcolors(WIDTH * HEIGHT)) > 100
        raw = device.read_bytes()
        assert all(raw[y*STRIDE + WIDTH*4:(y+1)*STRIDE] == b"\xA5"*64 for y in range(HEIGHT))
        assert all(img.getpixel(xy) == (10, 19, 34) for xy in ((0,0), (799,599)))

    log = open(tmp / "server.log", "wb")
    server = subprocess.Popen([sys.executable, str(bindir / "dashboard.py"),
                               "--host", "127.0.0.1", "--port", str(port),
                               "--no-socket", "--allow-loopback-admin",
                               "--config", str(tmp / "config.json"), "--var", str(var)],
                              env=dict(os.environ, TRIM_PKGVAR=str(var), TMPDIR=str(tmp)),
                              stdout=log, stderr=log)
    try:
        eventually(lambda: api("status").get("stats"))
        assert api("fb/boot")["kernel"]
        switch(fb_enabled=True, refresh=1, modules={"calendar": False, "weather": False})
        last = eventually(lambda: ready("native"))
        verify_preview()
        print("PASS settings -> /api/status -> Rust -> padded mmap -> PNG", flush=True)
        if not qemu:
            log_pss({"dashboard": server.pid, "fb_render": last,
                     "native": api("fb/boot")["boot"]["worker"]})
        switch(theme="light", accent="#fe3390", temp_unit="F")
        eventually(lambda: api("fb/dump.png").getpixel((0,0)) == (241,244,249))
        assert ready("native") == last
        print("PASS theme hot update with unchanged PID", flush=True)
        for angle in [90,180,270,0]:
            switch(fb_rotate=angle, theme="midnight")
            current = eventually(lambda: ready("native"))
            assert current != last and dash_proc.proc_start_ticks(last) is None
            last = current
            verify_preview()
            print("PASS rotation", angle, flush=True)
        worker = api("fb/boot")["boot"]["worker"]
        assert str(binary if qemu else target).encode() in Path("/proc/%d/cmdline" % worker).read_bytes().split(b"\0")
        os.kill(worker, signal.SIGTERM)
        def recovered():
            data = api("fb/boot")
            return data["state"] == "ready" and data["boot"].get("worker", worker) != worker
        eventually(recovered, 45)
        assert ready("native") == last
        print("PASS native worker recovery", flush=True)
        photo = io.BytesIO()
        Image.new("RGB", (400, 188), (24, 128, 181)).save(photo, "JPEG", quality=92)
        with urllib.request.urlopen(base + "photos/upload?ext=jpg", photo.getvalue(), timeout=10) as r:
            assert json.load(r)["ok"]
        large = io.BytesIO()
        with Image.new("L", (8000, 4500), 180) as image:
            image.save(large, "JPEG")
        assert len(large.getvalue()) < 2 * 1024 * 1024
        for data, message in [(photo.getvalue()[:24], "无法解码"), (large.getvalue(), "3200 万像素")]:
            try:
                with urllib.request.urlopen(base + "photos/upload?ext=jpg", data, timeout=20):
                    raise AssertionError("invalid photo accepted")
            except urllib.error.HTTPError as e:
                with e:
                    assert e.code == 400 and message in json.load(e)["error"]
            with urllib.request.urlopen(base + "photos/current", timeout=10) as r:
                assert r.read() == photo.getvalue()
        print("PASS truncated and 36 MP JPEG rejected, previous photo intact", flush=True)
        switch(modules={"calendar": True, "weather": True}, album_mode="both",
               rotate_seconds=5, ext_modules={k: {"enabled": True} for k in fixtures})
        def payloads():
            mods = api("modules")["modules"]
            if (mods.get("weather") or {}).get("current", {}).get("temp") == 24:
                return mods if len(mods.get("ext", {})) == 2 else None
        mods = eventually(payloads)
        assert len(mods["weather"]["daily"]) == 5 and mods["calendar"]["weeks"]
        print("PASS local weather HTTP -> calendar and forecast", flush=True)
        assert mods["ext"]["demo-plan"]["windows"][0]["pct"] == 72, mods
        assert mods["ext"]["demo-legacy"]["bars"][0][1] == 88, mods
        def on_page(kind):
            data = api("fb/boot")
            return (data["state"] == "ready" and data["boot"].get("page") == kind
                    and data["boot"].get("pages") == 5)
        signatures = set()
        for page in ("system", "calwx", "plans", "legacy", "album", "system"):
            eventually(lambda: on_page(page), 55)
            img = api("fb/dump.png")
            if output:
                output.mkdir(parents=True, exist_ok=True)
                img.save(output / (page + ".png"))
            assert img.size == (WIDTH, HEIGHT)
            signatures.add(img.crop((0, 100, WIDTH, HEIGHT)).tobytes())
            if page == "calwx":
                # Clear weather has a yellow sun or a pale moon, depending on local time.
                colors = img.crop((410, 100, 600, 300)).getcolors(190 * 200)
                assert any(n > 30 and rgb in ((251, 191, 36), (255, 227, 138))
                           for n, rgb in colors), "missing weather icon"
            if page in ("plans", "album"):
                def photo_blue(xy):   # JPEG is lossy, so compare with a tolerance
                    return all(abs(a - b) <= 6 for a, b in zip(img.getpixel(xy), (24, 128, 181)))
                assert photo_blue((650,300)), (page, img.getpixel((650,300)))
                assert photo_blue((160,300)) == (page == "album"), page
            print("PASS page", page, flush=True)
        assert len(signatures) >= 5
        with urllib.request.urlopen(urllib.request.Request(base + "photos/current",
                                                         method="DELETE")) as r:
            assert json.load(r)["ok"]
        eventually(lambda: api("fb/boot")["boot"].get("pages") == 4)
        assert not api("photos/info")["exists"]
        switch(fb_enabled=False)
        eventually(lambda: not api("fb/boot")["renderer"])
        assert dash_proc.proc_start_ticks(last) is None
        print("PASS stop and cleanup", flush=True)
    except BaseException:
        for path in [tmp / "server.log", var / "fb.log"]:
            if path.exists():
                print(path.name, path.read_text(errors="replace")[-2000:], file=sys.stderr)
        raise
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
        log.close()
        dash_proc.terminate_pids(dash_proc.owned_pids(str(var), "fb", str(bindir / "fb_render.py")))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", type=Path, default=ROOT / "app")
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--qemu-aarch64", metavar="EXECUTABLE")
    args = parser.parse_args()
    app = args.app.resolve()
    packaged = app / Path(fb_native.native_binary(
        "aarch64" if args.qemu_aarch64 else None)).relative_to(ROOT / "app")
    if args.binary:
        binary = args.binary
    elif args.qemu_aarch64 or app != ROOT / "app":
        binary = packaged  # Fail closed if an extracted FPK lacks its renderer.
    else:
        binary = ROOT / "native-renderer/target/release/fnos-native-renderer"
    with tempfile.TemporaryDirectory() as d, HTTPServer(("127.0.0.1", 0), WeatherFixture) as wx:
        threading.Thread(target=wx.serve_forever, daemon=True).start()
        try:
            run(Path(d), app, binary.resolve(strict=True), args.output,
                "http://127.0.0.1:%d" % wx.server_port, args.qemu_aarch64)
        finally:
            wx.shutdown()
