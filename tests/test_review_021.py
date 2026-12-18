#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""0.2.2 复审整改回归测试：覆盖 0.2.1 复审报告中的 P1/P2 反例。"""

import base64
import builtins
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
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


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _load_mod(rel_path):
    path = os.path.join(ROOT, rel_path)
    spec = importlib.util.spec_from_file_location("review_mod_%d" % abs(hash(rel_path)), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_module_zip(mod_id, files, with_pycache=False, version="1.0.0"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps({
            "id": mod_id, "name": mod_id, "version": version,
            "entry": "mod.py",
            "config_schema": [{"field": "api_key", "type": "password", "default": ""}],
        }))
        for name, content in files.items():
            z.writestr(name, content)
        if with_pycache:
            z.writestr("__pycache__/mod.cpython-311.pyc", b"fake-bytecode")
    return buf.getvalue()


class _HandlerServer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ndash-review-")
        self.etc = os.path.join(self.tmp, "etc", "config.json")
        self.var = os.path.join(self.tmp, "var")
        os.makedirs(os.path.dirname(self.etc), exist_ok=True)
        os.makedirs(self.var, exist_ok=True)
        self.cfg = dash_config.Config(self.etc, self.var)
        self.cfg.update({"admin_password": "test-admin-pw"})
        self.admin_headers = {
            "X-Admin-Token": hashlib.sha256(
                b"fnos-dashboard-admin:v1:test-admin-pw").hexdigest()}
        self.ext = dash_modules.ExtModules(self.var, os.path.dirname(self.etc))
        handler = type("ReviewHandler", (dash_http.Handler,), {
            "config": self.cfg,
            "stats": dash_stats.Stats(start_collector=False),
            "var_dir": self.var,
            "etc_dir": os.path.dirname(self.etc),
            "ext": self.ext,
            "http_port": 0,
            "gateway_prefix": "/app/com-fnos-dashboard",
            "web_root": os.path.join(ROOT, "app", "web"),
        })
        self.srv = dash_http.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(self, method, path, body=None, headers=None, raw=False, admin=True):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = {"Host": "127.0.0.1:%d" % self.port}
        if admin:
            hdrs.update(self.admin_headers)
        if headers:
            hdrs.update(headers)
        payload = body
        if isinstance(body, (dict, list)):
            payload = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        rh = dict((k.lower(), v) for k, v in resp.getheaders())
        conn.close()
        if raw:
            return resp.status, data, rh
        return resp.status, json.loads(data.decode("utf-8")), rh


class ExtPayloadContractTests(_HandlerServer):
    def test_glm_real_sample_through_runner_host_keeps_all_fields(self):
        glm = _load_mod("neon-dash/example/glm-plan/mod.py")
        future = int(time.time()) + 3600
        body = {"success": True, "data": {"level": "pro", "limits": [{
            "type": "TOKENS_LIMIT", "unit": 3, "percentage": 25.0,
            "usage": 100, "currentValue": 5, "nextResetTime": future}]}}
        with mock.patch.object(glm, "_get_json", return_value=(body, "")):
            raw = glm.get_payload({"api_key": "test"})
        # 把 GLM 真实输出嵌到临时模组里，经真实 runner 子进程 → 宿主
        mdir = os.path.join(self.ext.root, "glm-plan")
        os.makedirs(mdir)
        with open(os.path.join(mdir, "manifest.json"), "w") as f:
            json.dump({"id": "glm-plan", "entry": "mod.py", "version": "1.0.0"}, f)
        with open(os.path.join(mdir, "mod.py"), "w", encoding="utf-8") as f:
            f.write("import json\nPAYLOAD = json.loads(%r)\n"
                    "def get_payload(c): return PAYLOAD\n" % json.dumps(raw))
        out = self.ext.payload("glm-plan", {"api_key": "x"})
        self.assertEqual(out.get("layout"), "half")
        wins = out.get("windows") or []
        self.assertEqual(len(wins), 1)
        w = wins[0]
        self.assertEqual(w["pct"], 25.0)
        self.assertEqual(w["used"], "5")
        self.assertEqual(w["total"], "100")
        self.assertEqual(w["unit"], "tokens")
        self.assertGreater(w["remain_s"], 3000)
        self.assertTrue(w["reset_at"])
        self.assertEqual(w["span_s"], 18000)
        self.assertIsInstance(out["lines"][0], list)
        self.assertIn("5 / 100", out["lines"][0][1])
        self.assertIsInstance(out["bars"][0], list)
        self.assertEqual(out["bars"][0][1], 25.0)

    def test_legacy_2d_lines_and_bars_preserved(self):
        mdir = os.path.join(self.ext.root, "oldmod")
        os.makedirs(mdir)
        with open(os.path.join(mdir, "manifest.json"), "w") as f:
            json.dump({"id": "oldmod", "entry": "mod.py", "version": "1.0.0"}, f)
        payload = {"title": "Old", "lines": [["键A", "值A"], ["键B", "值B"]],
                   "bars": [["负载", 42], ["进度", 76]], "text": "说明"}
        with open(os.path.join(mdir, "mod.py"), "w", encoding="utf-8") as f:
            f.write("import json\nP = json.loads(%r)\ndef get_payload(c): return P\n"
                    % json.dumps(payload))
        out = self.ext.payload("oldmod", {})
        self.assertEqual(out["lines"], [["键A", "值A"], ["键B", "值B"]])
        self.assertEqual(out["bars"], [["负载", 42.0], ["进度", 76.0]])
        self.assertEqual(out["text"], "说明")

    def test_zero_and_unknown_preserved(self):
        out = dash_modules.normalize_ext_payload({
            "title": "t", "windows": [
                {"label": "a", "pct": 0, "used": "0", "total": "100",
                 "remain_s": 0, "span_s": 18000, "reset_at": "12-17 10:00"},
                {"label": "b", "pct": None, "used": "", "total": "",
                 "remain_s": None, "reset_at": ""},
            ]}, "x")
        self.assertEqual(out["windows"][0]["pct"], 0.0)
        self.assertEqual(out["windows"][0]["used"], "0")
        self.assertEqual(out["windows"][0]["remain_s"], 0)
        self.assertIsNone(out["windows"][1]["pct"])
        self.assertIsNone(out["windows"][1]["remain_s"])

    def test_weather_and_ext_failure_backoff_consistent(self):
        mc = dash_modules.ModuleCache()
        mc.WEATHER_TTL = 10
        mc.FAIL_BACKOFF = 30
        calls = {"n": 0}
        good = {"results": [{"name": "北京", "latitude": 1, "longitude": 2}]}
        forecast = {"current": {"temperature_2m": 20, "weather_code": 0}, "daily": {}}

        def fake_http(url, headers=None, timeout=8):
            calls["n"] += 1
            if calls["n"] == 1:
                return good
            if calls["n"] == 2:
                return forecast
            raise RuntimeError("network down")

        clock = [0.0]
        execs = {"n": 0}
        orig_open = mc._open_meteo

        def spy_open(cfg, now):
            execs["n"] += 1
            return orig_open(cfg, now)

        cfg = {"weather_provider": "open-meteo", "weather_city": "北京"}
        with mock.patch.object(mc, "_http_json", side_effect=fake_http), \
                mock.patch.object(mc, "_open_meteo", side_effect=spy_open), \
                mock.patch.object(dash_modules.time, "monotonic",
                                  side_effect=lambda: clock[0]):
            clock[0] = 0.0
            r1 = mc.weather(cfg)
            self.assertEqual(r1["error"], "")
            clock[0] = 20.0          # 过期后刷新失败
            r2 = mc.weather(cfg)
            self.assertTrue(r2.get("stale"))
            self.assertTrue(r2.get("error"))
            before = execs["n"]
            clock[0] = 21.0
            ra = mc.weather(cfg)
            clock[0] = 22.0
            rb = mc.weather(cfg)
            self.assertEqual(execs["n"], before)   # 退避期内不再执行器
            self.assertEqual(ra, rb)
            self.assertEqual(ra, r2)
            clock[0] = 60.0          # 退避结束后重试
            mc.weather(cfg)
            self.assertEqual(execs["n"], before + 1)

        # 扩展模组失败结果同样缓存并退避，重复读者得到同一结果
        mdir = os.path.join(self.ext.root, "err-mod")
        os.makedirs(mdir)
        counter = os.path.join(self.tmp, "err-count.txt")
        with open(os.path.join(mdir, "manifest.json"), "w") as f:
            json.dump({"id": "err-mod", "entry": "mod.py"}, f)
        with open(os.path.join(mdir, "mod.py"), "w", encoding="utf-8") as f:
            f.write("import time\ndef get_payload(c):\n"
                    "    open(%r, 'a').write('x\\n')\n"
                    "    time.sleep(0.15)\n"
                    "    return {'title': 'e', 'error': 'boom'}\n" % counter)
        ext = dash_modules.ExtModules(self.var, os.path.dirname(self.etc))
        ck = [0.0]
        with mock.patch.object(dash_modules.time, "monotonic",
                               side_effect=lambda: ck[0]):
            r1 = ext.payload("err-mod", {})
            ck[0] = 1.0
            r2 = ext.payload("err-mod", {})
            ck[0] = 2.0
            r3 = ext.payload("err-mod", {})
            self.assertEqual(r1, r2)
            self.assertEqual(r2, r3)
            self.assertEqual(len(open(counter).read().splitlines()), 1)


class PhotoAndBootTests(_HandlerServer):
    def test_renderer_token_reads_album_without_admin(self):
        pdir = os.path.join(self.var, "photos")
        os.makedirs(pdir)
        png = b"\x89PNG\r\n\x1a\n" + b"IMGDATA"
        with open(os.path.join(pdir, "current.png"), "wb") as f:
            f.write(png)
        tok = dash_http.ensure_renderer_token(self.var)
        # 未认证不可读相册
        st, _, _ = self._req("GET", "/api/photos/current", admin=False, raw=True)
        self.assertEqual(st, 403)
        # 渲染器令牌（头方式）可读，同时不获得管理能力
        st, body, _ = self._req("GET", "/api/photos/current", admin=False,
                                headers={"X-FB-Token": tok}, raw=True)
        self.assertEqual(st, 200)
        self.assertEqual(body, png)
        st, info, _ = self._req("GET", "/api/photos/info", admin=False,
                                headers={"X-FB-Token": tok})
        self.assertEqual(st, 200)
        self.assertTrue(info["exists"])
        st, _, _ = self._req("GET", "/api/settings", admin=False,
                             headers={"X-FB-Token": tok})
        self.assertEqual(st, 403)
        # 页面一次性 token 换 HttpOnly Cookie，之后 Cookie 也可读相册
        st, body, rh = self._req("GET", "/fb?fb_token=%s" % tok, admin=False, raw=True)
        self.assertEqual(st, 200)
        self.assertIn("fb_renderer=%s" % tok, rh.get("set-cookie", ""))
        st, body, _ = self._req("GET", "/api/photos/current", admin=False,
                                headers={"Cookie": "fb_renderer=%s" % tok}, raw=True)
        self.assertEqual(st, 200)
        self.assertEqual(body, png)
        # 错误 token 不设 Cookie
        st, _, rh = self._req("GET", "/fb?fb_token=wrong", admin=False, raw=True)
        self.assertNotIn("set-cookie", rh)

    def test_photo_concurrent_uploads_leave_exactly_one_image(self):
        jpg = b"\xff\xd8\xff" + b"J" * 200
        png = b"\x89PNG\r\n\x1a\n" + b"P" * 200
        for i in range(8):
            res = []
            barrier = threading.Barrier(2)

            def up(ext, data):
                barrier.wait(2)
                res.append(self._req("POST", "/api/photos/upload?ext=" + ext,
                                     body=data, raw=False)[1])

            t1 = threading.Thread(target=up, args=("jpg", jpg))
            t2 = threading.Thread(target=up, args=("png", png))
            t1.start(); t2.start(); t1.join(5); t2.join(5)
            self.assertTrue(all(r.get("ok") for r in res), res)
            pdir = os.path.join(self.var, "photos")
            files = [n for n in os.listdir(pdir) if n.startswith("current.")]
            self.assertEqual(len(files), 1, "iteration %d lost photo: %r" % (i, files))
            with open(os.path.join(pdir, files[0]), "rb") as f:
                data = f.read()
            self.assertIn(data, (jpg, png))

    def test_boot_ready_requires_first_frame(self):
        script = os.path.join(self.tmp, "fb_render_dummy.py")
        with open(script, "w") as f:
            f.write("import time\nwhile True:\n    time.sleep(0.5)\n")
        proc = subprocess.Popen([sys.executable, script], start_new_session=True)
        try:
            time.sleep(0.2)
            dash_proc.write_proc_meta(self.var, "fb", proc.pid, script)
            boot = os.path.join(self.var, "boot_state.json")
            with open(boot, "w") as f:
                json.dump({"stage": "ready", "pct": 100, "pid": proc.pid,
                           "ts": time.time()}, f)
            with mock.patch.object(dash_http, "fb_bin_path", return_value=script):
                st, body, _ = self._req("GET", "/api/fb/boot")
                self.assertEqual(st, 200)
                self.assertTrue(body["renderer"])
                self.assertEqual(body["state"], "page-ready")
                with open(boot, "w") as f:
                    json.dump({"stage": "first-frame", "pct": 100,
                               "pid": proc.pid, "ts": time.time()}, f)
                st, body, _ = self._req("GET", "/api/fb/boot")
                self.assertEqual(body["state"], "ready")
        finally:
            dash_proc.terminate_pids([proc.pid], timeout=2.0)
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()

    def test_install_config_failure_rolls_back(self):
        pkg = _make_module_zip("m1", {"mod.py": "def get_payload(c): return {}"})
        with mock.patch.object(self.cfg, "add_ext_defaults",
                               return_value=(False, "disk full")):
            st, body, _ = self._req("POST", "/api/ext/install?filename=m1.neon-dash",
                                    body=pkg, raw=False)
        self.assertEqual(st, 500)
        self.assertFalse(body.get("ok"))
        self.assertFalse(os.path.isdir(os.path.join(self.ext.root, "m1")))
        # 升级失败恢复旧目录
        old = os.path.join(self.ext.root, "m2")
        os.makedirs(old)
        with open(os.path.join(old, "manifest.json"), "w") as f:
            json.dump({"id": "m2", "entry": "mod.py", "version": "0.1"}, f)
        with open(os.path.join(old, "mod.py"), "w") as f:
            f.write("OLD")
        pkg2 = _make_module_zip("m2", {"mod.py": "NEW"}, version="0.2")
        with mock.patch.object(self.cfg, "add_ext_defaults",
                               return_value=(False, "disk full")):
            st, body, _ = self._req("POST", "/api/ext/install?filename=m2.neon-dash",
                                    body=pkg2)
        self.assertEqual(st, 500)
        with open(os.path.join(old, "mod.py")) as f:
            self.assertEqual(f.read(), "OLD")


class ConfigRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ndash-cfg-")
        self.etc = os.path.join(self.tmp, "etc", "config.json")
        self.var = os.path.join(self.tmp, "var")
        os.makedirs(os.path.dirname(self.etc))
        os.makedirs(self.var)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_migration_only_when_etc_missing(self):
        with open(os.path.join(self.var, "config.json"), "w") as f:
            json.dump({"theme": "solar"}, f)
        cfg = dash_config.Config(self.etc, self.var)
        self.assertEqual(cfg.get()["theme"], "solar")
        self.assertTrue(os.path.isfile(self.etc))

    def test_bad_json_does_not_overwrite_or_migrate(self):
        with open(self.etc, "w") as f:
            json.dump({"theme": "graphite"}, f)
        cfg = dash_config.Config(self.etc, self.var)
        self.assertEqual(cfg.get()["theme"], "graphite")
        with open(os.path.join(self.var, "config.json"), "w") as f:
            json.dump({"theme": "solar"}, f)
        bad = "{not valid json"
        with open(self.etc, "w") as f:
            f.write(bad)
        prev, cur = cfg.reload()
        self.assertEqual(cur["theme"], "graphite")     # 保留最近有效
        self.assertTrue(cfg.load_error)
        with open(self.etc) as f:
            self.assertEqual(f.read(), bad)            # 文件未被覆盖
        # 文件恢复后可重载
        with open(self.etc, "w") as f:
            json.dump({"theme": "solar"}, f)
        _, cur = cfg.reload()
        self.assertEqual(cur["theme"], "solar")
        self.assertEqual(cfg.load_error, "")

    def test_wizard_callback_atomic_and_refuses_corrupt(self):
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env.update({"TRIM_PKGETC": os.path.dirname(self.etc),
                    "TRIM_PKGVAR": self.var,
                    "TRIM_TEMP_LOGFILE": os.path.join(self.tmp, "msg.txt"),
                    "wizard_theme": "emerald", "wizard_fb_enabled": "false"})
        bad = "{broken"
        with open(self.etc, "w") as f:
            f.write(bad)
        r = subprocess.run(["bash", os.path.join(ROOT, "cmd/config_callback")],
                           env=env, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        with open(self.etc) as f:
            self.assertEqual(f.read(), bad)
        os.unlink(self.etc)
        r = subprocess.run(["bash", os.path.join(ROOT, "cmd/config_callback")],
                           env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.etc) as f:
            data = json.load(f)
        self.assertEqual(data["theme"], "emerald")
        self.assertIs(data["fb_enabled"], False)
        self.assertIs(data["cards"]["diskio"], True)
        self.assertFalse([n for n in os.listdir(os.path.dirname(self.etc))
                          if n.endswith(".tmp")])

    def test_string_false_is_not_true(self):
        self.assertIs(dash_config.Config._sanitize(
            {"fb_enabled": "false"})["fb_enabled"], False)
        self.assertIs(dash_config.Config._sanitize(
            {"fb_enabled": "true"})["fb_enabled"], True)
        cfg = dash_config.Config(self.etc, self.var)
        ok, err = cfg.update({"fb_enabled": "false"})
        self.assertTrue(ok, err)
        self.assertFalse(cfg.get()["fb_enabled"])

    def test_public_config_cached_and_no_json_roundtrip(self):
        cfg = dash_config.Config(self.etc, self.var)
        p1 = cfg.public()
        self.assertIs(p1, cfg.public())
        self.assertEqual(p1["theme"], "midnight")
        cfg.update({"theme": "solar"})
        self.assertEqual(cfg.public()["theme"], "solar")
        with mock.patch.object(dash_config.json, "dumps",
                               side_effect=AssertionError("json.dumps called")):
            out = dash_config.public_config({"theme": "x", "cards": {"cpu": 1},
                                             "qweather_key": "secret"})
        self.assertEqual(out["cards"], {"cpu": True})
        self.assertNotIn("qweather_key", out)


class ProcessIdentityAndMainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ndash-proc2-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_script_path_as_data_arg_not_owned_and_meta_ticks_enforced(self):
        script = os.path.join(self.tmp, "sleepmod.py")
        with open(script, "w") as f:
            f.write("import time\nwhile True:\n    time.sleep(0.5)\n")
        p1 = subprocess.Popen([sys.executable, script, fb_render.__file__],
                              start_new_session=True)
        p2 = subprocess.Popen([sys.executable, script], start_new_session=True)
        try:
            time.sleep(0.25)
            self.assertFalse(dash_proc.pid_script_match(p1.pid, fb_render.__file__))
            var_a = os.path.join(self.tmp, "va"); os.makedirs(var_a)
            var_b = os.path.join(self.tmp, "vb"); os.makedirs(var_b)
            # meta 启动时间不匹配：不再被全表扫描重新收录
            dash_proc.write_proc_meta(var_a, "fb", p2.pid, script)
            meta_path = os.path.join(var_a, "fb.meta.json")
            meta = json.load(open(meta_path))
            meta["start_ticks"] += 7
            json.dump(meta, open(meta_path, "w"))
            self.assertEqual(dash_proc.owned_pids(var_a, "fb", script), [])
            # 两个数据目录共用同一脚本：另一目录不得认领
            self.assertEqual(dash_proc.owned_pids(var_b, "fb", script), [])
            # 正确 meta 可认领，且删掉 pid 文件后身份可恢复
            dash_proc.write_proc_meta(var_a, "fb", p2.pid, script)
            self.assertEqual(dash_proc.owned_pids(var_a, "fb", script), [p2.pid])
            os.unlink(os.path.join(var_a, "fb.pid"))
            self.assertEqual(dash_proc.recover_identity(var_a, "fb", script), p2.pid)
            self.assertTrue(os.path.isfile(os.path.join(var_a, "fb.pid")))
        finally:
            dash_proc.terminate_pids([p1.pid, p2.pid], timeout=2.0)
            for p in (p1, p2):
                try:
                    p.wait(timeout=3)
                except Exception:
                    p.kill()

    def test_sigterm_handler_closes_driver_and_group_cleanup(self):
        marker = os.path.join(self.tmp, "closed.txt")
        ready = os.path.join(self.tmp, "ready.txt")
        harness = os.path.join(self.tmp, "harness.py")
        child_script = os.path.join(self.tmp, "fakebrowser.py")
        with open(child_script, "w") as f:
            f.write("import subprocess,sys,time\n"
                    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                    "time.sleep(30)\n")
        with open(harness, "w") as f:
            f.write(
                "import os, subprocess, sys, time\n"
                "sys.path.insert(0, %r)\n"
                "import fb_render, dash_proc\n"
                "var = %r\n"
                "br = subprocess.Popen([sys.executable, %r], start_new_session=True)\n"
                "dash_proc.write_group_meta(var, 'obscura', br.pid)\n"
                "class D:\n"
                "    def close(self):\n"
                "        dash_proc.cleanup_group(var, 'obscura')\n"
                "        open(%r, 'w').write('closed')\n"
                "fb_render._register_driver(D())\n"
                "fb_render._install_stop_handlers()\n"
                "open(%r, 'w').write(str(br.pid))\n"
                "while True:\n"
                "    time.sleep(0.2)\n"
                % (os.path.join(ROOT, "app", "bin"), self.tmp,
                   child_script, marker, ready))
        env = dict(os.environ); env.pop("PYTHONPATH", None)
        proc = subprocess.Popen([sys.executable, harness], env=env,
                                start_new_session=True)
        browser_pid = None
        try:
            for _ in range(100):
                if os.path.isfile(ready):
                    break
                time.sleep(0.05)
            browser_pid = int(open(ready).read())
            proc.send_signal(15)
            proc.wait(timeout=5)
            self.assertTrue(os.path.isfile(marker), "driver.close not called on SIGTERM")
            # 浏览器进程组应已退出（可能变成僵尸，proc_start_ticks 视为 None 或已回收）
            deadline = time.time() + 3
            while time.time() < deadline:
                if dash_proc.proc_start_ticks(browser_pid) is None:
                    break
                time.sleep(0.05)
            self.assertIsNone(dash_proc.proc_start_ticks(browser_pid))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
            if browser_pid and dash_proc.proc_start_ticks(browser_pid) is not None:
                try:
                    os.killpg(browser_pid, 9)
                except OSError:
                    pass

    def test_main_start_with_missing_pid_keeps_instance_and_socket(self):
        appdir = os.path.join(self.tmp, "app")
        os.makedirs(appdir)
        os.symlink(os.path.join(ROOT, "app", "bin"), os.path.join(appdir, "bin"))
        os.symlink(os.path.join(ROOT, "app", "web"), os.path.join(appdir, "web"))
        etc = os.path.join(appdir, "etc")
        var = os.path.join(appdir, "var")
        os.makedirs(etc)
        os.makedirs(var)
        port = _free_port()
        with open(os.path.join(etc, "config.json"), "w") as f:
            json.dump({"fb_enabled": False, "admin_password": "pw123456"}, f)
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env.update({"TRIM_APPDEST": appdir, "TRIM_PKGVAR": var,
                    "TRIM_PKGETC": etc, "TRIM_SERVICE_PORT": str(port),
                    "TRIM_TEMP_LOGFILE": os.path.join(self.tmp, "msg.txt")})
        main = os.path.join(ROOT, "cmd", "main")
        proc_pid = None
        try:
            r = subprocess.run(["bash", main, "start"], env=env,
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr + open(
                os.path.join(var, "app.log")).read() if os.path.exists(
                os.path.join(var, "app.log")) else r.stderr)

            def status(port):
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/api/status" % port, timeout=3) as resp:
                    return json.loads(resp.read())

            body = status(port)
            proc_pid = body["pid"]
            sock = os.path.join(appdir, "app.sock")
            self.assertTrue(os.path.exists(sock))
            # 仅丢 PID 文件：重入 start 应恢复身份，不杀/不换运行中实例
            os.unlink(os.path.join(var, "app.pid"))
            r = subprocess.run(["bash", main, "start"], env=env,
                               capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(status(port)["pid"], proc_pid)
            self.assertTrue(os.path.exists(sock))
            self.assertEqual(dash_proc.recover_identity(
                var, "app", os.path.join(appdir, "bin", "dashboard.py")), proc_pid)
            # PID 与 meta 都丢：通过 /api/status 认领同一实例
            os.unlink(os.path.join(var, "app.pid"))
            os.unlink(os.path.join(var, "app.meta.json"))
            r = subprocess.run(["bash", main, "start"], env=env,
                               capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(status(port)["pid"], proc_pid)
            self.assertTrue(os.path.exists(sock))
            # stop 清理干净
            subprocess.run(["bash", main, "stop"], env=env, timeout=20)
            deadline = time.time() + 5
            while time.time() < deadline and dash_proc.proc_start_ticks(proc_pid):
                time.sleep(0.1)
            self.assertIsNone(dash_proc.proc_start_ticks(proc_pid))
            self.assertFalse(os.path.exists(sock))
            self.assertFalse(os.path.exists(os.path.join(var, "app.meta.json")))
            proc_pid = None
        finally:
            if proc_pid and dash_proc.proc_start_ticks(proc_pid):
                dash_proc.terminate_pids([proc_pid], timeout=3.0)


class RendererAndToolingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ndash-rev2-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ensure_obscura_extracts_verified_archive_and_rejects_bad_meta(self):
        import tarfile
        app_dir = os.path.join(self.tmp, "app")
        obdir = os.path.join(app_dir, "obscura")
        os.makedirs(obdir)
        archive = os.path.join(obdir, "obscura-x86_64-linux.tar.gz")
        with tarfile.open(archive, "w:gz") as tf:
            for name in ("obscura", "obscura-worker"):
                data = ("#!/bin/sh\necho %s\n" % name).encode()
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o755
                tf.addfile(info, io.BytesIO(data))
            junk = b"x"
            info = tarfile.TarInfo("../escape")
            info.size = 1
            tf.addfile(info, io.BytesIO(junk))
        sha = fb_render._file_sha256(archive)
        with open(os.path.join(obdir, "build.json"), "w") as f:
            json.dump({"version": "0.2.9", "arch": "x86_64",
                       "archive": "obscura-x86_64-linux.tar.gz", "sha256": sha}, f)
        var = os.path.join(self.tmp, "var")
        prog = []
        with mock.patch.object(fb_render, "app_root_dir", return_value=app_dir), \
                mock.patch.object(fb_render, "host_arch", return_value="x86_64"):
            binp = fb_render.ensure_obscura(
                var, progress=lambda st, p: prog.append((st, p)))
            self.assertTrue(os.path.isfile(binp))
            self.assertTrue(os.access(binp, os.X_OK))
            self.assertTrue(os.path.isfile(os.path.join(var, "obscura", "obscura-worker")))
            self.assertFalse(os.path.exists(os.path.join(self.tmp, "escape")))
            self.assertIn("browser-ready", [p[0] for p in prog])
            # 快路径：已验证目录再次调用无需重新解包
            prog.clear()
            fb_render.ensure_obscura(var, progress=lambda st, p: prog.append((st, p)))
            self.assertEqual(prog, [("browser-ready", 100)])
            # 架构不匹配明确报错
            with mock.patch.object(fb_render, "host_arch", return_value="aarch64"):
                with self.assertRaises(RuntimeError) as cm:
                    fb_render.ensure_obscura(var)
                self.assertIn("架构", str(cm.exception))
            # 摘要不匹配拒绝解包
            with open(archive, "ab") as f:
                f.write(b"tampered")
            os.unlink(os.path.join(var, "obscura", ".ready.json"))
            with self.assertRaises(RuntimeError) as cm:
                fb_render.ensure_obscura(var)
            self.assertIn("摘要", str(cm.exception))

    def test_font_dirs_includes_bundled_and_system_fonts(self):
        app_dir = os.path.join(self.tmp, "app")
        fonts = os.path.join(app_dir, "fonts")
        os.makedirs(fonts)
        with mock.patch.object(fb_render, "app_root_dir", return_value=app_dir):
            dirs = fb_render.font_dirs(None)
        self.assertIn(os.path.abspath(fonts), dirs)

    def test_obscura_driver_waiting_bad_ready_file_fails(self):
        # 假二进制直接退出：不等满 20 秒，立刻报错并回收进程
        fake = os.path.join(self.tmp, "obscura")
        with open(fake, "w") as f:
            f.write("#!/bin/sh\nexit 3\n")
        os.chmod(fake, 0o755)
        t0 = time.time()
        with self.assertRaises(RuntimeError):
            fb_render.ObscuraDriver(fake, "http://127.0.0.1/fb", 800, 600,
                                    os.path.join(self.tmp, "o.log"),
                                    var_dir=self.tmp)
        self.assertLess(time.time() - t0, 5.0)

    def test_old_signed_package_with_pycache_installs_and_preinstall_is_idempotent(self):
        sec, pub = neon_crypto.keypair()
        etc_dir = os.path.join(self.tmp, "etc")
        var_dir = os.path.join(self.tmp, "var")
        os.makedirs(etc_dir)
        neon_crypto.save_trusted_keys(etc_dir, [{
            "key_id": neon_crypto.key_id(pub), "name": "t",
            "public_key": neon_crypto.b64e(pub)}])
        payload = [("manifest.json", json.dumps({
            "id": "oldmod", "name": "old", "version": "1.0.0",
            "entry": "mod.py"}).encode()),
            ("mod.py", b"def get_payload(c):\n    return {'title': 'old'}\n"),
            ("__pycache__/mod.cpython-311.pyc", b"old-bytecode")]
        sig = neon_crypto.sign_package(payload, sec, "t")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for n, c in payload:
                z.writestr(n, c)
            z.writestr("signature.json", json.dumps(sig))
        data = buf.getvalue()
        ext = dash_modules.ExtModules(var_dir, etc_dir)
        manifest = ext.install(data, "oldmod.neon-dash")
        self.assertEqual(manifest["_verify"]["status"], "verified")
        mdir = os.path.join(ext.root, "oldmod")
        self.assertFalse(os.path.exists(os.path.join(mdir, "__pycache__")))
        ver = json.load(open(os.path.join(mdir, ".verify.json")))
        self.assertEqual(ver["pkg_digest"], neon_crypto.payload_digest(payload))
        # 预装同包两次：首次安装，第二次跳过，代次不再增加
        bundled = os.path.join(self.tmp, "bundled")
        os.makedirs(bundled)
        with open(os.path.join(bundled, "oldmod.neon-dash"), "wb") as f:
            f.write(data)
        var2 = os.path.join(self.tmp, "var2")
        ext2 = dash_modules.ExtModules(var2, etc_dir)
        gen0 = ext2._gen.get("oldmod", 0)
        ext2.preinstall(bundled)
        gen1 = ext2._gen.get("oldmod", 0)
        ext2.preinstall(bundled)
        gen2 = ext2._gen.get("oldmod", 0)
        self.assertEqual(gen1, gen0 + 1)
        self.assertEqual(gen2, gen1)
        # 非对象 signature.json 拒绝安装
        bad = io.BytesIO()
        with zipfile.ZipFile(bad, "w") as z:
            z.writestr("manifest.json", json.dumps({"id": "b1", "entry": "mod.py"}))
            z.writestr("mod.py", b"def get_payload(c): return {}")
            z.writestr("signature.json", "[]")
        with self.assertRaises(ValueError):
            ext.install(bad.getvalue(), "b1.neon-dash")

    def test_ext_modules_parallel_and_sparse_cpufreq(self):
        # 稀疏 cpufreq：3 核中 cpu1 缺失，仍应读到 cpu2
        stats = dash_stats.Stats(start_collector=False)
        stat = ("cpu  100 0 0 100 0 0 0 0 0 0\n"
                "cpu0 100 0 0 100 0 0 0 0 0 0\n"
                "cpu1 100 0 0 100 0 0 0 0 0 0\n"
                "cpu2 100 0 0 100 0 0 0 0 0 0\n")
        cpuinfo = "processor\t: 0\nprocessor\t: 1\nprocessor\t: 2\n"
        real_open = builtins.open

        def fake_open(path, *a, **kw):
            p = str(path)
            if p == "/proc/stat":
                return io.StringIO(stat)
            if p == "/proc/cpuinfo":
                return io.StringIO(cpuinfo)
            if p.endswith("cpu0/cpufreq/scaling_cur_freq"):
                return io.StringIO("2000000\n")
            if p.endswith("cpu2/cpufreq/scaling_cur_freq"):
                return io.StringIO("1800000\n")
            if p.startswith("/sys/class/hwmon"):
                raise OSError("no hwmon")
            raise OSError("not mocked: %s" % p)

        with mock.patch("builtins.open", side_effect=fake_open), \
                mock.patch("glob.glob", return_value=[]):
            cpu = stats._cpu()
        self.assertEqual(cpu["freqs"], [2000.0, 0.0, 1800.0])

        # /api/modules 并发拉取天气与各扩展：总耗时接近最慢一项而非串行求和
        etc = os.path.join(self.tmp, "etc2"); var = os.path.join(self.tmp, "var2")
        os.makedirs(etc); os.makedirs(var)
        ext = dash_modules.ExtModules(var, etc)
        for mid in ("slow-a", "slow-b", "slow-c"):
            mdir = os.path.join(ext.root, mid)
            os.makedirs(mdir)
            with open(os.path.join(mdir, "manifest.json"), "w") as f:
                json.dump({"id": mid, "entry": "mod.py", "version": "1"}, f)
            with open(os.path.join(mdir, "mod.py"), "w") as f:
                f.write("import time\ndef get_payload(c):\n"
                        "    time.sleep(0.35)\n"
                        "    return {'title': %r}\n" % mid)
        cfg = dash_config.Config(os.path.join(etc, "config.json"), var)
        cfg.update({"modules": {"calendar": False, "weather": True},
                    "ext_modules": {mid: {"enabled": True, "config": {}}
                                    for mid in ("slow-a", "slow-b", "slow-c")}})
        handler = type("Rh2", (dash_http.Handler,), {
            "config": cfg, "stats": dash_stats.Stats(start_collector=False),
            "var_dir": var, "etc_dir": etc, "ext": ext, "http_port": 0,
            "gateway_prefix": "", "web_root": os.path.join(ROOT, "app", "web")})
        srv = dash_http.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True); th.start()
        try:
            def slow_weather(c):
                time.sleep(0.35)
                return {"provider": "open-meteo", "city": "x", "current": {},
                        "daily": [], "error": ""}
            import http.client
            with mock.patch.object(dash_http.MODULES, "weather", side_effect=slow_weather):
                t0 = time.time()
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
                conn.request("GET", "/api/modules", headers={"Host": "127.0.0.1"})
                resp = conn.getresponse()
                body = json.loads(resp.read())
                elapsed = time.time() - t0
                conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(set((body["modules"].get("ext") or {}).keys()),
                             {"slow-a", "slow-b", "slow-c"})
            self.assertLess(elapsed, 0.95)   # 串行约需 1.4s
        finally:
            srv.shutdown(); srv.server_close()


class SettingsDraftNodeTests(unittest.TestCase):
    def test_settings_draft_js(self):
        js = os.path.join(ROOT, "tests", "test_settings_draft.js")
        env = dict(os.environ); env.pop("PYTHONPATH", None)
        r = subprocess.run(["node", js,
                            os.path.join(ROOT, "app/web/assets/settings.js")],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("ALL_OK", r.stdout)


if __name__ == "__main__":
    unittest.main()
