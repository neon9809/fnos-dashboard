#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""0.2.1 第二批回归测试：出帧/进程归属/模组错值/解码一致性/预览/工具链/前端逻辑。

运行: python3 -m unittest discover -s tests -v
"""

import base64
import hashlib
import importlib.util
import io
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app", "bin"))
sys.path.insert(0, os.path.join(ROOT, "neon-dash"))

import dash_config
import dash_http
import dash_modules
import dash_proc
import dash_stats
import fb_render
import neon_crypto

try:
    import PIL  # noqa
    HAS_PIL = True
except Exception:
    HAS_PIL = False


def _load_mod(rel_path):
    path = os.path.join(ROOT, rel_path)
    spec = importlib.util.spec_from_file_location(
        "test_mod_%d" % abs(hash(rel_path)), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------- 最小 WebSocket 测试替身 ----------------
class _FakeWS:
    """真实 TCP WebSocket 服务端：用于验证 CDP wait_ready 先发查询/EOF/超时。"""

    def __init__(self, mode="echo-ready"):
        self.mode = mode
        self.received = []
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        conn, _ = self.srv.accept()
        try:
            req = b""
            while b"\r\n\r\n" not in req:
                req += conn.recv(4096)
            key = ""
            for line in req.decode().splitlines():
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
            ).decode()
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\n"
                          "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                          "Sec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
            self.ready.set()
            if self.mode == "eof":
                conn.close()
                return
            if self.mode == "silent":
                time.sleep(5)
                return
            # 读一条 masked 文本帧并按原 id 回响应
            data = self._recv_frame(conn)
            self.received.append(json.loads(data))
            msg = json.loads(data)
            if self.mode == "slow-ready":
                time.sleep(2.2)
            resp = json.dumps({"id": msg.get("id"),
                               "result": {"result": {"value": 1}}}).encode()
            conn.sendall(self._frame(resp))
            time.sleep(1)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    @staticmethod
    def _recv_frame(conn):
        buf = b""
        while len(buf) < 2:
            buf += conn.recv(4096)
        b1 = buf[1]
        ln = b1 & 0x7F
        off = 2
        if ln == 126:
            while len(buf) < 4:
                buf += conn.recv(4096)
            ln = struct.unpack(">H", buf[2:4])[0]
            off = 4
        elif ln == 127:
            while len(buf) < 10:
                buf += conn.recv(4096)
            ln = struct.unpack(">Q", buf[2:10])[0]
            off = 10
        need = off + 4 + ln
        while len(buf) < need:
            buf += conn.recv(4096)
        mask = buf[off:off + 4]
        raw = buf[off + 4:need]
        return bytes(b ^ mask[i % 4] for i, b in enumerate(raw)).decode()

    @staticmethod
    def _frame(payload):
        hdr = struct.pack(">BB", 0x81, len(payload)) if len(payload) < 126 \
            else struct.pack(">BBH", 0x81, 126, len(payload))
        return hdr + payload

    def client_sock(self):
        return socket.create_connection(("127.0.0.1", self.port), timeout=3)

    def stop(self):
        try:
            self.srv.close()
        except Exception:
            pass


def _bare_driver(sock):
    d = fb_render.ObscuraDriver.__new__(fb_render.ObscuraDriver)
    d.transport = "ws"
    d._ws_sock = sock
    d._errf = None
    d.p = None
    d.buf = b""
    d.mid = 0
    d.session = None
    d.ws = None
    d._pending_events = []
    d._ws_buf = b""
    return d


class CdpTests(unittest.TestCase):
    def test_wait_ready_sends_query_before_reading_on_idle_channel(self):
        ws = _FakeWS("echo-ready")
        try:
            sock = ws.client_sock()
            # 消费完握手响应（客户端由 _ws_open 完成握手；这里手动握手）
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall(("GET /devtools/page/1 HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                          "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                          "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                          % key).encode())
            resp = b""
            while b"\r\n\r\n" not in resp:
                resp += sock.recv(4096)
            d = _bare_driver(sock)
            ok = d.wait_ready(timeout=3)
            self.assertTrue(ok)
            self.assertEqual(ws.received[0]["method"], "Runtime.evaluate")
        finally:
            ws.stop()

    def test_wait_ready_accepts_slow_response(self):
        ws = _FakeWS("slow-ready")
        try:
            sock = ws.client_sock()
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall(("GET /devtools/page/1 HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                          "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                          "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                          % key).encode())
            resp = b""
            while b"\r\n\r\n" not in resp:
                resp += sock.recv(4096)
            d = _bare_driver(sock)
            t0 = time.time()
            ok = d.wait_ready(timeout=5)
            self.assertTrue(ok)
            self.assertGreater(time.time() - t0, 1.8)
        finally:
            ws.stop()

    def test_wait_ready_propagates_eof_quickly(self):
        ws = _FakeWS("eof")
        try:
            sock = ws.client_sock()
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall(("GET /devtools/page/1 HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                          "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                          "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                          % key).encode())
            resp = b""
            while b"\r\n\r\n" not in resp:
                resp += sock.recv(4096)
            d = _bare_driver(sock)
            t0 = time.time()
            with self.assertRaises(Exception) as cm:
                d.wait_ready(timeout=3)
            self.assertLess(time.time() - t0, 2.0)
            self.assertIn("EOF", str(cm.exception))
        finally:
            ws.stop()

    def test_wait_ready_respects_remaining_timeout(self):
        ws = _FakeWS("silent")
        try:
            sock = ws.client_sock()
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall(("GET /devtools/page/1 HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                          "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                          "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                          % key).encode())
            resp = b""
            while b"\r\n\r\n" not in resp:
                resp += sock.recv(4096)
            d = _bare_driver(sock)
            t0 = time.time()
            with self.assertRaises(RuntimeError):
                d.wait_ready(timeout=0.6)
            self.assertLess(time.time() - t0, 2.5)
        finally:
            ws.stop()


class ProcessOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ndash-proc-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_stale_pid_of_unrelated_process_not_owned(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"])
        try:
            with open(os.path.join(self.tmp, "fb.pid"), "w") as f:
                f.write(str(p.pid))
            self.assertEqual(
                dash_proc.owned_pids(self.tmp, "fb", fb_render.__file__), [])
        finally:
            p.terminate()
            p.wait(timeout=3)

    def test_owned_process_verified_and_terminated(self):
        script = os.path.join(self.tmp, "fb_render_fake.py")
        with open(script, "w") as f:
            f.write("import time\nwhile True:\n    time.sleep(0.5)\n")
        p = subprocess.Popen([sys.executable, script], start_new_session=True)
        try:
            time.sleep(0.2)
            self.assertTrue(dash_proc.write_proc_meta(self.tmp, "fb", p.pid, script))
            self.assertEqual(dash_proc.owned_pids(self.tmp, "fb", script), [p.pid])
            dash_proc.terminate_pids([p.pid], timeout=2.0)
            p.wait(timeout=3)
            self.assertEqual(dash_proc.owned_pids(self.tmp, "fb", script), [])
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=3)

    def test_concurrent_restart_leaves_no_orphan(self):
        script = os.path.join(self.tmp, "fb_fake.py")
        with open(script, "w") as f:
            f.write("import time\nwhile True:\n    time.sleep(0.5)\n")
        etc = os.path.join(self.tmp, "etc", "config.json")
        var = os.path.join(self.tmp, "var")
        os.makedirs(os.path.dirname(etc), exist_ok=True)
        os.makedirs(var, exist_ok=True)
        cfg = dash_config.Config(etc, var)
        cfg.update({"fb_enabled": True})
        barrier = threading.Barrier(2)

        def do_restart():
            barrier.wait(1)
            dash_http.restart_fb_renderer(cfg, var, 8199)

        real_exists = os.path.exists

        def fake_exists(p):
            if p == "/dev/fb0":
                return True
            return real_exists(p)

        with mock.patch.object(dash_http, "fb_bin_path", return_value=script), \
                mock.patch("os.path.exists", side_effect=fake_exists):
            t1 = threading.Thread(target=do_restart)
            t2 = threading.Thread(target=do_restart)
            t1.start()
            t2.start()
            t1.join(15)
            t2.join(15)
            try:
                pids = dash_proc.owned_pids(var, "fb", script)
                self.assertEqual(len(pids), 1)
                with open(os.path.join(var, "fb.meta.json")) as f:
                    meta = json.load(f)
                self.assertEqual(meta["pid"], pids[0])
            finally:
                dash_proc.terminate_pids(
                    dash_proc.owned_pids(var, "fb", script), timeout=2.0)

    def test_driver_init_failure_reaps_browser_process(self):
        spawn = subprocess.Popen([sys.executable, "-c",
                                  "import time; time.sleep(30)"],
                                 start_new_session=True)
        log_path = os.path.join(self.tmp, "obscura.log")
        with mock.patch("subprocess.Popen", return_value=spawn), \
                mock.patch.object(fb_render.ObscuraDriver, "_ws_connect",
                                  side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                fb_render.ObscuraDriver("/bin/false", "http://127.0.0.1/fb",
                                        100, 100, log_path, var_dir=self.tmp)
        spawn.wait(timeout=5)
        self.assertIsNotNone(spawn.returncode)


class ExampleModulesOfflineTest(unittest.TestCase):
    def test_glm_zero_usage_preserved_and_seconds_reset(self):
        mod = _load_mod("neon-dash/example/glm-plan/mod.py")
        body = {"success": True, "data": {"level": "pro", "limits": [{
            "type": "TOKENS_LIMIT", "unit": 3, "percentage": None,
            "usage": 1000, "currentValue": 0, "nextResetTime": int(time.time()) + 3600,
        }]}}
        with mock.patch.object(mod, "_get_json", return_value=(body, "")):
            out = mod.get_payload({"api_key": "test"})
        self.assertEqual(out["windows"][0]["pct"], 0.0)
        self.assertIn("0 / 1000", out["lines"][0][1])
        self.assertGreater(out["windows"][0]["remain_s"], 3000)

    def test_kimi_missing_denominator_is_unknown_not_zero(self):
        mod = _load_mod("neon-dash/example/kimi-plan/mod.py")
        body = {"usage": {"used": 5, "limit": None}}
        with mock.patch.object(mod, "_get", return_value=body):
            out = mod.get_payload({"api_key": "test"})
        self.assertIsNone(out["windows"][0]["pct"])
        self.assertEqual(out["lines"][0][1], "--")
        self.assertEqual(len(out["bars"]), 0)

    def test_minimax_pool_name_only_no_zero_windows(self):
        mod = _load_mod("neon-dash/example/minimax-plan/mod.py")
        body = {"base_resp": {"status_code": 0},
                "model_remains": [{"model_name": "general",
                                   "current_interval_status": 1,
                                   "current_weekly_status": 1}]}
        with mock.patch.object(mod, "_get", return_value=body):
            out = mod.get_payload({"api_key": "test"})
        self.assertTrue(out.get("error"))
        self.assertNotIn("windows", out)

    def test_volc_seconds_and_millis_formats_identical(self):
        mod = _load_mod("neon-dash/example/volc-plan/mod.py")
        ts = int(time.time()) + 7200
        results = []
        for raw in (ts, ts * 1000):
            res = {"QuotaUsage": [{"Level": "session", "Percent": 12.3,
                                   "ResetTimestamp": raw}]}
            with mock.patch.object(mod, "_collect", return_value=(res, "")):
                out = mod.get_payload({"plan_type": "coding", "access_key": "a",
                                       "secret_key": "b"})
            results.append(out["windows"][0])
        self.assertEqual(results[0]["reset_at"], results[1]["reset_at"])
        self.assertEqual(results[0]["remain_s"], results[1]["remain_s"])


class DecodeAndToolingTests(unittest.TestCase):
    def _make_png(self, w, h, ctype=2):
        import zlib
        bpp = 4 if ctype == 6 else 3
        rows = bytearray()
        for y in range(h):
            rows.append(0)
            for x in range(w):
                rows.extend((x * 7 + y) & 255 for _ in range(bpp))
        def chunk(t, d):
            return (struct.pack(">I", len(d)) + t + d
                    + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF))
        ihdr = struct.pack(">IIBBBBB", w, h, 8, ctype, 0, 0, 0)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
                + chunk(b"IDAT", zlib.compress(bytes(rows)))
                + chunk(b"IEND", b""))

    def test_png_decode_matches_pure_python_all_rotations(self):
        if not HAS_PIL:
            self.skipTest("Pillow not installed")
        for ctype in (2, 6):
            png = self._make_png(23, 11, ctype)
            w, h = 23, 11
            base = fb_render._png_to_bgra_py(png)
            for rot in (0, 90, 180, 270):
                got = fb_render.png_to_bgra(png, rotate=rot)
                expect = fb_render.rotate_bgra(base, w, h, rot) if rot else base
                self.assertEqual(got, expect, "ctype=%d rot=%d" % (ctype, rot))

    def test_sign_rejects_wrong_length_key_and_verify_rejects_bad_key(self):
        with self.assertRaises(ValueError):
            neon_crypto.sign(b"short", b"msg")
        with self.assertRaises(ValueError):
            neon_crypto.sign_package([("a", b"1")], b"short")
        entries = [("a", b"1")]
        sig = {"alg": "ed25519", "payload_sha256": neon_crypto.payload_digest(entries),
               "signature": neon_crypto.b64e(b"\0" * 64),
               "signer": {"public_key": neon_crypto.b64e(b"\0" * 5)}}
        status, info = neon_crypto.verify_package(entries, sig, [])
        self.assertEqual(status, "invalid")
        self.assertIn("公钥", info.get("reason", ""))

    def test_pack_excludes_pycache(self):
        d = tempfile.mkdtemp(prefix="ndash-pack-")
        try:
            shutil.copytree(os.path.join(ROOT, "neon-dash", "example", "glm-plan"),
                            os.path.join(d, "glm-plan"))
            cache = os.path.join(d, "glm-plan", "__pycache__")
            os.makedirs(cache, exist_ok=True)
            with open(os.path.join(cache, "mod.cpython-311.pyc"), "wb") as f:
                f.write(b"junk")
            out = os.path.join(d, "glm.neon-dash")
            env = dict(os.environ)
            env.pop("PYTHONPATH", None)
            r = subprocess.run([sys.executable, os.path.join(ROOT, "neon-dash", "ndash.py"),
                                "pack", os.path.join(d, "glm-plan"), "-o", out],
                               capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            import zipfile
            with zipfile.ZipFile(out) as z:
                names = z.namelist()
            self.assertFalse(any("__pycache__" in n or n.endswith(".pyc") for n in names))
            self.assertIn("manifest.json", names)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_preview_system_page_renders(self):
        if not HAS_PIL:
            self.skipTest("Pillow not installed")
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        code = ("import sys; sys.path.insert(0, %r); sys.path.insert(0, %r);"
                "import preview; png, payload, err = preview.render_page({'page':'system'});"
                "print(len(png))" % (os.path.join(ROOT, "app", "bin"),
                                     os.path.join(ROOT, "neon-dash")))
        r = subprocess.run([sys.executable, "-c", code],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertGreater(int(r.stdout.strip()), 1000)


class FrontendLogicTests(unittest.TestCase):
    def test_node_frontend_logic(self):
        js = os.path.join(ROOT, "tests", "test_fb_frontend.js")
        if not os.path.isfile(js):
            self.skipTest("frontend js test missing")
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        r = subprocess.run(["node", js, os.path.join(ROOT, "app", "web", "fb.html")],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("ALL_OK", r.stdout)


if __name__ == "__main__":
    unittest.main()
