# -*- coding: utf-8 -*-
"""Native DRM/KMS output via system libdrm (native connector modes only).

No custom modeline generation. ctypes structures and offsets are verified against
libdrm's public xf86drmMode.h before any ioctl is attempted.
"""

import ctypes
import hashlib
import json
import mmap
import os
import re
import sys
from dataclasses import dataclass

TIMING_FIELDS = (
    "clock", "hdisplay", "hsync_start", "hsync_end", "htotal", "hskew",
    "vdisplay", "vsync_start", "vsync_end", "vtotal", "vscan", "flags",
)
CONNECTOR_TYPE_NAMES = {
    1: "VGA", 2: "DVI-I", 3: "DVI-D", 4: "DVI-A", 10: "DP",
    11: "HDMI-A", 12: "HDMI-B", 13: "TV", 14: "eDP", 15: "Virtual",
    16: "DSI", 19: "SPI", 20: "USB",
}

DRM_MODE_CONNECTED = 1
DRM_MODE_TYPE_PREFERRED = 1 << 3
DRM_MODE_FLAG_PHSYNC = 1 << 0
DRM_MODE_FLAG_NHSYNC = 1 << 1
DRM_MODE_FLAG_PVSYNC = 1 << 2
DRM_MODE_FLAG_NVSYNC = 1 << 3
DRM_MODE_FLAG_INTERLACE = 1 << 4
DRM_CAP_DUMB_BUFFER = 0x01
DRM_FORMAT_XRGB8888 = 0x34325258  # fourcc('X', 'R', '2', '4')


class DrmModeInfo(ctypes.Structure):
    _fields_ = [
        ("clock", ctypes.c_uint32),
        ("hdisplay", ctypes.c_uint16), ("hsync_start", ctypes.c_uint16),
        ("hsync_end", ctypes.c_uint16), ("htotal", ctypes.c_uint16),
        ("hskew", ctypes.c_uint16),
        ("vdisplay", ctypes.c_uint16), ("vsync_start", ctypes.c_uint16),
        ("vsync_end", ctypes.c_uint16), ("vtotal", ctypes.c_uint16),
        ("vscan", ctypes.c_uint16),
        ("vrefresh", ctypes.c_uint32), ("flags", ctypes.c_uint32),
        ("type", ctypes.c_uint32), ("name", ctypes.c_char * 32),
    ]


class DrmModeCrtc(ctypes.Structure):
    _fields_ = [
        ("crtc_id", ctypes.c_uint32), ("buffer_id", ctypes.c_uint32),
        ("x", ctypes.c_uint32), ("y", ctypes.c_uint32),
        ("width", ctypes.c_uint32), ("height", ctypes.c_uint32),
        ("mode_valid", ctypes.c_int), ("mode", DrmModeInfo),
        ("gamma_size", ctypes.c_int),
    ]


class DrmModeConnector(ctypes.Structure):
    _fields_ = [
        ("connector_id", ctypes.c_uint32), ("encoder_id", ctypes.c_uint32),
        ("connector_type", ctypes.c_uint32), ("connector_type_id", ctypes.c_uint32),
        ("connection", ctypes.c_int),
        ("mmWidth", ctypes.c_uint32), ("mmHeight", ctypes.c_uint32),
        ("subpixel", ctypes.c_int),
        ("count_modes", ctypes.c_int), ("modes", ctypes.POINTER(DrmModeInfo)),
        ("count_props", ctypes.c_int), ("props", ctypes.POINTER(ctypes.c_uint32)),
        ("prop_values", ctypes.POINTER(ctypes.c_uint64)),
        ("count_encoders", ctypes.c_int), ("encoders", ctypes.POINTER(ctypes.c_uint32)),
    ]


class DrmModeRes(ctypes.Structure):
    _fields_ = [
        ("count_fbs", ctypes.c_int), ("fbs", ctypes.POINTER(ctypes.c_uint32)),
        ("count_crtcs", ctypes.c_int), ("crtcs", ctypes.POINTER(ctypes.c_uint32)),
        ("count_connectors", ctypes.c_int), ("connectors", ctypes.POINTER(ctypes.c_uint32)),
        ("count_encoders", ctypes.c_int), ("encoders", ctypes.POINTER(ctypes.c_uint32)),
        ("min_width", ctypes.c_uint32), ("max_width", ctypes.c_uint32),
        ("min_height", ctypes.c_uint32), ("max_height", ctypes.c_uint32),
    ]


class DrmModeEncoder(ctypes.Structure):
    _fields_ = [
        ("encoder_id", ctypes.c_uint32), ("encoder_type", ctypes.c_uint32),
        ("crtc_id", ctypes.c_uint32), ("possible_crtcs", ctypes.c_uint32),
        ("possible_clones", ctypes.c_uint32),
    ]


def verify_abi():
    if ctypes.sizeof(ctypes.c_void_p) != 8 or ctypes.sizeof(ctypes.c_int) != 4:
        raise RuntimeError("KMS 仅支持已核对 ABI 的 64 位 Linux")
    for cls, size in ((DrmModeInfo, 68), (DrmModeCrtc, 100),
                      (DrmModeConnector, 88), (DrmModeRes, 80), (DrmModeEncoder, 20)):
        if ctypes.sizeof(cls) != size:
            raise RuntimeError("libdrm ABI 尺寸不符：%s" % cls.__name__)
    checks = ((DrmModeCrtc, "mode", 28), (DrmModeConnector, "encoder_id", 4),
              (DrmModeConnector, "modes", 40), (DrmModeRes, "connectors", 40))
    for cls, field, off in checks:
        if getattr(cls, field).offset != off:
            raise RuntimeError("libdrm ABI 偏移不符：%s.%s" % (cls.__name__, field))


def _decode_name(raw):
    return bytes(raw).split(b"\x00", 1)[0].decode("utf-8", "replace")


@dataclass
class Mode:
    clock: int
    hdisplay: int
    hsync_start: int
    hsync_end: int
    htotal: int
    hskew: int
    vdisplay: int
    vsync_start: int
    vsync_end: int
    vtotal: int
    vscan: int
    vrefresh: int
    flags: int
    type: int
    name: str = ""

    @classmethod
    def from_ctypes(cls, m):
        return cls(m.clock, m.hdisplay, m.hsync_start, m.hsync_end, m.htotal, m.hskew,
                   m.vdisplay, m.vsync_start, m.vsync_end, m.vtotal, m.vscan,
                   m.vrefresh, m.flags, m.type, _decode_name(m.name))

    def to_ctypes(self):
        m = DrmModeInfo()
        m.clock, m.hdisplay = self.clock, self.hdisplay
        m.hsync_start, m.hsync_end, m.htotal, m.hskew = (
            self.hsync_start, self.hsync_end, self.htotal, self.hskew)
        m.vdisplay, m.vsync_start, m.vsync_end = self.vdisplay, self.vsync_start, self.vsync_end
        m.vtotal, m.vscan, m.vrefresh = self.vtotal, self.vscan, self.vrefresh
        m.flags, m.type = self.flags, self.type
        m.name = self.name.encode("ascii", "replace")[:31]
        return m

    def timing(self):
        return [int(getattr(self, field)) for field in TIMING_FIELDS]

    def hz(self):
        if not self.htotal or not self.vtotal or not self.clock:
            return float(self.vrefresh)
        den = float(self.htotal * self.vtotal)
        if self.flags & DRM_MODE_FLAG_INTERLACE:
            den /= 2.0
        if self.flags & (1 << 5):  # DRM_MODE_FLAG_DBLSCAN
            den *= 2.0
        return self.clock * 1000.0 / den

    def label(self):
        hz = self.hz()
        rate = ("%.2f" % hz).rstrip("0").rstrip(".")
        inter = "i" if self.flags & DRM_MODE_FLAG_INTERLACE else ""
        return "%dx%d%s @ %sHz" % (self.hdisplay, self.vdisplay, inter, rate)


@dataclass
class ConnectorInfo:
    connector_id: int
    encoder_id: int
    connector_type: int
    connector_type_id: int
    connection: int
    modes: list
    encoders: list

    def label(self):
        kind = CONNECTOR_TYPE_NAMES.get(self.connector_type, "type-%d" % self.connector_type)
        return "%s-%d" % (kind, self.connector_type_id)


@dataclass
class CrtcSnapshot:
    crtc_id: int
    buffer_id: int
    x: int
    y: int
    width: int
    height: int
    mode_valid: int
    mode: Mode


@dataclass
class DisplayState:
    mode: Mode
    buffer: object
    fb_id: int
    x: int
    y: int
    width: int
    height: int
    connector_ids: object = None


@dataclass
class OutputInfo:
    device: str
    connector_id: int
    connector_type: int
    connector_type_id: int
    crtc_id: int
    current: object
    modes: list

    def label(self):
        kind = CONNECTOR_TYPE_NAMES.get(self.connector_type, "type-%d" % self.connector_type)
        return "%s-%d" % (kind, self.connector_type_id)


class KmsError(RuntimeError):
    pass


def make_descriptor(output, mode):
    return {
        "device": output.device,
        "connector_type": int(output.connector_type),
        "connector_type_id": int(output.connector_type_id),
        "timing": mode.timing(),
    }


def token_for_descriptor(desc):
    raw = json.dumps(desc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def valid_descriptor(desc):
    if not isinstance(desc, dict):
        return False
    if set(desc.keys()) != {"device", "connector_type", "connector_type_id", "timing"}:
        return False
    dev = desc.get("device")
    if not isinstance(dev, str) or not re.fullmatch(r"/dev/dri/card[0-9]+", dev):
        return False
    for key in ("connector_type", "connector_type_id"):
        val = desc.get(key)
        if isinstance(val, bool) or not isinstance(val, int) or not (1 <= val <= 100000):
            return False
    timing = desc.get("timing")
    if not isinstance(timing, list) or len(timing) != len(TIMING_FIELDS):
        return False
    for i, val in enumerate(timing):
        if isinstance(val, bool) or not isinstance(val, int) or not (0 <= val <= 0xffffffff):
            return False
    if timing[0] <= 0 or timing[1] < 64 or timing[6] < 64 or timing[4] <= 0 or timing[9] <= 0:
        return False
    return True


def mode_matches_descriptor(mode, desc):
    return valid_descriptor(desc) and mode.timing() == list(desc["timing"])


class LibDrm:
    def __init__(self, library_path=None):
        verify_abi()
        last = None
        if library_path:
            self.lib = ctypes.CDLL(library_path, use_errno=True)
        else:
            for soname in ("libdrm.so.2", "libdrm.so"):
                try:
                    self.lib = ctypes.CDLL(soname, use_errno=True)
                    break
                except OSError as exc:
                    last = exc
            else:
                raise KmsError("找不到系统 libdrm.so.2：%s" % last)
        c = ctypes
        self._bind("drmIsKMS", c.c_int, [c.c_int])
        self._bind("drmGetCap", c.c_int, [c.c_int, c.c_uint64, c.POINTER(c.c_uint64)])
        self._bind("drmModeGetResources", c.POINTER(DrmModeRes), [c.c_int])
        self._bind("drmModeFreeResources", None, [c.POINTER(DrmModeRes)])
        self._bind("drmModeGetConnector", c.POINTER(DrmModeConnector), [c.c_int, c.c_uint32])
        self._bind("drmModeFreeConnector", None, [c.POINTER(DrmModeConnector)])
        self._bind("drmModeGetEncoder", c.POINTER(DrmModeEncoder), [c.c_int, c.c_uint32])
        self._bind("drmModeFreeEncoder", None, [c.POINTER(DrmModeEncoder)])
        self._bind("drmModeGetCrtc", c.POINTER(DrmModeCrtc), [c.c_int, c.c_uint32])
        self._bind("drmModeFreeCrtc", None, [c.POINTER(DrmModeCrtc)])
        self._bind("drmModeSetCrtc", c.c_int, [
            c.c_int, c.c_uint32, c.c_uint32, c.c_uint32, c.c_uint32,
            c.POINTER(c.c_uint32), c.c_int, c.POINTER(DrmModeInfo)])
        self._bind("drmModeAddFB2", c.c_int, [
            c.c_int, c.c_uint32, c.c_uint32, c.c_uint32,
            c.POINTER(c.c_uint32), c.POINTER(c.c_uint32), c.POINTER(c.c_uint32),
            c.POINTER(c.c_uint32), c.c_uint32])
        self._bind("drmModeRmFB", c.c_int, [c.c_int, c.c_uint32])
        self._bind("drmModeCreateDumbBuffer", c.c_int, [
            c.c_int, c.c_uint32, c.c_uint32, c.c_uint32, c.c_uint32,
            c.POINTER(c.c_uint32), c.POINTER(c.c_uint32), c.POINTER(c.c_uint64)])
        self._bind("drmModeMapDumbBuffer", c.c_int, [c.c_int, c.c_uint32, c.POINTER(c.c_uint64)])
        self._bind("drmModeDestroyDumbBuffer", c.c_int, [c.c_int, c.c_uint32])
        self._bind("drmSetMaster", c.c_int, [c.c_int])
        self._bind("drmDropMaster", c.c_int, [c.c_int])
        self._bind("drmIsMaster", c.c_int, [c.c_int])

    def _bind(self, name, restype, argtypes):
        fn = getattr(self.lib, name, None)
        if fn is None:
            raise KmsError("系统 libdrm 缺少函数 %s" % name)
        fn.restype, fn.argtypes = restype, argtypes
        setattr(self, "_" + name, fn)

    def _check(self, fn, what, *args):
        ctypes.set_errno(0)
        ret = fn(*args)
        if ret != 0:
            err = ctypes.get_errno()
            if not err and ret < 0:
                err = -ret
            raise KmsError("%s 失败：%s (ret=%d, errno=%d)" %
                           (what, os.strerror(err) if err else "unknown", ret, err))

    def _ptr(self, fn, what, *args):
        ctypes.set_errno(0)
        p = fn(*args)
        if not p:
            err = ctypes.get_errno() or 22
            raise KmsError("%s 失败：%s (errno=%d)" % (what, os.strerror(err), err))
        return p

    def open_card(self, path):
        try:
            return os.open(path, os.O_RDWR | getattr(os, "O_CLOEXEC", 0))
        except OSError as exc:
            raise KmsError("打开 %s 失败：%s（需要 root 或 video 组权限）" % (path, exc))

    def close_card(self, fd):
        try:
            os.close(fd)
        except OSError:
            pass

    def is_kms(self, fd):
        return bool(self._drmIsKMS(fd))

    def has_dumb_buffers(self, fd):
        val = ctypes.c_uint64(0)
        self._check(self._drmGetCap, "drmGetCap", fd, DRM_CAP_DUMB_BUFFER, ctypes.byref(val))
        return bool(val.value)

    def list_connectors(self, fd):
        res = self._ptr(self._drmModeGetResources, "drmModeGetResources", fd)
        try:
            ids = [res.contents.connectors[i] for i in range(max(0, res.contents.count_connectors))]
        finally:
            self._drmModeFreeResources(res)
        result = []
        for cid in ids:
            p = self._ptr(self._drmModeGetConnector, "drmModeGetConnector", fd, cid)
            try:
                c = p.contents
                modes = [Mode.from_ctypes(c.modes[i]) for i in range(max(0, c.count_modes))]
                encoders = [c.encoders[i] for i in range(max(0, c.count_encoders))]
                result.append(ConnectorInfo(c.connector_id, c.encoder_id, c.connector_type,
                                            c.connector_type_id, c.connection, modes, encoders))
            finally:
                self._drmModeFreeConnector(p)
        return result

    def get_resource_crtcs(self, fd):
        res = self._ptr(self._drmModeGetResources, "drmModeGetResources", fd)
        try:
            return [res.contents.crtcs[i] for i in range(max(0, res.contents.count_crtcs))]
        finally:
            self._drmModeFreeResources(res)

    def get_encoder(self, fd, encoder_id):
        p = self._ptr(self._drmModeGetEncoder, "drmModeGetEncoder", fd, encoder_id)
        try:
            e = p.contents
            return (e.encoder_id, e.crtc_id, e.possible_crtcs)
        finally:
            self._drmModeFreeEncoder(p)

    def get_crtc(self, fd, crtc_id):
        p = self._ptr(self._drmModeGetCrtc, "drmModeGetCrtc", fd, crtc_id)
        try:
            c = p.contents
            return CrtcSnapshot(c.crtc_id, c.buffer_id, c.x, c.y, c.width, c.height,
                                c.mode_valid, Mode.from_ctypes(c.mode))
        finally:
            self._drmModeFreeCrtc(p)

    def is_master(self, fd):
        return bool(self._drmIsMaster(fd))

    def set_master(self, fd):
        self._check(self._drmSetMaster, "drmSetMaster", fd)

    def drop_master(self, fd):
        try:
            self._drmDropMaster(fd)
        except Exception:
            pass

    def set_crtc(self, fd, crtc_id, fb_id, x, y, connector_ids, mode):
        if isinstance(connector_ids, int):
            connector_ids = [connector_ids]
        values = [int(v) for v in connector_ids]
        ids = (ctypes.c_uint32 * len(values))(*values)
        if mode is None:
            self._check(self._drmModeSetCrtc, "drmModeSetCrtc", fd, crtc_id, 0, 0, 0,
                        ids, 0, None)
            return
        cm = mode.to_ctypes()
        self._check(self._drmModeSetCrtc, "drmModeSetCrtc", fd, crtc_id, fb_id, x, y,
                    ids, len(values), ctypes.byref(cm))

    def create_framebuffer(self, fd, width, height):
        return DumbBuffer(self, fd, width, height)


class DumbBuffer:
    def __init__(self, lib, fd, width, height):
        self.lib, self.fd = lib, fd
        self.fb_id, self.handle, self.mm = 0, 0, None
        self.pitch, self.size = 0, 0
        try:
            handle, pitch, size = ctypes.c_uint32(), ctypes.c_uint32(), ctypes.c_uint64()
            lib._check(lib._drmModeCreateDumbBuffer, "创建 dumb buffer", fd,
                       width, height, 32, 0, ctypes.byref(handle),
                       ctypes.byref(pitch), ctypes.byref(size))
            self.handle, self.pitch, self.size = handle.value, pitch.value, size.value
            if self.pitch < width * 4 or self.size < self.pitch * height:
                raise KmsError("驱动返回的 dumb buffer 尺寸异常")
            fb_id = ctypes.c_uint32()
            handles = (ctypes.c_uint32 * 4)(self.handle, 0, 0, 0)
            pitches = (ctypes.c_uint32 * 4)(self.pitch, 0, 0, 0)
            offsets = (ctypes.c_uint32 * 4)(0, 0, 0, 0)
            lib._check(lib._drmModeAddFB2, "drmModeAddFB2", fd, width, height,
                       DRM_FORMAT_XRGB8888, handles, pitches, offsets,
                       ctypes.byref(fb_id), 0)
            self.fb_id = fb_id.value
            offset = ctypes.c_uint64()
            lib._check(lib._drmModeMapDumbBuffer, "映射 dumb buffer", fd,
                       self.handle, ctypes.byref(offset))
            self.mm = mmap.mmap(fd, self.size, flags=mmap.MAP_SHARED,
                                prot=mmap.PROT_READ | mmap.PROT_WRITE, offset=offset.value)
        except BaseException:
            self.close()
            raise

    def write_frame(self, data, width):
        row_bytes = width * 4
        max_rows = self.size // self.pitch
        if row_bytes <= 0 or len(data) % row_bytes or len(data) // row_bytes > max_rows:
            raise KmsError("帧字节数无效")
        rows = len(data) // row_bytes
        if self.pitch == row_bytes:
            self.mm[:len(data)] = data
        else:
            for y in range(rows):
                src = y * row_bytes
                dst = y * self.pitch
                self.mm[dst:dst + row_bytes] = data[src:src + row_bytes]

    def close(self):
        if self.mm is not None:
            try:
                self.mm.close()
            except Exception:
                pass
            self.mm = None
        if self.fb_id:
            try:
                self.lib._check(self.lib._drmModeRmFB, "drmModeRmFB", self.fd, self.fb_id)
            except Exception as exc:
                print("[kms] 清理 framebuffer 警告：%s" % exc, file=sys.stderr, flush=True)
            self.fb_id = 0
        if self.handle:
            try:
                self.lib._check(self.lib._drmModeDestroyDumbBuffer, "销毁 dumb buffer", self.fd, self.handle)
            except Exception as exc:
                print("[kms] 销毁 dumb buffer 警告：%s" % exc, file=sys.stderr, flush=True)
            self.handle = 0


def _card_paths(device=None):
    if device:
        return [device]
    base = "/dev/dri"
    names = [n for n in os.listdir(base) if re.fullmatch(r"card\d+", n)] if os.path.isdir(base) else []
    return [os.path.join(base, n) for n in sorted(names, key=lambda x: int(x[4:]))]


def _active_connector_ids(lib, fd, crtc_id):
    ids = []
    for c in lib.list_connectors(fd):
        if c.connection != DRM_MODE_CONNECTED or not c.encoder_id:
            continue
        try:
            enc = lib.get_encoder(fd, c.encoder_id)
        except Exception:
            continue
        if enc[1] == crtc_id and c.connector_id not in ids:
            ids.append(c.connector_id)
    return ids


def _find_crtc_id(lib, fd, conn):
    # Prefer the connector's own currently active encoder/CRTC, even when it is
    # shared by mirror connectors; we preserve all connectors on that CRTC.
    if conn.encoder_id:
        enc = lib.get_encoder(fd, conn.encoder_id)
        if enc[1]:
            return enc[1]
    crtcs_all = lib.get_resource_crtcs(fd)
    # Never steal a CRTC that another active connector is currently driving.
    used = set()
    for c in lib.list_connectors(fd):
        if c.connector_id == conn.connector_id or c.connection != DRM_MODE_CONNECTED or not c.encoder_id:
            continue
        try:
            other = lib.get_encoder(fd, c.encoder_id)
        except Exception:
            continue
        if other[1]:
            used.add(other[1])
    encoders = []
    for eid in conn.encoders:
        try:
            encoders.append(lib.get_encoder(fd, eid))
        except Exception:
            pass
    candidates = []
    for enc in encoders:
        for idx, cid in enumerate(crtcs_all):
            if (enc[2] & (1 << idx)) and cid not in used and cid not in candidates:
                candidates.append(cid)
    inactive = [cid for cid in candidates if not lib.get_crtc(fd, cid).mode_valid]
    chosen = inactive or candidates
    if chosen:
        return chosen[0]
    raise KmsError("connector %d 找不到未被占用的可用 CRTC" % conn.connector_id)


def probe_native(device=None):
    """Freshly enumerate connected connectors and their libdrm native modes."""
    outputs = []
    errors = []
    lib = None
    try:
        lib = LibDrm()
    except Exception as exc:
        raise KmsError(str(exc))
    for path in _card_paths(device):
        fd = None
        try:
            fd = lib.open_card(path)
            if not lib.is_kms(fd):
                continue
            for conn in lib.list_connectors(fd):
                if conn.connection != DRM_MODE_CONNECTED or conn.connector_type == 0:
                    continue
                try:
                    crtc_id = _find_crtc_id(lib, fd, conn)
                    cur = lib.get_crtc(fd, crtc_id)
                except Exception:
                    crtc_id, cur = 0, None
                outputs.append(OutputInfo(path, conn.connector_id, conn.connector_type,
                                          conn.connector_type_id, crtc_id,
                                          cur.mode if cur and cur.mode_valid else None,
                                          list(conn.modes)))
        except Exception as exc:
            errors.append("%s: %s" % (path, exc))
        finally:
            if fd is not None:
                lib.close_card(fd)
    if not outputs and errors:
        raise KmsError("；".join(errors))
    return outputs


class KmsSession:
    """Persistent DRM fd/master and dumb-buffer state for one connector."""

    def __init__(self, device, connector_id, lib=None):
        self.lib = lib or LibDrm()
        self.device = device
        self.fd = self.lib.open_card(device)
        self.closed = False
        self.created = {}
        self.active = None
        try:
            fd, conn, crtc_id, current = _open_output_fd(self.lib, self.fd, connector_id)
            self.connector_id = conn.connector_id
            self.crtc_id = crtc_id
            if not current.mode_valid or not current.buffer_id or not current.width or not current.height:
                raise KmsError("当前 CRTC 没有可安全恢复的初始状态")
            self.initial_mode = current.mode
            attached = _active_connector_ids(self.lib, self.fd, self.crtc_id)
            self.initial_connectors = list(attached)
            self.target_connectors = list(attached)
            if self.connector_id not in self.target_connectors:
                self.target_connectors.append(self.connector_id)
            self.initial = DisplayState(current.mode, None, current.buffer_id,
                                        current.x, current.y, current.width, current.height,
                                        list(attached) or [self.connector_id])
            self.active = self.initial
        except BaseException:
            self.lib.close_card(self.fd)
            self.closed = True
            raise

    def _ensure_master(self):
        if not self.lib.is_master(self.fd):
            self.lib.set_master(self.fd)
        if not self.lib.is_master(self.fd):
            raise KmsError("无法取得 DRM master（显示可能被其他程序占用）")

    def list_modes(self):
        for conn in self.lib.list_connectors(self.fd):
            if conn.connector_id == self.connector_id and conn.connection == DRM_MODE_CONNECTED:
                return list(conn.modes)
        raise KmsError("当前连接的 connector %d 已断开" % self.connector_id)

    def capture_state(self):
        return self.active

    def apply_mode(self, mode):
        if self.closed:
            raise KmsError("KMS 会话已关闭")
        self._ensure_master()
        buf = self.lib.create_framebuffer(self.fd, mode.hdisplay, mode.vdisplay)
        try:
            self.lib.set_crtc(self.fd, self.crtc_id, buf.fb_id, 0, 0,
                              list(self.target_connectors), mode)
        except BaseException:
            buf.close()
            raise
        self.created[buf.fb_id] = buf
        state = DisplayState(mode, buf, buf.fb_id, 0, 0, mode.hdisplay, mode.vdisplay,
                             list(self.target_connectors))
        self.active = state
        return state

    def restore_state(self, state):
        self._ensure_master()
        conn_ids = state.connector_ids if state.connector_ids is not None else [self.connector_id]
        self.lib.set_crtc(self.fd, self.crtc_id, state.fb_id, state.x, state.y,
                          list(conn_ids), state.mode)
        self.active = state

    def restore_initial(self):
        self.restore_state(self.initial)

    def write_frame(self, data, width):
        buf = self.active.buffer if self.active else None
        if buf is None:
            raise KmsError("当前不是 DRM 自绘输出状态")
        buf.write_frame(data, width)

    def cleanup_unused(self):
        keep = self.active.fb_id if self.active else None
        for fb_id in list(self.created):
            if fb_id != keep:
                try:
                    self.created.pop(fb_id).close()
                except Exception:
                    pass

    def close(self):
        if self.closed:
            return
        try:
            if self.active and self.active.fb_id != self.initial.fb_id:
                try:
                    self.restore_initial()
                except Exception as exc:
                    print("[kms] 退出时恢复原 CRTC 失败：%s" % exc, file=sys.stderr, flush=True)
        finally:
            for buf in list(self.created.values()):
                try:
                    buf.close()
                except Exception:
                    pass
            self.created.clear()
            self.active = None
            try:
                if self.lib.is_master(self.fd):
                    self.lib.drop_master(self.fd)
            except Exception:
                pass
            self.lib.close_card(self.fd)
            self.closed = True


def _open_output_fd(lib, fd, connector_id):
    """Query the already-open fd without closing it on failure."""
    if not lib.is_kms(fd):
        raise KmsError("DRM 设备不支持 KMS")
    conns = [c for c in lib.list_connectors(fd) if c.connector_id == connector_id]
    if len(conns) != 1 or conns[0].connection != DRM_MODE_CONNECTED:
        raise KmsError("connector %d 当前未连接" % connector_id)
    conn = conns[0]
    crtc_id = _find_crtc_id(lib, fd, conn)
    current = lib.get_crtc(fd, crtc_id)
    return fd, conn, crtc_id, current
