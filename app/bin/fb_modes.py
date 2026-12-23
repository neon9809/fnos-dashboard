# -*- coding: utf-8 -*-
"""Transactional native-mode controller and local Unix-socket IPC."""

import json
import os
import socket
import stat
import struct
import sys
import threading
import time
import uuid

import fb_kms

SYSTEM_TOKEN = "system"
MAX_MESSAGE = 65536


class DisplayUnavailable(RuntimeError):
    pass


def run_dir_path(var_dir):
    return os.path.join(os.path.abspath(var_dir), ".fb-run-%d" % os.geteuid())


def socket_path(var_dir):
    return os.path.join(run_dir_path(var_dir), "mode.sock")


def render_size_supported(mode):
    w, h = mode.hdisplay, mode.vdisplay
    return 240 <= w <= 4096 and 240 <= h <= 4096 and w * h <= 4096 * 2160


def ensure_private_run_dir(var_dir):
    run_dir = run_dir_path(var_dir)
    try:
        st = os.lstat(run_dir)
    except FileNotFoundError:
        os.mkdir(run_dir, 0o700)
        st = os.lstat(run_dir)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise PermissionError("显示控制目录不存在、不是目录或属主不是当前进程用户")
    os.chmod(run_dir, 0o700)
    return run_dir


def load_saved_mode_file(config_path):
    if not config_path:
        return None
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        desc = cfg.get("fb_output_mode") if isinstance(cfg, dict) else None
        return desc if fb_kms.valid_descriptor(desc) else None
    except (OSError, ValueError):
        return None


def preview_path(var_dir):
    return os.path.join(os.path.abspath(var_dir), "fb-preview-current.raw")


class DisplayController:
    def __init__(self, fb, var_dir, drm_factory=None, probe=None,
                 test_seconds=15.0, saved_mode=None):
        self.fb = fb
        self.var_dir = os.path.abspath(var_dir)
        self._drm_factory = drm_factory or (lambda device, cid: fb_kms.KmsSession(device, cid))
        self._probe = probe or fb_kms.probe_native
        self.test_seconds = float(test_seconds)
        self.lock = threading.RLock()
        self.drm = None
        self.kind = "fb"
        self.mode = None
        self.active_descriptor = None
        self.generation = 1
        self.frame = None
        self.full_ready = False
        self.pending = None
        self.timer = None
        self.notice = ""
        self.last_error = ""
        self.closed = False
        self._start_saved(saved_mode)

    # ---- geometry and frame writing (called by render thread) ----
    def _dims_locked(self):
        if self.kind == "drm" and self.drm and self.drm.active:
            st = self.drm.active
            return st.width, st.height
        return self.fb.w, self.fb.h

    def geometry(self):
        with self.lock:
            w, h = self._dims_locked()
            return w, h, self.generation

    def write_frame(self, data, generation):
        with self.lock:
            if self.closed or generation != self.generation:
                return False
            w, h = self._dims_locked()
            row = w * 4
            full = w * h * 4
            if row <= 0 or len(data) % row or len(data) > full:
                return False
            if len(data) < full and not self.full_ready:
                return False
            if self.kind == "drm":
                self.drm.write_frame(data, w)
            else:
                self.fb.blit(data)
            if self.frame is None or len(self.frame) != full:
                self.frame = bytearray(full)
            self.frame[:len(data)] = data
            self.full_ready = True
            return True

    # ---- native mode descriptors and status ----
    @staticmethod
    def _options_from_probe(outputs):
        by_token, items = {}, []
        for out in outputs:
            for mode in out.modes:
                desc = fb_kms.make_descriptor(out, mode)
                token = fb_kms.token_for_descriptor(desc)
                by_token[token] = (desc, out, mode)
                items.append({
                    "token": token, "label": mode.label(),
                    "width": mode.hdisplay, "height": mode.vdisplay,
                    "preferred": bool(mode.type & fb_kms.DRM_MODE_TYPE_PREFERRED),
                    "supported": render_size_supported(mode),
                    "system": False, "connector": out.label(),
                })
        return by_token, items

    def status_locked(self):
        w, h = self._dims_locked()
        label = self.mode.label() if (self.kind == "drm" and self.mode) else "%dx%d（fb 当前）" % (w, h)
        pending = None
        if self.pending:
            p = self.pending
            pending = {
                "test_id": p["test_id"], "token": p["token"], "label": p["label"],
                "deadline": p["deadline"],
                "remaining": max(0.0, round(p["deadline_mono"] - time.monotonic(), 2)),
                "rolling_back": bool(p.get("rolling_back")),
                "descriptor": p["descriptor"],
            }
        return {
            "backend": "drm" if self.kind == "drm" else "fbdev",
            "w": w, "h": h, "mode_label": label,
            "current_token": fb_kms.token_for_descriptor(self.active_descriptor)
                if self.active_descriptor else None,
            "pending": pending, "notice": self.notice, "error": self.last_error,
        }

    def status(self):
        with self.lock:
            return {"ok": True, "status": self.status_locked()}

    def list_payload(self):
        outputs = self._probe()
        with self.lock:
            if self.closed:
                raise fb_kms.KmsError("显示控制器已关闭")
            _by_token, items = self._options_from_probe(outputs)
            preferred = next((x["token"] for x in items
                              if x["preferred"] and x["supported"]), None)
            current_token = fb_kms.token_for_descriptor(self.active_descriptor) \
                if self.active_descriptor else None
            for item in items:
                item["current"] = bool(current_token and item["token"] == current_token)
            items.insert(0, {
                "token": SYSTEM_TOKEN, "label": "跟随系统（/dev/fb0 当前模式）",
                "preferred": False, "system": True, "current": self.kind == "fb" and not self.active_descriptor,
            })
            return {
                "ok": True, "modes": items, "preferred_token": preferred,
                "status": self.status_locked(),
            }

    # ---- transactions ----
    def _ensure_session(self, out):
        if self.drm is None:
            self.drm = self._drm_factory(out.device, out.connector_id)
        elif getattr(self.drm, "device", out.device) != out.device or self.drm.connector_id != out.connector_id:
            raise fb_kms.KmsError("请先恢复“跟随系统”后再切换到另一个显示接口")
        return self.drm

    def test_token(self, token, seconds=None):
        if not isinstance(token, str) or not token or len(token) > 128:
            return {"ok": False, "error": "模式标识无效"}
        outputs = self._probe()
        by_token, _items = self._options_from_probe(outputs)
        target_desc, target_mode, target_out, label = None, None, None, "跟随系统"
        if token != SYSTEM_TOKEN:
            found = by_token.get(token)
            if not found:
                return {"ok": False, "error": "该模式已不在显示器当前原生 mode 列表中，请刷新后重试"}
            target_desc, target_out, target_mode = found
            label = target_mode.label()

        if target_mode is not None and not render_size_supported(target_mode):
            return {"ok": False, "error": "渲染器不支持该原生分辨率（要求 240..4096 且总像素不超过 4096×2160）"}
        duration = float(seconds if seconds is not None else self.test_seconds)
        with self.lock:
            if self.closed:
                return {"ok": False, "error": "显示控制器已关闭"}
            try:
                if self.pending:
                    self._rollback_locked("开始新测试前已恢复上一次状态")
                before_kind = self.kind
                before_state = self.drm.capture_state() if (before_kind == "drm" and self.drm) else None
                before_desc = self.active_descriptor if before_kind == "drm" else None
                before_frame = bytearray(self.frame) if self.frame is not None else None
                p = {
                    "test_id": uuid.uuid4().hex[:12], "token": token, "label": label,
                    "descriptor": target_desc, "before_kind": before_kind,
                    "before_state": before_state, "before_descriptor": before_desc,
                    "before_frame": before_frame, "rolling_back": False,
                    "deadline": time.time() + duration,
                    "deadline_mono": time.monotonic() + duration,
                }
                self.pending = p
                if token == SYSTEM_TOKEN:
                    if self.kind == "drm" and self.drm:
                        self.drm.restore_initial()
                        self.kind, self.mode, self.active_descriptor = "fb", None, None
                        self.generation += 1
                        self.frame = None
                        self.full_ready = False
                else:
                    session = self._ensure_session(target_out)
                    session.apply_mode(target_mode)
                    self.kind, self.mode, self.active_descriptor = "drm", target_mode, target_desc
                    self.generation += 1
                    self.frame = None
                    self.full_ready = False
                self.last_error = ""
                self.notice = "正在测试 %s，%g 秒未确认将自动恢复" % (label, duration)
                self._schedule_locked(duration, update_deadline=True)
                return {"ok": True, "status": self.status_locked()}
            except Exception as exc:
                try:
                    self._rollback_locked("切换失败，已恢复原状态：%s" % exc)
                except Exception as rb_exc:
                    self.last_error = "切换失败且恢复异常：%s；恢复重试仍在进行" % rb_exc
                return {"ok": False, "error": str(exc), "status": self.status_locked()}

    def _schedule_locked(self, seconds, update_deadline=False):
        if self.timer:
            self.timer.cancel()
        pid = self.pending["test_id"] if self.pending else None
        if not pid:
            return
        delay = max(0.05, float(seconds))
        if update_deadline:
            self.pending["deadline"] = time.time() + delay
            self.pending["deadline_mono"] = time.monotonic() + delay
        t = threading.Timer(delay, self._on_timeout, args=(pid,))
        t.daemon = True
        self.timer = t
        t.start()

    def _on_timeout(self, test_id):
        with self.lock:
            if self.closed or not self.pending or self.pending["test_id"] != test_id:
                return
            if self.pending.get("rolling_back"):
                try:
                    self._rollback_locked("后台继续重试恢复原状态")
                except Exception as exc:
                    self.last_error = "恢复重试仍失败：%s" % exc
                return
            remaining = self.pending["deadline_mono"] - time.monotonic()
            if remaining > 0.05:
                self._schedule_locked(remaining, update_deadline=False)
                return
            try:
                self._rollback_locked("测试超时未确认，已自动恢复原分辨率")
            except Exception as exc:
                self.last_error = "超时恢复失败，正在重试：%s" % exc

    def _rollback_locked(self, message):
        if not self.pending:
            return
        if self.timer:
            self.timer.cancel()
            self.timer = None
        p = self.pending
        p["rolling_back"] = True
        try:
            if p["before_kind"] == "drm":
                if not self.drm:
                    raise RuntimeError("KMS 会话不存在，无法恢复测试前状态")
                self.drm.restore_state(p["before_state"])
                self.kind = "drm"
                self.mode = p["before_state"].mode
                self.active_descriptor = p["before_descriptor"]
                self.drm.cleanup_unused()
            else:
                if self.drm is not None:
                    if self.kind == "drm":
                        self.drm.restore_initial()
                    self.drm.close()
                    self.drm = None
                self.kind, self.mode, self.active_descriptor = "fb", None, None
        except Exception as exc:
            p["rollback_failures"] = int(p.get("rollback_failures") or 0) + 1
            self.last_error = str(exc)
            if p["rollback_failures"] >= 4:
                # Last-resort fallback: close DRM fd/drop master and release
                # created buffers so kernel lastclose/fbcon can reclaim display.
                session = self.drm
                self.drm = None
                if session is not None:
                    try:
                        session.close()
                    except Exception:
                        pass
                self.kind, self.mode, self.active_descriptor = "fb", None, None
                self.pending = None
                self.generation += 1
                self.frame = bytearray(p["before_frame"]) if p["before_frame"] is not None else None
                self.full_ready = False
                self.notice = "DRM 多次恢复失败，已释放 DRM 并回退到原 fb0 显示"
                if self.frame is not None and len(self.frame) == self.fb.w * self.fb.h * 4:
                    try:
                        self.fb.blit(self.frame)
                    except Exception:
                        pass
                return
            self.notice = "恢复原模式失败，2 秒后自动重试"
            self._schedule_locked(2.0, update_deadline=False)
            raise
        # If restoring fallback fb, also put the previous full frame back now;
        # next frame is still forced full because generation changes.
        if p["before_frame"] is not None:
            w, h = self._dims_locked()
            if len(p["before_frame"]) == w * h * 4:
                if self.kind == "fb":
                    self.fb.blit(p["before_frame"])
                else:
                    self.drm.write_frame(p["before_frame"], w)
        self.pending = None
        self.generation += 1
        self.frame = bytearray(p["before_frame"]) if p["before_frame"] is not None else None
        self.full_ready = False
        self.last_error = ""
        self.notice = message

    def cancel(self):
        with self.lock:
            if self.closed:
                return {"ok": False, "error": "显示控制器已关闭"}
            try:
                self._rollback_locked("已取消测试并恢复原分辨率")
            except Exception as exc:
                return {"ok": False, "error": "恢复失败，后台会继续重试：%s" % exc}
            return {"ok": True, "status": self.status_locked()}

    def commit_pending(self, test_id=None):
        with self.lock:
            if self.closed:
                return {"ok": False, "error": "显示控制器已关闭"}
            p = self.pending
            if not p or (test_id and p["test_id"] != test_id):
                return {"ok": False, "error": "测试已结束或已超时，请重新测试"}
            if p.get("rolling_back"):
                return {"ok": False, "error": "正在恢复原状态，不能确认测试结果"}
            if p["deadline_mono"] - time.monotonic() <= 0.05:
                try:
                    self._rollback_locked("确认前测试已超时，已自动恢复")
                except Exception:
                    pass
                return {"ok": False, "error": "确认时已超时，请重新测试"}
            if p["descriptor"] is None:
                if self.kind != "fb":
                    return {"ok": False, "error": "当前显示状态与待确认状态不一致"}
            elif self.kind != "drm" or not self.active_descriptor or \
                    self.active_descriptor != p["descriptor"]:
                return {"ok": False, "error": "当前显示状态与待确认状态不一致"}
            if self.timer:
                self.timer.cancel()
                self.timer = None
            descriptor = p["descriptor"]
            label = p["label"]
            self.pending = None
            if self.kind == "fb" and self.drm is not None:
                self.drm.close()
                self.drm = None
            elif self.kind == "drm" and self.drm is not None:
                self.drm.cleanup_unused()
            self.last_error = ""
            self.notice = "已保留输出模式：%s" % label
            return {"ok": True, "descriptor": descriptor, "status": self.status_locked()}

    def preview(self):
        with self.lock:
            if self.frame is None:
                return {"ok": False, "error": "尚无完整渲染帧"}
            w, h = self._dims_locked()
            if len(self.frame) != w * h * 4:
                return {"ok": False, "error": "渲染帧尺寸切换中"}
            path = preview_path(self.var_dir)
            tmp = "%s.tmp.%d" % (path, os.getpid())
            with open(tmp, "wb") as f:
                f.write(self.frame)
            os.replace(tmp, path)
            return {"ok": True, "path": path, "w": w, "h": h, "stride": w * 4}

    def _start_saved(self, saved_mode):
        if saved_mode is None:
            self.notice = "跟随系统当前显示模式"
            return
        if not fb_kms.valid_descriptor(saved_mode):
            self.last_error = "保存的分辨率描述无效，已忽略"
            return
        try:
            outputs = self._probe()
            by_token, _ = self._options_from_probe(outputs)
            found = None
            for out in outputs:
                if (out.device != saved_mode["device"] or
                        out.connector_type != saved_mode["connector_type"] or
                        out.connector_type_id != saved_mode["connector_type_id"]):
                    continue
                for mode in out.modes:
                    if render_size_supported(mode) and mode.timing() == list(saved_mode["timing"]):
                        found = (out, mode)
                        break
                if found:
                    break
            if not found:
                raise fb_kms.KmsError("保存的原生 mode 已不在当前显示器列表中")
            out, mode = found
            session = self._ensure_session(out)
            session.apply_mode(mode)
            self.kind, self.mode, self.active_descriptor = "drm", mode, saved_mode
            self.generation += 1
            self.notice = "已应用保存的原生模式：%s" % mode.label()
        except Exception as exc:
            self.last_error = "启动时应用保存的分辨率失败，已回退到系统 fb：%s" % exc
            self.notice = self.last_error
            if self.drm is not None:
                self.drm.close()
                self.drm = None
            self.kind, self.mode, self.active_descriptor = "fb", None, None

    def handle_command(self, req):
        cmd = req.get("cmd")
        if cmd == "list":
            return self.list_payload()
        if cmd == "status":
            return self.status()
        if cmd == "test":
            return self.test_token(req.get("token"))
        if cmd == "cancel":
            return self.cancel()
        if cmd == "confirm":
            return self.commit_pending(req.get("test_id"))
        if cmd == "preview":
            return self.preview()
        return {"ok": False, "error": "未知显示控制命令"}

    def close(self):
        with self.lock:
            if self.closed:
                return
            if self.pending:
                try:
                    self._rollback_locked("显示进程退出，已恢复测试前状态")
                except Exception:
                    pass
            self.closed = True
            if self.timer:
                self.timer.cancel()
                self.timer = None
            if self.drm is not None:
                self.drm.close()
                self.drm = None
        self.fb.close()


class DisplayControlServer:
    def __init__(self, controller):
        self.controller = controller
        ensure_private_run_dir(controller.var_dir)
        self.path = socket_path(controller.var_dir)
        if os.path.lexists(self.path):
            st = os.lstat(self.path)
            if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.geteuid():
                raise PermissionError("拒绝清理非本人创建或不是 socket 的控制路径")
            # Never unlink a live instance's socket; only clean stale sockets.
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.settimeout(0.2)
                probe.connect(self.path)
                active = True
            except OSError:
                active = False
            finally:
                probe.close()
            if active:
                raise RuntimeError("显示控制 socket 已被另一个活动进程占用")
            os.unlink(self.path)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o077)
        try:
            self.sock.bind(self.path)
            os.chmod(self.path, 0o600)
        except BaseException:
            self.sock.close()
            raise
        finally:
            os.umask(old_umask)
        self.sock.listen(8)
        self.sock.settimeout(0.5)
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="fb-display-ipc", daemon=True)

    def start(self):
        self.thread.start()

    @staticmethod
    def _peer_allowed(conn):
        if sys.platform.startswith("linux") and hasattr(socket, "SO_PEERCRED"):
            raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", raw)
            return uid in (0, os.geteuid())
        return True

    def _run(self):
        while not self.stop_event.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.settimeout(5.0)
                    if not self._peer_allowed(conn):
                        conn.sendall(b'{"ok": false, "error": "IPC permission denied"}\n')
                        continue
                    data = bytearray()
                    while len(data) < MAX_MESSAGE and b"\n" not in data:
                        chunk = conn.recv(min(8192, MAX_MESSAGE - len(data)))
                        if not chunk:
                            break
                        data.extend(chunk)
                    line = bytes(data).split(b"\n", 1)[0]
                    req = json.loads(line.decode("utf-8"))
                    if not isinstance(req, dict):
                        raise ValueError("请求必须是 JSON 对象")
                    resp = self.controller.handle_command(req)
                except Exception as exc:
                    resp = {"ok": False, "error": str(exc)[:300]}
                try:
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                except OSError:
                    pass

    def close(self):
        self.stop_event.set()
        try:
            self.sock.close()
        except OSError:
            pass
        if self.thread.is_alive():
            self.thread.join(timeout=1.5)
        try:
            st = os.lstat(self.path)
            if stat.S_ISSOCK(st.st_mode) and st.st_uid == os.geteuid():
                os.unlink(self.path)
        except FileNotFoundError:
            pass


def call_display(var_dir, cmd, timeout=5.0, **extra):
    path = socket_path(var_dir)
    payload = dict({"cmd": cmd}, **extra)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        data = bytearray()
        while len(data) < 2 * 1024 * 1024:
            chunk = s.recv(8192)
            if not chunk:
                break
            data.extend(chunk)
            if b"\n" in chunk:
                break
        line = bytes(data).split(b"\n", 1)[0]
        if not line:
            raise DisplayUnavailable("显示控制进程没有响应")
        return json.loads(line.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise DisplayUnavailable(str(exc))
    finally:
        s.close()
