#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""进程实例归属校验与启停互斥（纯标准库）。

防止三类事故：
  1. PID 文件过期指向无关活进程 → status 误报成功、stop 误杀无关进程；
  2. 仅凭 cmdline 子串匹配（如 "fb_render.py"）→ 跨应用/编辑器误清理；
  3. 后端与 cmd/main 并发重启渲染器 → 重复拉起、PID 记录互相覆盖。
"""

import contextlib
import fcntl
import json
import os
import signal
import time


def proc_start_ticks(pid):
    """返回 /proc/<pid>/stat 的 starttime（第 22 列，时钟滴答）。

    进程不存在或处于僵尸态（Z）时返回 None —— 僵尸进程不算存活。
    """
    try:
        with open("/proc/%d/stat" % int(pid), "r", encoding="ascii") as f:
            raw = f.read()
    except (OSError, ValueError):
        return None
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    fields = raw[rparen + 2:].split()
    # fields[0] 对应 stat 第 3 列 state；fields[19] 对应第 22 列 starttime
    if len(fields) < 20 or fields[0] == "Z":
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def pid_script_match(pid, script):
    """校验 argv 中存在解析后等于 script realpath 的 .py 参数（相对路径按进程 cwd 解析）。"""
    if not script:
        return False
    target = os.path.realpath(script)
    try:
        with open("/proc/%d/cmdline" % int(pid), "rb") as f:
            argv = [a for a in f.read().split(b"\0") if a]
        cwd = os.readlink("/proc/%d/cwd" % int(pid))
    except OSError:
        return False
    for raw in argv[1:]:
        try:
            arg = os.fsdecode(raw)
        except Exception:
            continue
        if not arg.endswith(".py"):
            continue
        if not os.path.isabs(arg):
            arg = os.path.normpath(os.path.join(cwd, arg))
        if os.path.realpath(arg) == target:
            return True
    return False


def proc_matches(pid, script, meta=None):
    """确认 pid 当前确实在运行指定脚本，且（若有 meta）启动时间与记录一致。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 1 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    ticks = proc_start_ticks(pid)
    if ticks is None:
        return False
    if meta and meta.get("pid") == pid and meta.get("start_ticks") is not None:
        try:
            if int(meta["start_ticks"]) != ticks:
                return False
        except (TypeError, ValueError):
            return False
    return pid_script_match(pid, script)


def _meta_path(var_dir, name):
    return os.path.join(var_dir, name + ".meta.json")


def write_proc_meta(var_dir, name, pid, script):
    """原子记录进程身份（pid + start_ticks + script realpath）。"""
    ticks = proc_start_ticks(pid)
    if ticks is None:
        return False
    meta = {"pid": int(pid), "start_ticks": ticks,
            "script": os.path.realpath(script)}
    path = _meta_path(var_dir, name)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        os.makedirs(var_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(meta, f)
        os.replace(tmp, path)
        pid_file = os.path.join(var_dir, name + ".pid")
        ptmp = "%s.%d.tmp" % (pid_file, os.getpid())
        with open(ptmp, "w", encoding="utf-8") as f:
            f.write(str(int(pid)))
        os.replace(ptmp, pid_file)
        return True
    except OSError:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        return False


def clear_proc_meta(var_dir, name, expected_pid=None):
    """清理身份记录；若指定 expected_pid，仅在记录仍属于该 pid 时清理。"""
    meta = _read_meta(var_dir, name)
    if expected_pid is not None and meta and meta.get("pid") != int(expected_pid):
        return
    for p in (_meta_path(var_dir, name), os.path.join(var_dir, name + ".pid")):
        try:
            os.unlink(p)
        except OSError:
            pass


def _read_meta(var_dir, name):
    try:
        with open(_meta_path(var_dir, name), "r", encoding="utf-8") as f:
            m = json.load(f)
        return m if isinstance(m, dict) else {}
    except (OSError, ValueError):
        return {}


def owned_pids(var_dir, name, script):
    """返回属于本实例的脚本进程 PID 列表。

    优先采用 meta（含启动时间校验，防 PID 复用）；升级自无 meta 的旧版本时，
    回退校验 pid 文件及 /proc 中 argv 精确匹配本应用脚本 realpath 的进程。
    """
    target = os.path.realpath(script)
    meta = _read_meta(var_dir, name)
    found = []
    if meta.get("script") == target and proc_matches(meta.get("pid"), target, meta):
        found.append(int(meta["pid"]))
    try:
        with open(os.path.join(var_dir, name + ".pid"), "r", encoding="ascii") as f:
            pid = int(f.read().strip())
        if pid not in found and proc_matches(pid, target, meta or None):
            found.append(pid)
    except (OSError, ValueError):
        pass
    try:
        entries = os.listdir("/proc")
    except OSError:
        entries = []
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid in found or pid <= 1 or pid == os.getpid():
            continue
        if proc_matches(pid, target):
            found.append(pid)
    return sorted(found)


def terminate_pids(pids, timeout=3.0):
    """对确认归属的 PID 先 SIGTERM、超时后 SIGKILL，并等待退出。"""
    pids = [int(p) for p in pids if int(p) > 1 and int(p) != os.getpid()]
    if not pids:
        return
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = [p for p in pids if proc_start_ticks(p) is not None]
        if not alive:
            return
        time.sleep(0.05)
    for pid in pids:
        if proc_start_ticks(pid) is not None:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if all(proc_start_ticks(p) is None for p in pids):
            return
        time.sleep(0.05)


@contextlib.contextmanager
def instance_lock(var_dir, name):
    """跨进程互斥锁（fcntl.flock），保护渲染器/后端启停临界区。"""
    os.makedirs(var_dir, exist_ok=True)
    path = os.path.join(var_dir, ".%s.lock" % name)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)
