#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fnOS 状态监视 —— 系统状态采集器。

单一采集者模型：CPU / 网络 / 磁盘 IO 的差分基线只在 collect_once() 中推进，
HTTP 请求只读完整快照，多客户端（Web 面板、实体屏、fb_render）互不改变采样窗口。
"""

import glob
import json
import os
import re
import socket
import threading
import time

REAL_FS = {
    "ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "zfs",
    "ntfs", "ntfs3", "vfat", "exfat", "jfs",
}
PRIORITY_CHIPS = ("coretemp", "k10temp", "zenpower", "cpu_thermal", "x86_pkg_temp",
                  "cpu-thermal", "soc_thermal", "cpu_thermal_zone")
PHYS_IFACE_RE = re.compile(r"^(eth|ens|enp|eno|em|enx|wl|ww|wlan)")


def _cpu_totals(nums):
    """返回 (total, idle)。Linux 的 guest/guest_nice 已计入 user/nice，不重复累加。"""
    if len(nums) < 4:
        return 0, 0
    total = sum(nums[:8])          # user nice system idle iowait irq softirq steal
    idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
    return total, idle


class Stats:
    def __init__(self, start_collector=True, interval=2.0):
        self._lock = threading.RLock()
        self._collect_lock = threading.Lock()
        self._cpu_last = None            # (total, idle)
        self._core_last = {}             # idx -> (total, idle)
        self._net_last = {}              # name -> (rx, tx, monotonic)
        self._io_last = None             # (monotonic, disk -> (rsec, wsec))
        self._snapshot = None
        self._generation = 0
        self._stop = threading.Event()
        self._thread = None
        self._host = self._read_host()
        self._cpu_model = self._read_cpu_model()
        if start_collector:
            self.collect_once()
            self.start_collector(interval)

    # ---- /proc 解析 ----
    def _cpu(self, now=None):
        total = None
        cores = {}
        freqs = []          # 每核当前频率 MHz（取不到为 0）
        try:
            with open("/proc/cpuinfo", "r") as f:
                cur_mhz = None
                for line in f:
                    if line.startswith("processor"):
                        if cur_mhz is not None:
                            freqs.append(cur_mhz)
                        cur_mhz = 0.0
                    elif line.startswith("cpu MHz"):
                        try:
                            cur_mhz = float(line.split(":", 1)[1].strip())
                        except ValueError:
                            cur_mhz = 0.0
                if cur_mhz is not None:
                    freqs.append(cur_mhz)
        except (OSError, ValueError):
            pass
        try:
            with open("/proc/stat", "r") as f:
                for line in f:
                    parts = line.split()
                    if not parts or not parts[0].startswith("cpu"):
                        continue
                    try:
                        nums = [int(x) for x in parts[1:]]
                    except ValueError:
                        continue
                    if parts[0] == "cpu":
                        total = nums
                    elif re.fullmatch(r"cpu\d+", parts[0]):
                        cores[int(parts[0][3:])] = nums
        except (OSError, ValueError):
            pass
        # ARM 等平台无 cpu MHz，或部分核频率为 0：逐核回退 cpufreq
        n_cpu = max(len(cores), len(freqs))
        if n_cpu and (len(freqs) < n_cpu or any(f <= 0 for f in freqs)):
            full = []
            for i in range(n_cpu):
                mhz = freqs[i] if i < len(freqs) else 0.0
                if mhz <= 0:
                    for fn in ("scaling_cur_freq", "cpuinfo_cur_freq"):
                        try:
                            with open("/sys/devices/system/cpu/cpu%d/cpufreq/%s"
                                      % (i, fn), "r") as f:
                                mhz = int(f.read().strip()) / 1000.0
                            break
                        except (OSError, ValueError):
                            continue
                full.append(mhz)
            freqs = full
        if not total:
            return {"usage": 0.0, "cores": [], "core_count": len(cores),
                    "load": [0.0, 0.0, 0.0]}

        tot, idle = _cpu_totals(total)
        usage = 0.0
        core_usage = []
        if self._cpu_last:
            d_tot = tot - self._cpu_last[0]
            if d_tot > 0:
                usage = (1.0 - (idle - self._cpu_last[1]) / d_tot) * 100.0
        self._cpu_last = (tot, idle)
        for idx in sorted(cores):
            ci, ct = _cpu_totals(cores[idx])
            prev = self._core_last.get(idx)
            if prev and (ct - prev[0]) > 0:
                u = (1.0 - (ci - prev[1]) / (ct - prev[0])) * 100.0
            else:
                u = 0.0
            core_usage.append(round(min(100.0, max(0.0, u)), 1))
            self._core_last[idx] = (ct, ci)
        usage = round(min(100.0, max(0.0, usage)), 1)

        load = [0.0, 0.0, 0.0]
        try:
            with open("/proc/loadavg", "r") as f:
                load = [float(x) for x in f.read().split()[:3]]
        except (OSError, ValueError, IndexError):
            pass
        return {
            "usage": usage,
            "cores": core_usage,
            "core_count": len(cores),
            "freqs": [round(f, 0) for f in freqs[:len(cores)]] if freqs and any(freqs) else None,
            "load": load,
        }

    def _memory(self):
        mi = {}
        try:
            with open("/proc/meminfo", "r") as f:
                for line in f:
                    if ":" not in line:
                        continue
                    k, v = line.split(":", 1)
                    parts = v.strip().split()
                    if parts:
                        mi[k.strip()] = int(parts[0])  # kB
        except (OSError, ValueError):
            pass
        total = mi.get("MemTotal", 0) * 1024
        avail = mi.get("MemAvailable", mi.get("MemFree", 0)) * 1024
        cached = mi.get("Cached", 0) * 1024
        used = max(0, total - avail)
        swap_total = mi.get("SwapTotal", 0) * 1024
        swap_used = max(0, swap_total - mi.get("SwapFree", 0) * 1024)
        return {
            "total": total,
            "used": used,
            "available": avail,
            "cached": cached,
            "usage": round(used / total * 100, 1) if total else 0.0,
            "swap_total": swap_total,
            "swap_used": swap_used,
        }

    def _disks(self):
        disks = []
        seen = set()
        try:
            with open("/proc/mounts", "r") as f:
                mounts = f.readlines()
        except OSError:
            mounts = []
        for line in mounts:
            parts = line.split()
            if len(parts) < 3:
                continue
            dev, mnt, fs = parts[0], parts[1], parts[2]
            if fs not in REAL_FS or not dev.startswith("/dev/"):
                continue
            mnt = mnt.replace("\\040", " ").replace("\\011", "\t")
            if not (mnt == "/" or
                    (mnt.startswith("/vol") and mnt.count("/") <= 2)):
                continue
            key = (dev, mnt)
            if key in seen:
                continue
            seen.add(key)
            try:
                st = os.statvfs(mnt)
            except OSError:
                continue
            if st.f_blocks <= 0:
                continue
            fr = st.f_frsize
            total = st.f_blocks * fr
            free = st.f_bavail * fr
            used = max(0, total - free)
            disks.append({
                "mount": mnt,
                "dev": dev,
                "fs": fs,
                "total": total,
                "used": used,
                "usage": round(used / total * 100, 1) if total else 0.0,
                "ro": "ro" in parts[3].split(","),
            })
        disks.sort(key=lambda d: (0 if d["mount"].startswith("/vol") else 1,
                                  d["mount"]))
        return disks

    def _net(self, now=None):
        ifaces = []
        now = time.monotonic() if now is None else now
        try:
            with open("/proc/net/dev", "r") as f:
                lines = f.read().splitlines()[2:]
        except OSError:
            lines = []
        for ln in lines:
            if ":" not in ln:
                continue
            name, rest = ln.split(":", 1)
            name = name.strip()
            if name == "lo":
                continue
            cols = rest.split()
            if len(cols) < 9:
                continue
            try:
                rx, tx = int(cols[0]), int(cols[8])
            except ValueError:
                continue
            rx_rate = tx_rate = 0.0
            prev = self._net_last.get(name)
            if prev and (now - prev[2]) > 0:
                rx_rate = max(0.0, (rx - prev[0]) / (now - prev[2]))
                tx_rate = max(0.0, (tx - prev[1]) / (now - prev[2]))
            self._net_last[name] = (rx, tx, now)
            total = rx + tx
            keep = bool(PHYS_IFACE_RE.match(name)) or total > 0 or rx_rate + tx_rate > 0
            if keep:
                ifaces.append({
                    "name": name,
                    "rx": rx,
                    "tx": tx,
                    "rx_rate": round(rx_rate, 1),
                    "tx_rate": round(tx_rate, 1),
                })
        ifaces.sort(key=lambda i: -(i["rx_rate"] + i["tx_rate"] + i["rx"] + i["tx"]))
        # 存在物理网卡时隐藏 Docker 虚拟链路，避免列表噪音
        has_phys = any(PHYS_IFACE_RE.match(i["name"]) for i in ifaces)
        if has_phys:
            ifaces = [i for i in ifaces
                      if not i["name"].startswith(("veth", "br-", "docker", "virbr"))]
        return {"ifaces": ifaces[:8]}

    def _disk_io(self, now=None):
        """整盘读写速率（/proc/diskstats 差分，扇区×512 字节）。"""
        now = time.monotonic() if now is None else now
        cur = {}
        try:
            with open("/proc/diskstats", "r") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) < 14:
                        continue
                    name = parts[2]
                    # 只统计整盘：显式白名单排除分区/环回/软 RAID 等
                    if not re.fullmatch(
                            r"(sd[a-z]+|hd[a-z]+|vd[a-z]+|xvd[a-z]+"
                            r"|nvme\d+n\d+|mmcblk\d+)", name):
                        continue
                    try:
                        cur[name] = (int(parts[5]), int(parts[9]))  # 读/写扇区累计
                    except (ValueError, IndexError):
                        continue
        except (OSError, ValueError):
            pass
        out = {}
        prev = self._io_last
        self._io_last = (now, cur)
        if prev and now > prev[0]:
            dt = now - prev[0]
            for name, (r, w) in cur.items():
                pr, pw = prev[1].get(name, (r, w))
                rb = max(0, r - pr) * 512.0 / dt
                wb = max(0, w - pw) * 512.0 / dt
                out[name] = {"read_bps": round(rb, 1), "write_bps": round(wb, 1)}
        rows = sorted(out.items(),
                      key=lambda kv: -(kv[1]["read_bps"] + kv[1]["write_bps"]))
        return {"disks": [dict(name=k, **v) for k, v in rows[:8]],
                "total_read_bps": round(sum(v["read_bps"] for _, v in rows), 1),
                "total_write_bps": round(sum(v["write_bps"] for _, v in rows), 1)}

    def _read_hwmon(self):
        """单次扫描 hwmon / thermal_zone，同时派生传感器列表与每核温度。"""
        temps = []
        core_temps = {}
        for inp in sorted(glob.glob("/sys/class/hwmon/hwmon*/temp*_input")):
            try:
                with open(inp, "r") as f:
                    c = int(f.read().strip()) / 1000.0
            except (OSError, ValueError):
                continue
            if not (-40.0 < c < 150.0):
                continue
            chip = ""
            name_file = os.path.join(os.path.dirname(inp), "name")
            try:
                with open(name_file, "r") as f:
                    chip = f.read().strip()
            except OSError:
                pass
            label = chip
            lab_file = inp.replace("_input", "_label")
            try:
                with open(lab_file, "r") as f:
                    label = f.read().strip() or chip
            except OSError:
                pass
            m = re.fullmatch(r"Core\s+(\d+)", label or "", re.I)
            if m and chip in PRIORITY_CHIPS:
                core_temps[int(m.group(1))] = round(c, 1)
            temps.append({"label": label or "sensor", "chip": chip,
                          "celsius": round(c, 1)})
        if not temps:
            for tz in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
                try:
                    with open(os.path.join(tz, "temp"), "r") as f:
                        c = int(f.read().strip()) / 1000.0
                except (OSError, ValueError):
                    continue
                if not (-40.0 < c < 150.0):
                    continue
                typ = os.path.basename(tz)
                try:
                    with open(os.path.join(tz, "type"), "r") as f:
                        typ = f.read().strip() or typ
                except OSError:
                    pass
                temps.append({"label": typ, "chip": typ, "celsius": round(c, 1)})
        # 去重：同名传感器（双路 CPU 同名 Core）追加序号后缀，避免列表重名
        label_n = {}
        uniq = []
        seen = set()
        for t in temps:
            lbl = t["label"]
            label_n[lbl] = label_n.get(lbl, 0) + 1
            if label_n[lbl] > 1:
                t = dict(t, label=("%s·%d" % (lbl[:12], label_n[lbl])))
            key = (t["label"], t["celsius"])
            if key not in seen:
                seen.add(key)
                uniq.append(t)

        def prio(t):
            return (0 if t["chip"] in PRIORITY_CHIPS else 1, t["label"])
        uniq.sort(key=prio)
        # CPU 温度只认 CPU 传感器芯片，缺失时保留 None（未知），不用 NVMe/网卡温度冒充
        cpu_rows = [t for t in uniq if t["chip"] in PRIORITY_CHIPS]
        pkg_rows = [t for t in cpu_rows
                    if re.search(r"package|tctl|tdie|^cpu|soc", t["label"], re.I)]
        cpu_temp = (pkg_rows[0] if pkg_rows else (cpu_rows[0] if cpu_rows else None))
        temps_out = {"sensors": uniq[:8],
                     "cpu_temp": cpu_temp["celsius"] if cpu_temp else None}
        return temps_out, core_temps

    def _temps(self):
        return self._read_hwmon()[0]

    @staticmethod
    def _read_host():
        h = {"hostname": socket.gethostname(), "os": "", "kernel": "", "arch": ""}
        try:
            info = {}
            with open("/etc/os-release", "r") as f:
                for line in f:
                    if "=" in line:
                        k, v = line.rstrip().split("=", 1)
                        info[k] = v.strip().strip('"')
            h["os"] = info.get("PRETTY_NAME", "")
        except OSError:
            pass
        try:
            h["kernel"] = os.uname().release
            h["arch"] = os.uname().machine
        except Exception:
            pass
        return h

    @staticmethod
    def _read_cpu_model():
        try:
            with open("/proc/cpuinfo", "r") as f:
                for line in f:
                    if "model name" in line and ":" in line:
                        return line.split(":", 1)[1].strip()
                    if line.startswith("Hardware") and ":" in line:
                        return line.split(":", 1)[1].strip()
        except OSError:
            pass
        return ""

    @staticmethod
    def _procs():
        # /proc 仅 Linux 可用（macOS 本地预览时返回 0 而非整体失败）
        try:
            names = os.listdir("/proc")
        except OSError:
            return 0
        return sum(1 for name in names if name.isdigit())

    def collect_once(self, now=None):
        """由单一采集者调用：推进差分基线并原子发布完整快照。"""
        now = time.monotonic() if now is None else now
        with self._collect_lock:
            cpu = self._cpu(now)
            temps, core_temps = self._read_hwmon()
            cpu["core_temps"] = core_temps
            try:
                with open("/proc/uptime", "r") as f:
                    uptime = float(f.read().split()[0])
            except (OSError, ValueError, IndexError):
                uptime = 0
            host = dict(self._host)
            host["cpu_model"] = self._cpu_model
            host["procs"] = self._procs()
            host["uptime"] = uptime
            snap = {
                "ts": time.time(),
                "host": host,
                "cpu": cpu,
                "memory": self._memory(),
                "disks": self._disks(),
                "disk_io": self._disk_io(now),
                "net": self._net(now),
                "temps": temps,
            }
            with self._lock:
                self._snapshot = snap
                self._generation += 1
        return snap

    @property
    def generation(self):
        with self._lock:
            return self._generation

    def _sample_once(self, now=None):
        return self.collect_once(now=now)

    def start_collector(self, interval=2.0):
        """启动唯一后台采集线程；重复调用幂等。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run_collector, args=(interval,),
                name="ndash-stats", daemon=True)
            self._thread.start()

    def stop_collector(self):
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)

    def _run_collector(self, interval):
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                self.collect_once(now=t0)
            except Exception:
                pass
            elapsed = time.monotonic() - t0
            self._stop.wait(max(0.2, interval - elapsed))

    def snapshot(self):
        """只读快照：已有快照时直接返回，绝不推进差分基线；首次无快照时同步采集一次。"""
        with self._lock:
            snap = self._snapshot
        if snap is None:
            snap = self.collect_once()
        return json.loads(json.dumps(snap))
