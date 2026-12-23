#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Native display mode selection, transaction rollback, IPC and HTTP tests."""

import ctypes
import json
import os
import mmap
import shutil
import stat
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
import fb_render  # noqa: E402
import fb_kms  # noqa: E402
import fb_modes  # noqa: E402


def make_mode(clock, w, h, hs, he, ht, vs, ve, vt, flags=5, preferred=False, name=""):
    return fb_kms.Mode(clock, w, hs, he, ht, 0, h, vs, ve, vt, 0,
                       60, flags, fb_kms.DRM_MODE_TYPE_PREFERRED if preferred else 0, name)


# Real native list reported by libdrm on the HP i5-4590 + SONGZUO VGA panel.
PREFERRED = make_mode(83500, 1280, 800, 1352, 1480, 1680, 803, 809, 831, 5, True, "1280x800")
NATIVE_MODES = [
    PREFERRED,
    make_mode(79750, 1280, 768, 1344, 1472, 1664, 799, 803, 798, 5, False, "1280x768"),
    make_mode(74250, 1280, 720, 1328, 1440, 1650, 725, 730, 750, 5, False, "1280x720"),
    make_mode(65000, 1024, 768, 1048, 1184, 1344, 771, 777, 806, 10, False, "1024x768"),
    make_mode(46977, 1024, 576, 1040, 1144, 1272, 579, 584, 599, 5, False, "1024x576"),
    make_mode(40000, 800, 600, 840, 968, 1056, 601, 605, 628, 10, False, "800x600"),
    make_mode(36000, 800, 600, 824, 896, 1024, 601, 603, 625, 10, False, "800x600"),
    make_mode(31500, 848, 480, 864, 976, 1088, 486, 494, 517, 5, False, "848x480"),
    make_mode(25175, 640, 480, 656, 752, 800, 490, 492, 525, 10, False, "640x480"),
]
CURRENT_1024 = NATIVE_MODES[3]


class FakeFB:
    def __init__(self, w=1024, h=768):
        self.w, self.h, self.stride = w, h, w * 4
        self.frames = []
        self.closed = False

    def blit(self, data):
        self.frames.append(bytes(data))

    def close(self):
        self.closed = True


class FakeBuf:
    def __init__(self, fb_id, w, h):
        self.fb_id, self.w, self.h = fb_id, w, h
        self.writes = []
        self.closed = False

    def write_frame(self, data, width):
        self.writes.append((width, len(data)))

    def close(self):
        self.closed = True


class FakeSession:
    next_fb = 1000

    def __init__(self, device, connector_id, modes):
        self.device, self.connector_id = device, connector_id
        self.initial_mode = CURRENT_1024
        self.initial = fb_kms.DisplayState(CURRENT_1024, None, 777, 0, 0, 1024, 768)
        self.active = self.initial
        self.modes = modes
        self.applied = []
        self.restored = []
        self.restored_initial = 0
        self.closed = False
        self.fail_next_apply = None
        self.restore_fail_times = 0

    def list_modes(self):
        return list(self.modes)

    def capture_state(self):
        return self.active

    def apply_mode(self, mode):
        if self.fail_next_apply:
            exc, self.fail_next_apply = self.fail_next_apply, None
            raise exc
        fb = FakeBuf(FakeSession.next_fb, mode.hdisplay, mode.vdisplay)
        FakeSession.next_fb += 1
        st = fb_kms.DisplayState(mode, fb, fb.fb_id, 0, 0, mode.hdisplay, mode.vdisplay)
        self.active = st
        self.applied.append(mode)
        return st

    def restore_state(self, state):
        if self.restore_fail_times > 0:
            self.restore_fail_times -= 1
            raise RuntimeError("模拟恢复失败")
        self.restored.append(state)
        self.active = state

    def restore_initial(self):
        self.restore_state(self.initial)
        self.restored_initial += 1

    def write_frame(self, data, width):
        if self.active.buffer is None:
            raise AssertionError("missing active fake buffer")
        self.active.buffer.writes.append((width, len(data)))

    def cleanup_unused(self):
        pass

    def close(self):
        self.closed = True


class ControllerHarness:
    def __init__(self, tmp, test_seconds=0.12):
        self.fb = FakeFB()
        self.sessions = []
        self.modes = list(NATIVE_MODES)
        self.fail_session_apply = None

        def factory(device, cid):
            s = FakeSession(device, cid, self.modes)
            if self.fail_session_apply is not None:
                s.fail_next_apply = self.fail_session_apply
                self.fail_session_apply = None
            self.sessions.append(s)
            return s

        def probe():
            return [fb_kms.OutputInfo("/dev/dri/card1", 84, 1, 1, 49,
                                      CURRENT_1024, list(self.modes))]

        self.controller = fb_modes.DisplayController(
            self.fb, tmp, drm_factory=factory, probe=probe,
            test_seconds=test_seconds)


def native_token(modes, index):
    out = fb_kms.OutputInfo("/dev/dri/card1", 84, 1, 1, 49, CURRENT_1024, modes)
    return fb_kms.token_for_descriptor(fb_kms.make_descriptor(out, modes[index]))


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fb-modes-test-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_native_list_has_preferred_1280x800_and_distinct_800x600_tokens(self):
        h = ControllerHarness(self.tmp)
        payload = h.controller.list_payload()
        self.assertTrue(payload["ok"])
        native = [m for m in payload["modes"] if not m.get("system")]
        self.assertEqual(len(native), 9)
        self.assertEqual(native[0]["label"], "1280x800 @ 59.81Hz")
        self.assertTrue(native[0]["preferred"])
        self.assertEqual(payload["preferred_token"], native[0]["token"])
        t800 = [m["token"] for m in native if m["width"] == 800 and m["height"] == 600]
        self.assertEqual(len(t800), 2)
        self.assertNotEqual(t800[0], t800[1])
        self.assertFalse(hasattr(fb_kms, "PROFILES"))

    def test_timeout_restores_fallback_fb_and_previous_frame(self):
        h = ControllerHarness(self.tmp)
        c = h.controller
        w, height, gen = c.geometry()
        self.assertTrue(c.write_frame(bytes([7]) * (w * height * 4), gen))
        before_frame = bytes(c.frame)
        token = native_token(NATIVE_MODES, 0)
        r = c.test_token(token, seconds=0.12)
        self.assertTrue(r["ok"])
        self.assertEqual(c.kind, "drm")
        self.assertEqual(c.geometry()[:2], (1280, 800))
        gen2 = c.geometry()[2]
        self.assertTrue(c.write_frame(bytes([3]) * (1280 * 800 * 4), gen2))
        time.sleep(0.22)
        self.assertIsNone(c.pending)
        self.assertEqual(c.kind, "fb")
        self.assertEqual(c.geometry()[:2], (1024, 768))
        self.assertEqual(bytes(c.frame), before_frame)
        self.assertTrue(h.sessions[0].closed)

    def test_cancel_stops_timer_and_does_not_roll_back_twice(self):
        h = ControllerHarness(self.tmp)
        c = h.controller
        token = native_token(NATIVE_MODES, 0)
        self.assertTrue(c.test_token(token, seconds=0.2)["ok"])
        s = h.sessions[0]
        self.assertTrue(c.cancel()["ok"])
        self.assertEqual(c.kind, "fb")
        time.sleep(0.25)
        self.assertEqual(c.kind, "fb")
        self.assertEqual(s.restored_initial, 1)
        self.assertIsNone(c.pending)

    def test_confirm_stops_timer_then_next_test_rolls_back_to_confirmed_mode(self):
        h = ControllerHarness(self.tmp)
        c = h.controller
        t1 = native_token(NATIVE_MODES, 0)
        self.assertTrue(c.test_token(t1, seconds=0.12)["ok"])
        s = h.sessions[0]
        committed = c.commit_pending()
        self.assertTrue(committed["ok"])
        desc1 = committed["descriptor"]
        self.assertEqual(desc1["timing"], PREFERRED.timing())
        time.sleep(0.2)
        self.assertEqual(c.kind, "drm")
        self.assertEqual(c.mode.timing(), PREFERRED.timing())

        # Second test selects another native mode, then cancels back to preferred.
        t2 = native_token(NATIVE_MODES, 2)  # 1280x720 native
        self.assertTrue(c.test_token(t2, seconds=0.5)["ok"])
        self.assertEqual(c.geometry()[:2], (1280, 720))
        self.assertTrue(c.cancel()["ok"])
        self.assertEqual(c.kind, "drm")
        self.assertEqual(c.mode.timing(), PREFERRED.timing())
        # The restored buffer is the first confirmed test buffer, not the 720p test buffer.
        self.assertEqual(c.drm.active.buffer.w, 1280)
        self.assertEqual(c.drm.active.buffer.h, 800)

    def test_system_test_from_committed_drm_timeout_restores_drm_mode(self):
        h = ControllerHarness(self.tmp)
        c = h.controller
        self.assertTrue(c.test_token(native_token(NATIVE_MODES, 0), seconds=0.5)["ok"])
        self.assertTrue(c.commit_pending()["ok"])
        s = h.sessions[0]
        self.assertTrue(c.test_token(fb_modes.SYSTEM_TOKEN, seconds=0.12)["ok"])
        self.assertEqual(c.kind, "fb")
        time.sleep(0.22)
        self.assertEqual(c.kind, "drm")
        self.assertEqual(c.mode.timing(), PREFERRED.timing())
        self.assertIsNotNone(s.active.buffer)

    def test_unknown_or_stale_token_never_reaches_modeset(self):
        h = ControllerHarness(self.tmp)
        c = h.controller
        stale = native_token(NATIVE_MODES, 0)
        h.modes = list(NATIVE_MODES[1:])
        r = c.test_token(stale, seconds=0.2)
        self.assertFalse(r["ok"])
        self.assertEqual(h.sessions, [])
        self.assertEqual(h.fb.frames, [])

    def test_apply_failure_rolls_back_and_closes_new_session(self):
        h = ControllerHarness(self.tmp)
        h.fail_session_apply = RuntimeError("驱动拒绝测试 mode")
        r = h.controller.test_token(native_token(NATIVE_MODES, 0), seconds=0.2)
        self.assertFalse(r["ok"])
        self.assertIn("驱动拒绝", r["error"])
        self.assertEqual(h.controller.kind, "fb")
        self.assertIsNone(h.controller.pending)
        self.assertTrue(h.sessions[0].closed)

    def test_generation_mismatch_drops_stale_frame(self):
        h = ControllerHarness(self.tmp)
        c = h.controller
        _, _, gen = c.geometry()
        self.assertTrue(c.test_token(native_token(NATIVE_MODES, 0), seconds=1)["ok"])
        self.assertFalse(c.write_frame(bytes(1024 * 768 * 4), gen))
        self.assertTrue(c.cancel()["ok"])
        c.close()
        self.assertTrue(h.fb.closed)

    def test_saved_native_mode_applies_on_startup_and_falls_back_when_missing(self):
        desc = fb_kms.make_descriptor(
            fb_kms.OutputInfo("/dev/dri/card1", 84, 1, 1, 49, CURRENT_1024, NATIVE_MODES), PREFERRED)
        h = ControllerHarness.__new__(ControllerHarness)
        h.fb = FakeFB()
        h.sessions = []
        h.modes = list(NATIVE_MODES)

        def factory(device, cid):
            s = FakeSession(device, cid, h.modes)
            h.sessions.append(s)
            return s

        def probe():
            return [fb_kms.OutputInfo("/dev/dri/card1", 84, 1, 1, 49, CURRENT_1024, list(h.modes))]

        c1 = fb_modes.DisplayController(h.fb, self.tmp, drm_factory=factory, probe=probe,
                                        saved_mode=desc)
        self.assertEqual(c1.kind, "drm")
        self.assertEqual(c1.mode.timing(), PREFERRED.timing())
        c1.close()

        h2_modes = []
        c2 = fb_modes.DisplayController(
            FakeFB(), self.tmp,
            drm_factory=lambda d, cid: FakeSession(d, cid, h2_modes),
            probe=lambda: [], saved_mode=desc)
        self.assertEqual(c2.kind, "fb")
        self.assertIn("回退", c2.last_error)
        c2.close()

    def test_ipc_socket_permissions_and_roundtrip(self):
        h = ControllerHarness(self.tmp)
        srv = fb_modes.DisplayControlServer(h.controller)
        srv.start()
        try:
            path = fb_modes.socket_path(self.tmp)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            lst = fb_modes.call_display(self.tmp, "list")
            self.assertTrue(lst["ok"])
            token = native_token(NATIVE_MODES, 0)
            t = fb_modes.call_display(self.tmp, "test", token=token)
            self.assertTrue(t["ok"])
            st = fb_modes.call_display(self.tmp, "status")
            self.assertIsNotNone(st["status"]["pending"])
            self.assertTrue(fb_modes.call_display(self.tmp, "cancel")["ok"])
            self.assertFalse(fb_modes.call_display(self.tmp, "bogus")["ok"])
        finally:
            srv.close()
            h.controller.close()
        self.assertFalse(os.path.exists(fb_modes.socket_path(self.tmp)))


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fb-config-test-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_descriptor_validation_persistence_and_privacy(self):
        out = fb_kms.OutputInfo("/dev/dri/card1", 84, 1, 1, 49, CURRENT_1024, NATIVE_MODES)
        desc = fb_kms.make_descriptor(out, PREFERRED)
        cfg_path = os.path.join(self.tmp, "etc", "config.json")
        cfg = dash_config.Config(cfg_path, os.path.join(self.tmp, "var"))
        # Generic settings updates cannot bypass the test/confirm flow.
        ok, _ = cfg.update({"fb_output_mode": desc})
        self.assertFalse(ok)
        ok, err = cfg.update({"fb_output_mode": desc}, allow_fb_mode=True)
        self.assertTrue(ok, err)
        self.assertEqual(cfg.get()["fb_output_mode"], desc)
        self.assertNotIn("fb_output_mode", dash_config.public_config(cfg.get()))
        self.assertFalse(dash_http.fb_restart_needed({}, {"fb_output_mode": desc}))

        bad_values = [
            {"clock": 83500},  # never accept raw custom modelines in config
            dict(desc, timing=desc["timing"][:-1]),
            dict(desc, device="/dev/dri/../../etc/passwd"),
            dict(desc, connector_type=True),
        ]
        for bad in bad_values:
            ok, _ = cfg.update({"fb_output_mode": bad}, allow_fb_mode=True)
            self.assertFalse(ok)
        self.assertEqual(cfg.get()["fb_output_mode"], desc)
        ok, _ = cfg.update({"fb_output_mode": None}, allow_fb_mode=True)
        self.assertTrue(ok)

    def test_corrupt_persisted_descriptor_is_sanitized_to_none(self):
        etc = os.path.join(self.tmp, "config.json")
        var = os.path.join(self.tmp, "var")
        cfg = dash_config.Config(etc, var)
        with open(etc, "w", encoding="utf-8") as f:
            json.dump(dict(cfg.get(), fb_output_mode={"timing": [1, 2]}), f)
        cfg2 = dash_config.Config(etc, var)
        self.assertIsNone(cfg2.get()["fb_output_mode"])


class HttpModeEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fb-http-test-")
        self.cfg = dash_config.Config(os.path.join(self.tmp, "etc", "config.json"),
                                      os.path.join(self.tmp, "var"))
        self.sent = []
        self.h = dash_http.Handler.__new__(dash_http.Handler)
        self.h.var_dir = self.tmp
        self.h.config = self.cfg
        self.h.ext = type("Ext", (), {"installed_ids": lambda self: []})()
        self.h._read_json = lambda: {}
        self.h._send_json = lambda code, obj: self.sent.append((code, obj))
        self.h._deny_local_only = lambda: self.sent.append((403, {"ok": False, "error": "denied"}))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_unauthenticated_mode_posts_are_denied(self):
        for path in ("/api/fb/mode/test", "/api/fb/mode/confirm", "/api/fb/mode/cancel"):
            self.h.path = path
            with mock.patch.object(self.h, "_is_admin", return_value=False), \
                    mock.patch.object(fb_modes, "call_display") as call:
                self.h.do_POST()
                call.assert_not_called()
            self.assertEqual(self.sent[-1][0], 403)

    def test_confirm_failure_rolls_back_config_file_and_does_not_restart(self):
        self.h._is_admin = lambda: True
        desc = fb_kms.make_descriptor(
            fb_kms.OutputInfo("/dev/dri/card1", 84, 1, 1, 49, CURRENT_1024, NATIVE_MODES), PREFERRED)
        self.h.path = "/api/fb/mode/confirm"

        def fake_call(var_dir, cmd, timeout=5.0, **kw):
            if cmd == "status":
                return {"ok": True, "status": {"pending": {
                    "test_id": "abc123", "descriptor": desc}}}
            if cmd == "confirm":
                return {"ok": False, "error": "确认时已超时"}
            raise AssertionError(cmd)

        with mock.patch.object(fb_modes, "call_display", side_effect=fake_call), \
                mock.patch.object(self.h, "_fb_restart") as restart:
            self.h.do_POST()
            restart.assert_not_called()
        self.assertEqual(self.sent[-1][0], 409)
        self.assertIsNone(self.cfg.get()["fb_output_mode"])
        reloaded = dash_config.Config(self.cfg.path, os.path.join(self.tmp, "var"))
        self.assertIsNone(reloaded.get()["fb_output_mode"])

    def test_confirm_success_saves_only_after_ipc_commit(self):
        self.h._is_admin = lambda: True
        desc = fb_kms.make_descriptor(
            fb_kms.OutputInfo("/dev/dri/card1", 84, 1, 1, 49, CURRENT_1024, NATIVE_MODES), PREFERRED)
        self.h.path = "/api/fb/mode/confirm"
        order = []

        def fake_call(var_dir, cmd, timeout=5.0, **kw):
            order.append(cmd)
            if cmd == "status":
                return {"ok": True, "status": {"pending": {
                    "test_id": "abc123", "descriptor": desc}}}
            if cmd == "confirm":
                self.assertEqual(self.cfg.get()["fb_output_mode"], desc)
                return {"ok": True, "status": {}}
            raise AssertionError(cmd)

        with mock.patch.object(fb_modes, "call_display", side_effect=fake_call):
            self.h.do_POST()
        self.assertEqual(order, ["status", "confirm"])
        self.assertEqual(self.sent[-1][0], 200)
        self.assertEqual(self.sent[-1][1]["saved"], desc)


class _SessionLibFake:
    def __init__(self):
        self.master = False
        self.buffers = []
        self.calls = []
        self.closed_fd = False

    def open_card(self, path):
        return 55

    def close_card(self, fd):
        self.closed_fd = True

    def is_kms(self, fd):
        return True

    def list_connectors(self, fd):
        return [fb_kms.ConnectorInfo(84, 19, 1, 1, fb_kms.DRM_MODE_CONNECTED,
                                     list(NATIVE_MODES), [19])]

    def get_resource_crtcs(self, fd):
        return [49]

    def get_encoder(self, fd, eid):
        return (19, 49, 1)

    def get_crtc(self, fd, cid):
        return fb_kms.CrtcSnapshot(49, 777, 0, 0, 1024, 768, 1, CURRENT_1024)

    def is_master(self, fd):
        return self.master

    def set_master(self, fd):
        self.master = True

    def drop_master(self, fd):
        self.master = False

    def create_framebuffer(self, fd, w, h):
        buf = FakeBuf(900 + len(self.buffers), w, h)
        buf.closed = False
        self.buffers.append(buf)
        return buf

    def set_crtc(self, fd, crtc_id, fb_id, x, y, connector_id, mode):
        self.calls.append((crtc_id, fb_id, connector_id, mode))


class KmsSessionTests(unittest.TestCase):
    def test_native_modeset_rollback_commit_and_close_lifecycle(self):
        lib = _SessionLibFake()
        session = fb_kms.KmsSession("/dev/dri/card1", 84, lib=lib)
        self.assertEqual(session.active.fb_id, 777)
        st1 = session.apply_mode(PREFERRED)
        st2 = session.apply_mode(NATIVE_MODES[2])
        self.assertEqual(session.active.fb_id, st2.fb_id)
        # Roll back to st1 using the retained state/buffer reference.
        session.restore_state(st1)
        session.cleanup_unused()
        self.assertTrue(lib.buffers[1].closed)
        self.assertFalse(lib.buffers[0].closed)
        self.assertEqual(session.active.mode.timing(), PREFERRED.timing())
        session.apply_mode(NATIVE_MODES[3])
        session.close()
        self.assertTrue(lib.buffers[0].closed)
        self.assertTrue(lib.closed_fd)
        self.assertFalse(lib.master)
        self.assertEqual(lib.calls[-1][1], 777)  # restored initial fbcon framebuffer id
        self.assertEqual(lib.calls[-1][2], [84])

    def test_dumb_buffer_stride_writer_writes_exact_rows_in_anonymous_mmap(self):
        buf = object.__new__(fb_kms.DumbBuffer)
        buf.pitch, buf.size = 68, 68 * 4
        buf.mm = mmap.mmap(-1, buf.size)
        try:
            data = bytes(range(64)) * 2  # two rows of 64 bytes
            buf.write_frame(data, 16)
            self.assertEqual(buf.mm[0:64], data[:64])
            self.assertEqual(buf.mm[68:68 + 64], data[64:])
            self.assertEqual(bytes(buf.mm[64:68]), b"\x00" * 4)
            with self.assertRaises(fb_kms.KmsError):
                buf.write_frame(bytes(16 * 4 * 5), 16)
        finally:
            buf.mm.close()


class ConcurrentConfirmTests(unittest.TestCase):
    def test_two_simultaneous_confirms_cannot_roll_back_first_commit(self):
        tmp = tempfile.mkdtemp(prefix="fb-race-test-")
        try:
            cfg = dash_config.Config(os.path.join(tmp, "etc", "config.json"), os.path.join(tmp, "var"))
            desc = fb_kms.make_descriptor(
                fb_kms.OutputInfo("/dev/dri/card1", 84, 1, 1, 49, CURRENT_1024, NATIVE_MODES), PREFERRED)
            state = {"pending": {"test_id": "race123", "descriptor": desc}}
            active = [0, 0]

            def fake_call(var_dir, cmd, timeout=5.0, **kw):
                if cmd == "status":
                    active[0] += 1
                    active[1] = max(active)
                    time.sleep(0.03)
                    active[0] -= 1
                    p = dict(state["pending"]) if state["pending"] else None
                    return {"ok": True, "status": {"pending": p}}
                if cmd == "confirm":
                    time.sleep(0.02)
                    if state["pending"] and state["pending"]["test_id"] == kw.get("test_id"):
                        state["pending"] = None
                        return {"ok": True, "status": {}}
                    return {"ok": False, "error": "test already finished"}
                raise AssertionError(cmd)

            responses = []
            h = dash_http.Handler.__new__(dash_http.Handler)
            h.var_dir, h.config, h.path = tmp, cfg, "/api/fb/mode/confirm"
            h.ext = type("Ext", (), {"installed_ids": lambda self: []})()
            h._is_admin = lambda: True
            h._send_json = lambda code, obj: responses.append(code)
            with mock.patch.object(fb_modes, "call_display", side_effect=fake_call):
                threads = [threading.Thread(target=h.do_POST) for _ in range(2)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(5)
            self.assertFalse(any(t.is_alive() for t in threads))
            self.assertEqual(active[1], 1, "status/confirm requests must be serialized")
            self.assertEqual(sorted(responses), [200, 400])
            self.assertEqual(cfg.get()["fb_output_mode"], desc)
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


class ReviewRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fb-review-reg-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_same_geometry_rollback_restores_physical_frame_and_blocks_partial(self):
        h = ControllerHarness(self.tmp)
        c = h.controller
        # Test the two 800x600 native modes (same width/height, different timing).
        t56 = native_token(NATIVE_MODES, 6)
        self.assertTrue(c.test_token(t56, seconds=0.4)["ok"])
        time.sleep(0.03)
        self.assertTrue(c.cancel()["ok"])
        # Previous state was fb (1024x768), now test 800x600 then rollback to a
        # same-geometry DRM mode via a confirmed 800x600 baseline.
        c.close()

        h2 = ControllerHarness(self.tmp)
        c2 = h2.controller
        self.assertTrue(c2.test_token(native_token(NATIVE_MODES, 5), seconds=0.5)["ok"])
        self.assertTrue(c2.commit_pending()["ok"])
        s = h2.sessions[0]
        w, height, gen = c2.geometry()
        self.assertTrue(c2.write_frame(bytes([0x11]) * (w * height * 4), gen))
        before_frame = bytes(c2.frame)
        self.assertTrue(c2.test_token(t56, seconds=0.08)["ok"])
        time.sleep(0.16)
        self.assertIsNone(c2.pending)
        self.assertEqual(c2.kind, "drm")
        self.assertIs(c2.drm.active.buffer, s.active.buffer)
        # Partial frame must be rejected until a full frame lands in this generation.
        self.assertFalse(c2.write_frame(bytes(80 * 4 * 10), c2.geometry()[2]))
        self.assertTrue(fb_render.allow_partial(0, False, 3, 3))
        self.assertFalse(fb_render.allow_partial(0, False, 3, 2))
        self.assertFalse(fb_render.allow_partial(90, False, 3, 3))
        c2.close()

    def test_rollback_failure_blocks_confirm_and_preserves_deadline(self):
        h = ControllerHarness(self.tmp)
        c = h.controller
        self.assertTrue(c.test_token(native_token(NATIVE_MODES, 0), seconds=0.5)["ok"])
        self.assertTrue(c.commit_pending()["ok"])
        s = h.sessions[0]
        self.assertTrue(c.test_token(native_token(NATIVE_MODES, 2), seconds=0.4)["ok"])
        s.restore_fail_times = 10
        before_deadline = c.pending["deadline_mono"]
        self.assertFalse(c.cancel()["ok"])
        self.assertTrue(c.pending["rolling_back"])
        self.assertEqual(c.pending["deadline_mono"], before_deadline)
        self.assertFalse(c.commit_pending()["ok"])
        self.assertTrue(c.timer is not None and c.timer.is_alive())
        time.sleep(0.08)
        self.assertIsNotNone(c.pending)
        self.assertTrue(c.pending["rolling_back"])
        s.restore_fail_times = 0
        self.assertTrue(c.cancel()["ok"])
        self.assertIsNone(c.pending)
        c.close()

    def test_stop_requested_during_startup_saved_mode_is_not_swallowed(self):
        desc = fb_kms.make_descriptor(
            fb_kms.OutputInfo("/dev/dri/card1", 84, 1, 1, 49, CURRENT_1024, NATIVE_MODES), PREFERRED)

        def aborting_probe():
            raise fb_render._StopRequested()

        with self.assertRaises(fb_render._StopRequested):
            fb_modes.DisplayController(FakeFB(), self.tmp, probe=aborting_probe, saved_mode=desc)

    def test_repeated_restore_failure_eventually_force_falls_back_to_fb0(self):
        h = ControllerHarness(self.tmp)
        c = h.controller
        self.assertTrue(c.test_token(native_token(NATIVE_MODES, 0), seconds=0.5)["ok"])
        s = h.sessions[0]
        s.restore_fail_times = 20
        for attempt in range(3):
            self.assertFalse(c.cancel()["ok"])
            self.assertIsNotNone(c.pending)
            self.assertTrue(c.pending["rolling_back"])
        self.assertTrue(c.cancel()["ok"])
        self.assertIsNone(c.pending)
        self.assertEqual(c.kind, "fb")
        self.assertIsNone(c.drm)
        self.assertTrue(s.closed)
        self.assertFalse(c.commit_pending()["ok"])
        c.close()

    def test_wall_clock_jump_does_not_change_timeout(self):
        h = ControllerHarness(self.tmp)
        c = h.controller
        self.assertTrue(c.test_token(native_token(NATIVE_MODES, 0), seconds=0.5)["ok"])
        future_wall = time.time() + 86400
        with mock.patch("fb_modes.time.time", return_value=future_wall):
            self.assertTrue(c.commit_pending()["ok"])
        c.close()

    def test_render_size_limit_rejected_before_session_or_modeset(self):
        h = ControllerHarness(self.tmp)
        huge = make_mode(300000, 5120, 1440, 5200, 5400, 5600, 1443, 1448, 1500, 5, False, "5120x1440")
        h.modes.append(huge)
        token = native_token(h.modes, len(h.modes) - 1)
        payload = h.controller.list_payload()
        item = [m for m in payload["modes"] if m["token"] == token][0]
        self.assertFalse(item["supported"])
        self.assertNotEqual(h.controller.list_payload()["preferred_token"], token)
        r = h.controller.test_token(token, seconds=0.2)
        self.assertFalse(r["ok"])
        self.assertIn("渲染器不支持", r["error"])
        self.assertEqual(h.sessions, [])
        self.assertEqual(h.fb.frames, [])

    def test_saved_mode_loaded_directly_from_config_json(self):
        desc = fb_kms.make_descriptor(
            fb_kms.OutputInfo("/dev/dri/card1", 84, 1, 1, 49, CURRENT_1024, NATIVE_MODES), PREFERRED)
        path = os.path.join(self.tmp, "config.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"fb_output_mode": desc}, f)
        self.assertEqual(fb_modes.load_saved_mode_file(path), desc)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"fb_output_mode": {"clock": 83500}}, f)
        self.assertIsNone(fb_modes.load_saved_mode_file(path))

    def test_socket_dir_private_and_attacker_regular_file_not_unlinked(self):
        h = ControllerHarness(self.tmp)
        run_dir = fb_modes.run_dir_path(self.tmp)
        os.mkdir(run_dir, 0o755)
        path = fb_modes.socket_path(self.tmp)
        with open(path, "w") as f:
            f.write("not a socket")
        with self.assertRaises(PermissionError):
            fb_modes.DisplayControlServer(h.controller)
        self.assertTrue(os.path.isfile(path))
        os.unlink(path)
        srv = fb_modes.DisplayControlServer(h.controller)
        try:
            self.assertEqual(stat.S_IMODE(os.stat(run_dir).st_mode), 0o700)
        finally:
            srv.close()
            h.controller.close()

    def test_socket_refuses_second_live_server_without_unlinking_first(self):
        h = ControllerHarness(self.tmp)
        srv1 = fb_modes.DisplayControlServer(h.controller)
        srv1.start()
        try:
            h2 = ControllerHarness(self.tmp)
            with self.assertRaises(RuntimeError):
                fb_modes.DisplayControlServer(h2.controller)
            self.assertTrue(fb_modes.call_display(self.tmp, "status")["ok"])
            h2.controller.close()
        finally:
            srv1.close()
            h.controller.close()


class TopologyTests(unittest.TestCase):
    def test_active_clone_connectors_preserved_and_other_crtcs_not_stolen(self):
        # _active_connector_ids must include every active connector on the CRTC.
        lib = mock.Mock()
        c1 = fb_kms.ConnectorInfo(10, 101, 1, 1, 1, list(NATIVE_MODES), [101])
        c2 = fb_kms.ConnectorInfo(11, 102, 11, 1, 1, list(NATIVE_MODES), [102])
        lib.list_connectors.return_value = [c1, c2]
        lib.get_encoder.side_effect = lambda fd, eid: (eid, 49, 1) if eid in (101, 102) else (eid, 0, 0)
        self.assertEqual(fb_kms._active_connector_ids(lib, 5, 49), [10, 11])

        # Target connector has no current encoder; CRTC 7 is active on another
        # connector, CRTC 8 is idle. Only 8 may be selected.
        target = fb_kms.ConnectorInfo(20, 0, 1, 2, 1, list(NATIVE_MODES), [200])
        other = fb_kms.ConnectorInfo(21, 201, 11, 1, 1, list(NATIVE_MODES), [201])
        tlib = mock.Mock()
        tlib.list_connectors.return_value = [target, other]
        tlib.get_resource_crtcs.return_value = [7, 8]
        tlib.get_encoder.side_effect = lambda fd, eid: (
            (200, 0, 0b11) if eid == 200 else (201, 7, 1))
        tlib.get_crtc.side_effect = lambda fd, cid: fb_kms.CrtcSnapshot(
            cid, 0, 0, 0, 0, 0, 1 if cid == 7 else 0, NATIVE_MODES[0])
        self.assertEqual(fb_kms._find_crtc_id(tlib, 5, target), 8)

    def test_set_crtc_passes_full_connector_list_and_native_flags(self):
        seen = {}

        def fake_set_crtc(fd, crtc_id, fb_id, x, y, ids_ptr, count, mode_ptr):
            seen["ids"] = [ids_ptr[i] for i in range(count)]
            seen["count"] = count
            m = ctypes.cast(mode_ptr, ctypes.POINTER(fb_kms.DrmModeInfo)).contents
            seen["flags"] = m.flags
            seen["hs"] = m.hsync_start
            return 0

        lib = object.__new__(fb_kms.LibDrm)
        lib._drmModeSetCrtc = fake_set_crtc
        lib.set_crtc(5, 49, 1234, 0, 0, [84, 85], PREFERRED)
        self.assertEqual(seen, {"ids": [84, 85], "count": 2, "flags": 5, "hs": 1352})

    def test_probe_native_skips_unknown_type_zero_connector(self):
        fake_lib = mock.Mock()
        fake_lib.open_card.return_value = 9
        fake_lib.is_kms.return_value = True
        fake_lib.list_connectors.return_value = [
            fb_kms.ConnectorInfo(37, 36, 0, 1, fb_kms.DRM_MODE_CONNECTED, [NATIVE_MODES[5]], [36]),
            fb_kms.ConnectorInfo(84, 19, 1, 1, fb_kms.DRM_MODE_CONNECTED, [PREFERRED], [19]),
        ]
        fake_lib.get_encoder.return_value = (19, 49, 1)
        fake_lib.get_crtc.return_value = fb_kms.CrtcSnapshot(49, 777, 0, 0, 1024, 768, 1, CURRENT_1024)
        with mock.patch.object(fb_kms, "LibDrm", return_value=fake_lib), \
                mock.patch.object(fb_kms, "_card_paths", return_value=["/dev/dri/card0"]):
            outputs = fb_kms.probe_native()
        self.assertEqual([(o.connector_id, o.connector_type) for o in outputs], [(84, 1)])

    def test_closed_and_cross_connector_raise_kms_error(self):
        tmp = tempfile.mkdtemp(prefix="fnos-cross-")
        try:
            out1 = fb_kms.OutputInfo("/dev/dri/card1", 84, 1, 1, 49, CURRENT_1024, [PREFERRED])
            out2 = fb_kms.OutputInfo("/dev/dri/card1", 85, 11, 1, 50, CURRENT_1024, [NATIVE_MODES[2]])
            c = fb_modes.DisplayController(
                FakeFB(), tmp,
                drm_factory=lambda dev, cid: FakeSession(dev, cid, [PREFERRED, NATIVE_MODES[2]]),
                probe=lambda: [out1, out2],
                test_seconds=0.5,
            )
            try:
                tok1 = fb_kms.token_for_descriptor(fb_kms.make_descriptor(out1, PREFERRED))
                tok2 = fb_kms.token_for_descriptor(fb_kms.make_descriptor(out2, NATIVE_MODES[2]))
                self.assertTrue(c.test_token(tok1)["ok"])
                self.assertTrue(c.commit_pending()["ok"])
                r = c.test_token(tok2)
                self.assertFalse(r["ok"])
                self.assertIn("跟随系统", r["error"])
            finally:
                c.close()
            with self.assertRaises(fb_kms.KmsError):
                c.list_payload()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
