#!/usr/bin/env python3
"""Validate the actual FPK, then optionally run the packaged app on a file-backed display."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import io
import re
import subprocess
import struct
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
MACHINES = {"x86_64": 62, "aarch64": 183}


def check_signing_metadata(outer):
    """Check the fnpack signature envelope and file hashes. fnOS checks developer trust."""
    cert = outer.extractfile("META-INF/developer.crt").read()
    signature = json.load(outer.extractfile("META-INF/signature.json"))
    assert signature["algorithm"] == "RSA-SHA256" and base64.b64decode(signature["signature"], validate=True)
    der = subprocess.check_output(["openssl", "x509", "-outform", "DER"], input=cert)
    assert hashlib.sha256(der).hexdigest() == signature["certificate_sha256"], "certificate mismatch"
    checksums = json.load(outer.extractfile("META-INF/checksums.json"))
    assert checksums["hash"] == "sha256"
    paths = {m.name for m in outer if m.isfile() and not m.name.startswith("META-INF/")}
    assert paths == {entry["path"] for entry in checksums["files"]}, "incomplete checksums"
    for entry in checksums["files"]:
        name = entry["path"]
        assert hashlib.sha256(outer.extractfile(name).read()).hexdigest() == entry["sha256"], name
    print("PASS fnpack signature metadata, developer certificate fingerprint and payload checksums")


def check(path, output=None, run=False, qemu=None, expected_platform=None, require_signed=False):
    with tarfile.open(path) as outer:
        for name in ("cmd/main", "wizard/install", "wizard/config", "config/privilege",
                     "config/resource", "ICON.PNG", "ICON_256.PNG"):
            assert name in outer.getnames(), name
        mf = outer.extractfile("manifest").read().decode()
        platform = re.search(r"(?m)^platform\s*=\s*(\w+)", mf).group(1)
        if expected_platform:
            assert platform == expected_platform, (platform, expected_platform)
        if require_signed:
            check_signing_metadata(outer)
        targets = {"all": list(MACHINES), "arm": ["aarch64"], "x86": ["x86_64"]}[platform]
        archive = io.BytesIO(outer.extractfile("app.tgz").read())
    with tarfile.open(fileobj=archive, mode="r:gz") as app:
        names = set(app.getnames())
        for name in ["config/privilege", "config/resource", "bin/fb_render.py", "bin/fb_native.py", "bin/dashboard.py",
                     "bin/neon_mod_runner.py", "web/assets/settings.js", "fonts/NotoSansSC-Regular.otf",
                     "bin/native/THIRD-PARTY-NOTICES.txt"]:
            assert name in names, name
        for mod in ("volc-plan", "glm-plan", "minimax-plan", "kimi-plan"):
            assert "bin/%s.neon-dash" % mod in names
        assert not any("obscura" in n.lower() or "__pycache__" in n or n.endswith("fb.html") for n in names)
        assert {n for n in names if n.endswith("/fnos-native-renderer")} == {
            "bin/native/%s/fnos-native-renderer" % arch for arch in targets}
        for arch in targets:
            name = "bin/native/%s/fnos-native-renderer" % arch
            assert app.getmember(name).mode & 0o111, name
            raw = app.extractfile(name).read()
            assert raw[:6] == b"\x7fELF\x02\x01" and int.from_bytes(raw[18:20], "little") == MACHINES[arch]
            # A static Linux executable needs no platform-specific loader installed on fnOS.
            phoff, = struct.unpack_from("<Q", raw, 32)
            entsize, count = struct.unpack_from("<HH", raw, 54)
            assert entsize >= 56 and count
            assert not any(struct.unpack_from("<I", raw, phoff + i * entsize)[0] == 3
                           for i in range(count)), "dynamic interpreter in " + name
            print("PASS", name, len(raw), "bytes, static", flush=True)
        if run or qemu:
            with tempfile.TemporaryDirectory() as d:
                app.extractall(d, filter="data")
                cmd = [sys.executable, str(ROOT / "tests/native_e2e.py"), "--app", d]
                if output:
                    cmd += ["--output", output]
                if qemu:
                    cmd += ["--qemu-aarch64", qemu]
                subprocess.run(cmd, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("fpk", type=Path)
    parser.add_argument("--e2e", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--qemu-aarch64", metavar="EXECUTABLE")
    parser.add_argument("--platform", choices=["x86", "arm", "all"])
    parser.add_argument("--require-signed", action="store_true")
    args = parser.parse_args()
    check(args.fpk, args.output, args.e2e, args.qemu_aarch64, args.platform, args.require_signed)
