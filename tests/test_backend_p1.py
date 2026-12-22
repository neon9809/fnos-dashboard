#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""0.2.1 回归测试：配置并发/持久化、公开面脱敏、单采集者快照、模组缓存与相册原子写。

纯标准库 unittest，无需 pytest：
    python3 -m unittest discover -s tests -v
"""

import builtins
import http.client
import io
import json
import os
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app", "bin"))

import dash_config  # noqa: E402
import dash_http  # noqa: E402
import dash_modules  # noqa: E402
import dash_stats  # noqa: E402


class ConfigConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ndash-cfg-")
        self.etc = os.path.join(self.tmp, "etc", "config.json")
        self.var = os.path.join(self.tmp, "var")
        os.makedirs(os.path.dirname(self.etc), exist_ok=True)
        os.makedirs(self.var, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_reload_does_not_overwrite_concurrent_update(self):
        with open(self.etc, "w", encoding="utf-8") as f:
            json.dump({"theme": "midnight"}, f)
        cfg = dash_config.Config(self.etc, self.var)
        entered = threading.Event()
        release = threading.Event()
        orig_load = cfg._load

        def slow_load():
            data = orig_load()
            entered.set()
            release.wait(3)
            return data

        cfg._load = slow_load
        t = threading.Thread(target=cfg.reload)
        t.start()
        self.assertTrue(entered.wait(2))
        ok, err = cfg.update({"theme": "solar"})
        self.assertTrue(ok, err)
        release.set()
        t.join(3)
        self.assertEqual(cfg.get()["theme"], "solar")
        with open(self.etc, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["theme"], "solar")

    def test_var_override_does_not_clobber_writable_etc(self):
        with open(self.etc, "w", encoding="utf-8") as f:
            json.dump({"theme": "solar"}, f)
        with open(os.path.join(self.var, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"theme": "graphite"}, f)
        cfg = dash_config.Config(self.etc, self.var)
        self.assertEqual(cfg.get()["theme"], "solar")

    def test_partial_nested_update_preserves_siblings(self):
        cfg = dash_config.Config(self.etc, self.var)
        ok, err = cfg.update({"cards": {"cpu": False}, "modules": {"weather": True}})
        self.assertTrue(ok, err)
        cur = cfg.get()
        self.assertFalse(cur["cards"]["cpu"])
        self.assertTrue(cur["cards"]["memory"])
        self.assertTrue(cur["cards"]["disk"])
        self.assertTrue(cur["modules"]["weather"])
        self.assertTrue(cur["modules"]["calendar"])

    def test_write_failure_does_not_commit_memory_or_report_ok(self):
        cfg = dash_config.Config(self.etc, self.var)
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            ok, err = cfg.update({"theme": "solar"})
        self.assertFalse(ok)
        self.assertTrue(err)
        self.assertEqual(cfg.get()["theme"], "midnight")

    def test_concurrent_ext_toggle_keeps_both(self):
        cfg = dash_config.Config(self.etc, self.var)
        barrier = threading.Barrier(2)

        def toggle(mid):
            barrier.wait(2)
            orig_get = cfg.get

            def synced_get():
                val = orig_get()
                time.sleep(0.05)
                return val

            cfg.get = synced_get
            try:
                cfg.set_ext_enabled(mid, True)
            finally:
                cfg.get = orig_get

        t1 = threading.Thread(target=toggle, args=("mod-a",))
        t2 = threading.Thread(target=toggle, args=("mod-b",))
        t1.start()
        t2.start()
        t1.join(3)
        t2.join(3)
        ext = cfg.get()["ext_modules"]
        self.assertTrue(ext.get("mod-a", {}).get("enabled"))
        self.assertTrue(ext.get("mod-b", {}).get("enabled"))


class _UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class HttpBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ndash-http-")
        self.etc = os.path.join(self.tmp, "etc", "config.json")
        self.var = os.path.join(self.tmp, "var")
        os.makedirs(os.path.dirname(self.etc), exist_ok=True)
        os.makedirs(self.var, exist_ok=True)
        self.cfg = dash_config.Config(self.etc, self.var)
        self.cfg.update({"admin_password": "test-admin-pw"})
        self.admin_headers = {"X-Admin-Token": self.cfg._admin_token()
                              if hasattr(self.cfg, "_admin_token") else ""}
        import hashlib as _hl
        self.admin_headers = {"X-Admin-Token": _hl.sha256(
            ("fnos-dashboard-admin:v1:test-admin-pw").encode()).hexdigest()}
        self.ext = dash_modules.ExtModules(self.var, os.path.dirname(self.etc))

        handler = type("TestHandler", (dash_http.Handler,), {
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
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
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
        conn.close()
        if raw:
            return resp.status, data
        return resp.status, json.loads(data.decode("utf-8"))

    def test_public_config_never_exposes_schema_password_or_ext_secrets(self):
        mdir = os.path.join(self.ext.root, "custom-mod")
        os.makedirs(mdir)
        with open(os.path.join(mdir, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({
                "id": "custom-mod", "name": "Custom", "version": "1.0.0",
                "entry": "mod.py",
                "config_schema": [
                    {"field": "passcode", "type": "password"},
                    {"field": "cookie", "type": "password"},
                    {"field": "note", "type": "text"},
                ],
            }, f)
        with open(os.path.join(mdir, "mod.py"), "w") as f:
            f.write("def get_payload(c):\n    return {'title': 'x'}\n")
        self.cfg.update({"ext_modules": {"custom-mod": {
            "enabled": True,
            "config": {"passcode": "p@ss-123", "cookie": "sess=abc", "note": "hi"},
        }}})
        self.cfg.update({"qweather_key": "qw-secret"})

        for path in ("/api/config", "/api/status"):
            st, body = self._req("GET", path)
            self.assertEqual(st, 200)
            self.assertNotIn("p@ss-123", json.dumps(body))
            self.assertNotIn("sess=abc", json.dumps(body))
            self.assertNotIn("qw-secret", json.dumps(body))

        st, admin_body = self._req("GET", "/api/settings", admin=False)
        self.assertEqual(st, 403)
        self.assertFalse(admin_body.get("ok"))
        st, admin_body = self._req("GET", "/api/settings")
        self.assertEqual(st, 200)
        conf = admin_body["config"]["ext_modules"]["custom-mod"]["config"]
        self.assertEqual(conf["passcode"], dash_http.Handler.MASK)
        self.assertEqual(conf["cookie"], dash_http.Handler.MASK)
        self.assertEqual(conf["note"], "hi")
        self.assertEqual(admin_body["config"]["qweather_key"], dash_http.Handler.MASK)

    def test_loopback_is_not_admin_without_token_and_unix_self_peer_rejected(self):
        # TCP 回环不是管理员：无令牌访问管理接口必须 403
        st, body = self._req("POST", "/api/ext/enable", {"id": "x", "enabled": True},
                             admin=False)
        self.assertEqual(st, 403)
        # Unix socket：本应用自身 euid 连接伪造 X-Trim-Isadmin 不得被当成网关管理员
        h = dash_http.Handler.__new__(dash_http.Handler)
        h.server = type("S", (), {"address_family": socket.AF_UNIX})()
        h.request = object()
        h.server.peers = {id(h.request): (1234, os.geteuid(), os.getegid())}
        h.headers = {"X-Trim-Isadmin": "true"}
        self.assertFalse(h._via_gateway())
        # 显式 UID 白名单：非白名单 UID 拒绝；无对端凭据默认拒绝；白名单内允许
        old_uid = os.environ.get("TRIM_GATEWAY_UID")
        os.environ["TRIM_GATEWAY_UID"] = "424242"
        dash_http._GATEWAY_UIDS = None
        try:
            h.server.peers = {id(h.request): (1234, 65534, os.getegid())}
            self.assertFalse(h._via_gateway())
            h.server.peers = {id(h.request): (1234, 424242, os.getegid())}
            self.assertTrue(h._via_gateway())
            h.server.peers = {}
            self.assertFalse(h._via_gateway())
        finally:
            if old_uid is None:
                os.environ.pop("TRIM_GATEWAY_UID", None)
            else:
                os.environ["TRIM_GATEWAY_UID"] = old_uid
            dash_http._GATEWAY_UIDS = None

    def test_login_non_ascii_password_no_typeerror(self):
        ok, err = self.cfg.update({"admin_password": "密码密码123"})
        self.assertTrue(ok, err)
        st, body = self._req("POST", "/api/login", {"password": "错误密码123"})
        self.assertEqual(st, 403)
        self.assertFalse(body["ok"])
        st, body = self._req("POST", "/api/login", {"password": "密码密码123"})
        self.assertEqual(st, 200)
        self.assertTrue(body["ok"])

    def test_photo_upload_failure_keeps_old_and_delete_failure_reports(self):
        pdir = os.path.join(self.var, "photos")
        os.makedirs(pdir)
        old_path = os.path.join(pdir, "current.jpg")
        old = b"\xff\xd8\xff" + b"OLD"
        with open(old_path, "wb") as f:
            f.write(old)

        # 新图已写入临时文件，但原子替换失败：旧图必须原样保留，临时文件清理
        with mock.patch.object(dash_http.fb_native, "photo_upload_error", return_value=""), \
                mock.patch("os.replace", side_effect=OSError("disk full")) as replace:
            st, body = self._req("POST", "/api/photos/upload?ext=jpg",
                                 body=b"\xff\xd8\xffNEW")
        replace.assert_called_once()
        self.assertFalse(body.get("ok"))
        with open(old_path, "rb") as f:
            self.assertEqual(f.read(), old)
        self.assertEqual(os.listdir(pdir), ["current.jpg"])

        with mock.patch("os.unlink", side_effect=OSError("permission denied")):
            st, body = self._req("DELETE", "/api/photos/current")
        self.assertFalse(body.get("ok"))

    def test_ext_enable_atomic_via_http(self):
        self.ext._payload.clear()
        for mid in ("mod-a", "mod-b"):
            mdir = os.path.join(self.ext.root, mid)
            os.makedirs(mdir)
            with open(os.path.join(mdir, "manifest.json"), "w") as f:
                json.dump({"id": mid, "name": mid, "version": "1.0.0"}, f)
        results = []
        barrier = threading.Barrier(2)

        def call(mid):
            barrier.wait(2)
            results.append(self._req("POST", "/api/ext/enable",
                                     {"id": mid, "enabled": True}))

        t1 = threading.Thread(target=call, args=("mod-a",))
        t2 = threading.Thread(target=call, args=("mod-b",))
        t1.start()
        t2.start()
        t1.join(3)
        t2.join(3)
        self.assertTrue(all(r[1].get("ok") for r in results))
        ext = self.cfg.get()["ext_modules"]
        self.assertTrue(ext["mod-a"]["enabled"])
        self.assertTrue(ext["mod-b"]["enabled"])

    def test_uninstall_config_write_failure_not_ok(self):
        mdir = os.path.join(self.ext.root, "mod-a")
        os.makedirs(mdir)
        with open(os.path.join(mdir, "manifest.json"), "w") as f:
            json.dump({"id": "mod-a", "name": "mod-a", "version": "1.0.0"}, f)
        with mock.patch.object(self.cfg, "remove_ext",
                               return_value=(False, "disk full")):
            st, body = self._req("POST", "/api/ext/uninstall", {"id": "mod-a"})
        self.assertFalse(body.get("ok"))
        self.assertTrue(os.path.isdir(mdir))   # 回滚：目录恢复


class StatsSemanticsTest(unittest.TestCase):
    def test_cpu_excludes_guest_and_freq_fallback(self):
        stats = dash_stats.Stats(start_collector=False)
        stat_1 = (
            "cpu  100 0 0 100 0 0 0 0 100 0\n"
            "cpu0 100 0 0 100 0 0 0 0 100 0\n"
        )
        stat_2 = (
            "cpu  200 0 0 200 0 0 0 0 200 0\n"
            "cpu0 200 0 0 200 0 0 0 0 200 0\n"
        )
        cpuinfo = "processor\t: 0\nmodel name\t: Test CPU\n"
        reads = {"n": 0}

        real_open = builtins.open

        def fake_open(path, *a, **kw):
            p = str(path)
            if p == "/proc/stat":
                reads["n"] += 1
                return io.StringIO(stat_1 if reads["n"] == 1 else stat_2)
            if p == "/proc/cpuinfo":
                return io.StringIO(cpuinfo)
            if p.endswith("cpufreq/scaling_cur_freq"):
                return io.StringIO("2400000\n")
            if p.startswith("/sys/class/hwmon/") and p.endswith("name"):
                return io.StringIO("nvme\n")
            if p.startswith("/sys/class/hwmon/") and p.endswith("temp1_input"):
                return io.StringIO("45000\n")
            raise OSError("not mocked: %s" % p)

        with mock.patch("builtins.open", side_effect=fake_open), \
                mock.patch("glob.glob", side_effect=lambda pat: (
                    ["/sys/class/hwmon/hwmon0/temp1_input"]
                    if "temp*_input" in pat else [])), \
                mock.patch("os.path.exists", return_value=True):
            c1 = stats._cpu()
            c2 = stats._cpu()
            t = stats._temps()

        self.assertEqual(c2["usage"], 50.0)
        self.assertEqual(c2["cores"], [50.0])
        self.assertEqual(c2["freqs"], [2400.0])
        self.assertIsNone(t["cpu_temp"])
        self.assertEqual(t["sensors"][0]["chip"], "nvme")

    def test_snapshot_reads_do_not_advance_baselines(self):
        stats = dash_stats.Stats(start_collector=False)
        stats._sample_once()
        gen = stats.generation
        snap1 = stats.snapshot()
        snap2 = stats.snapshot()
        self.assertEqual(gen, stats.generation)
        self.assertEqual(snap1, snap2)


class ModuleCacheAndRunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ndash-mod-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_weather_key_and_value_published_together(self):
        mc = dash_modules.ModuleCache()
        cfg_a = {"weather_provider": "open-meteo", "weather_city": "北京"}
        cfg_b = {"weather_provider": "open-meteo", "weather_city": "上海"}
        entered_b = threading.Event()
        release_b = threading.Event()
        results = {}

        def fake_http(url, headers=None, timeout=8):
            if "geocoding" in url:
                city = "上海" if "%E4%B8%8A%E6%B5%B7" in url else "北京"
                return {"results": [{"name": city, "latitude": 31.2, "longitude": 121.5}]}
            if "上海" in results.get("seen", ""):
                pass
            return {"current": {"temperature_2m": 20, "weather_code": 0}, "daily": {}}

        orig_open = mc._open_meteo

        def slow_open(cfg, now):
            if cfg["weather_city"] == "上海":
                entered_b.set()
                release_b.wait(2)
            return orig_open(cfg, now)

        with mock.patch.object(mc, "_http_json", side_effect=fake_http), \
                mock.patch.object(mc, "_open_meteo", side_effect=slow_open):
            results["a"] = mc.weather(cfg_a)
            t = threading.Thread(target=lambda: results.setdefault("b", mc.weather(cfg_b)))
            t.start()
            self.assertTrue(entered_b.wait(2))
            mid = mc.weather(cfg_b)
            release_b.set()
            t.join(3)
        self.assertEqual(mid.get("city"), "上海")
        self.assertEqual(results["b"].get("city"), "上海")

    def test_ext_payload_cache_includes_config(self):
        ext = dash_modules.ExtModules(self.tmp, self.tmp)
        mdir = os.path.join(ext.root, "glm-plan")
        os.makedirs(mdir)
        with open(os.path.join(mdir, "manifest.json"), "w") as f:
            json.dump({"id": "glm-plan", "entry": "mod.py"}, f)
        with open(os.path.join(mdir, "mod.py"), "w") as f:
            f.write("import sys\n"
                    "def get_payload(c):\n"
                    "    return {'title': c.get('region', 'cn')}\n")
        calls = []
        real_popen = dash_modules.subprocess.Popen

        def spy_popen(cmd, *a, **kw):
            calls.append(cmd)
            return real_popen(cmd, *a, **kw)

        with mock.patch.object(dash_modules.subprocess, "Popen", side_effect=spy_popen):
            p1 = ext.payload("glm-plan", {"region": "cn"})
            p2 = ext.payload("glm-plan", {"region": "intl"})
            p3 = ext.payload("glm-plan", {"region": "intl"})
        self.assertEqual(p1.get("title"), "cn")
        self.assertEqual(p2.get("title"), "intl")
        self.assertEqual(p3.get("title"), "intl")
        self.assertEqual(len(calls), 2)
        for cmd in calls:
            self.assertNotIn("intl", " ".join(cmd))
            self.assertNotIn("cn", " ".join(cmd))


if __name__ == "__main__":
    unittest.main()
