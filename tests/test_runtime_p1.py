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
    def test_native_bgra_rotation_matches_pillow(self):
        if not HAS_PIL:
            self.skipTest("Pillow not installed")
        from PIL import Image
        w, h = 23, 11
        raw = bytes(i % 256 for i in range(w*h*4))
        img = Image.frombytes("RGBA", (w,h), raw)
        for angle in (0, 90, 180, 270):
            self.assertEqual(fb_render.rotate_bgra(raw, w, h, angle),
                             img.rotate(angle, expand=True).tobytes())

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
        if not os.path.isfile(os.environ.get("NATIVE_TEST_BINARY") or os.path.join(
                ROOT, "native-renderer", "target", "release", "fnos-native-renderer")):
            self.skipTest("build the native renderer with cargo build --release")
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
