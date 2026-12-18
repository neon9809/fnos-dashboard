#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""进程实例归属校验与启停互斥（纯标准库）。

防止三类事故：
  1. PID 文件过期指向无关活进程 → status 误报成功、stop 误杀无关进程；
  2. 仅凭 cmdline 子串匹配 → 跨应用/编辑器/把脚本路径当数据参数的进程误清理；
  3. 后端与 cmd/main 并发重启渲染器 → 重复拉起、PID 记录互相覆盖。

归属判定规则：只管理「核验了实例（meta 含 pid+starttime）、脚本入口（argv 中
第一个非选项位置等于本应用脚本 realpath，排除 -c/-m 与数据参数）、启动时间」
的进程。存在 meta 时不再做全机 /proc 扫描，避免两个数据目录共用同一套脚本
时互相干扰，也避免启动时间不匹配的进程被扫描重新收录。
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


def _python_script_arg(argv):
    """从 python 进程 argv 中取出真正的脚本参数（第一个非选项位置）。

    仅比较该位置：`python3 test.py /path/to/fb_render.py` 这类把脚本路径
    当数据参数的进程不得被误认。`-c`/`-m` 直接返回 None。
    """
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg in ("-c", "-m"):
            return None
        if arg in ("-W", "-X", "-Q"):
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        return arg
    return None


def pid_script_match(pid, script):
    """校验进程是 Python 解释器，且其脚本入口等于 script 的 realpath。"""
    if not script:
        return False
    target = os.path.realpath(script)
    try:
        with open("/proc/%d/cmdline" % int(pid), "rb") as f:
            raw_argv = [a for a in f.read().split(b"\0") if a]
        cwd = os.readlink("/proc/%d/cwd" % int(pid))
    except OSError:
        return False
    if not raw_argv:
        return False
    try:
        argv = [os.fsdecode(a) for a in raw_argv]
    except Exception:
        return False
    interp = os.path.basename(argv[0]).lower()
    if not interp.startswith("python"):
        return False
    script_arg = _python_script_arg(argv)
    if not script_arg or not script_arg.endswith(".py"):
        return False
    if not os.path.isabs(script_arg):
        script_arg = os.path.normpath(os.path.join(cwd, script_arg))
    return os.path.realpath(script_arg) == target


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


def _read_meta(var_dir, name):
    try:
        with open(_meta_path(var_dir, name), "r", encoding="utf-8") as f:
            m = json.load(f)
        return m if isinstance(m, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_pid_file(var_dir, name, pid):
    pid_file = os.path.join(var_dir, name + ".pid")
    ptmp = "%s.%d.%d.tmp" % (pid_file, os.getpid(), time.monotonic_ns())
    with open(ptmp, "w", encoding="utf-8") as f:
        f.write(str(int(pid)))
    os.replace(ptmp, pid_file)


def write_proc_meta(var_dir, name, pid, script):
    """原子记录进程身份（pid + start_ticks + script realpath）。"""
    ticks = proc_start_ticks(pid)
    if ticks is None:
        return False
    meta = {"pid": int(pid), "start_ticks": ticks,
            "script": os.path.realpath(script)}
    path = _meta_path(var_dir, name)
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), time.monotonic_ns())
    try:
        os.makedirs(var_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(meta, f)
        os.replace(tmp, path)
        _write_pid_file(var_dir, name, pid)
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


def owned_pids(var_dir, name, script):
    """返回属于本实例的脚本进程 PID 列表（严格核验，不做全机扫描）。

    - 有 meta 且 script 匹配：只认可 meta.pid（校验 start_ticks + 脚本入口），
      PID 文件若与 meta 不一致视为残留/外来记录，忽略；
    - 无 meta（旧版本升级遗留）：只认可 PID 文件里的 PID（校验脚本入口）。
    """
    target = os.path.realpath(script)
    meta = _read_meta(var_dir, name)
    if meta:
        if meta.get("script") != target:
            return []
        pid = meta.get("pid")
        if proc_matches(pid, target, meta):
            return [int(pid)]
        return []
    try:
        with open(os.path.join(var_dir, name + ".pid"), "r", encoding="ascii") as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return []
    if proc_matches(pid, target, None):
        return [pid]
    return []


def recover_identity(var_dir, name, script):
    """启动/状态检查用：在缺失的 PID 文件可由有效 meta 恢复时补齐。

    返回本实例存活进程 PID（int）或 None。不删除任何仍在使用的 socket。
    """
    target = os.path.realpath(script)
    meta = _read_meta(var_dir, name)
    if meta:
        if meta.get("script") != target:
            return None
        pid = meta.get("pid")
        if not proc_matches(pid, target, meta):
            return None
        try:
            pid_file = os.path.join(var_dir, name + ".pid")
            cur = None
            try:
                with open(pid_file, "r", encoding="ascii") as f:
                    cur = int(f.read().strip())
            except (OSError, ValueError):
                cur = None
            if cur != int(pid):
                _write_pid_file(var_dir, name, pid)
        except OSError:
            pass
        return int(pid)
    try:
        with open(os.path.join(var_dir, name + ".pid"), "r", encoding="ascii") as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    if proc_matches(pid, target, None):
        return int(pid)
    return None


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


# ---- 进程组记录（渲染内核（Obscura）进程组，异常退出后下一次启动可清理） ----

def _group_meta_path(var_dir, name):
    return os.path.join(var_dir, name + ".group.json")


def write_group_meta(var_dir, name, pgid):
    ticks = proc_start_ticks(pgid)
    if ticks is None:
        return False
    data = {"pgid": int(pgid), "start_ticks": ticks}
    path = _group_meta_path(var_dir, name)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        os.makedirs(var_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        return False


def clear_group_meta(var_dir, name, expected_pgid=None):
    try:
        with open(_group_meta_path(var_dir, name), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = None
    if expected_pgid is not None and data and data.get("pgid") != int(expected_pgid):
        return
    try:
        os.unlink(_group_meta_path(var_dir, name))
    except OSError:
        pass


def cleanup_group(var_dir, name, timeout=2.0):
    """清理上次异常退出遗留的进程组（校验启动时间防 PID 复用误杀）。"""
    try:
        with open(_group_meta_path(var_dir, name), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    pgid = int(data.get("pgid") or 0)
    ticks = data.get("start_ticks")
    if pgid <= 1 or pgid == os.getpgid(0):
        clear_group_meta(var_dir, name)
        return False
    cur = proc_start_ticks(pgid)
    if cur is None or (ticks is not None and int(ticks) != cur):
        # 组长已退出（或 PID 被复用）：仅当进程组仍存在且原启动时间匹配时才处理
        clear_group_meta(var_dir, name)
        return False
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc_start_ticks(pgid) is None:
            break
        time.sleep(0.05)
    if proc_start_ticks(pgid) is not None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
    clear_group_meta(var_dir, name)
    return True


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
