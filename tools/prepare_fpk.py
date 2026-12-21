#!/usr/bin/env python3
"""Prepare an offline FPK containing only the requested static Linux renderers."""

import argparse
import os
import re
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARCH_ALIASES = {
    "all": "all",
    "x86": "x86_64", "x86_64": "x86_64", "amd64": "x86_64", "x64": "x86_64",
    "arm": "aarch64", "arm64": "aarch64", "aarch64": "aarch64",
}
FNOS_PLATFORM = {"all": "all", "x86_64": "x86", "aarch64": "arm"}
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".git",
                                ".pytest_cache", "*.tar.gz", "build.json",
                                "fnos-native-renderer", "obscura", "native")


def install_renderer(stage, arch):
    source = os.path.join(ROOT, "native-renderer", "target", arch + "-unknown-linux-musl",
                          "release", "fnos-native-renderer")
    with open(source, "rb") as f:
        header = f.read(20)
    # ELF64, little endian, e_machine (EM_X86_64 or EM_AARCH64).
    if (header[:6] != b"\x7fELF\x02\x01" or
            int.from_bytes(header[18:20], "little") != {"x86_64": 62, "aarch64": 183}[arch]):
        raise RuntimeError("原生渲染器架构不符 " + source)
    dest = os.path.join(stage, "app", "bin", "native", arch, "fnos-native-renderer")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.copy2(source, dest)
    os.chmod(dest, 0o755)
    # License notices for the crates linked into the static binaries travel with them.
    notices = os.path.join(ROOT, "native-renderer", "THIRD-PARTY-NOTICES.md")
    if os.path.isfile(notices):
        shutil.copy2(notices, os.path.join(stage, "app", "bin", "native",
                                           "THIRD-PARTY-NOTICES.txt"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arch", default="auto")
    ap.add_argument("--stage", required=True)
    args = ap.parse_args()

    raw_arch = args.arch
    if raw_arch == "auto":
        import platform
        raw_arch = platform.machine()
    arch = ARCH_ALIASES.get(str(raw_arch).lower())
    if not arch:
        print("不支持的架构：%s（可选 all / x86 / arm）" % raw_arch, file=sys.stderr)
        return 2
    fnos_platform = FNOS_PLATFORM[arch]

    stage = os.path.abspath(args.stage)
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage, exist_ok=True)
    for name in ("manifest", "ICON.PNG", "ICON_256.PNG", "LICENSE"):
        src = os.path.join(ROOT, name)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(stage, name))
    for name in ("app", "cmd", "config", "wizard"):
        src = os.path.join(ROOT, name)
        if os.path.isdir(src):
            shutil.copytree(src, os.path.join(stage, name), ignore=IGNORE)

    for target in (("x86_64", "aarch64") if arch == "all" else (arch,)):
        install_renderer(stage, target)

    mpath = os.path.join(stage, "manifest")
    with open(mpath, "r", encoding="utf-8") as f:
        text = f.read()
    if re.search(r"(?m)^platform\s*=", text):
        text = re.sub(r"(?m)^platform\s*=.*$", "platform=" + fnos_platform, text, count=1)
    else:
        text = text.rstrip("\n") + "\nplatform=" + fnos_platform + "\n"
    with open(mpath, "w", encoding="utf-8") as f:
        f.write(text)

    # 可执行位（fnpack 按文件权限打包；cmd/* 与 app/bin/*.py）
    for sub in ("cmd",):
        d = os.path.join(stage, sub)
        for n in os.listdir(d):
            p = os.path.join(d, n)
            if os.path.isfile(p):
                os.chmod(p, 0o755)
    bindir = os.path.join(stage, "app", "bin")
    for n in os.listdir(bindir):
        if n.endswith(".py"):
            os.chmod(os.path.join(bindir, n), 0o755)

    # 清理不应进入构建目录的缓存
    for base, dirs, files in os.walk(stage):
        if "__pycache__" in dirs:
            shutil.rmtree(os.path.join(base, "__pycache__"), ignore_errors=True)
            dirs.remove("__pycache__")
        for n in files:
            if n.endswith((".pyc", ".pyo")):
                os.unlink(os.path.join(base, n))

    size = 0
    for base, dirs, files in os.walk(stage):
        for n in files:
            size += os.path.getsize(os.path.join(base, n))
    print("[stage] %s -> platform=%s，总大小 %.1f MB"
          % (stage, fnos_platform, size / 1048576.0), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
