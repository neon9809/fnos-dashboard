#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""准备单架构 FPK 构建目录：下载/校验内置 Obscura 归档、复制应用文件、改写 manifest platform。

用法：
  python3 tools/prepare_fpk.py --arch x86 --stage dist/build-x86
  python3 tools/prepare_fpk.py --arch arm --stage dist/build-arm

- 归档缓存于 .build-cache/obscura/，按 obscura.lock.json 中的 SHA256 校验；
- 生成 app/obscura/build.json 供运行时校验与解包；
- 生成目录交给 `fnpack build --directory <stage>` 打包。
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARCH_ALIASES = {
    "x86": "x86_64", "x86_64": "x86_64", "amd64": "x86_64", "x64": "x86_64",
    "arm": "aarch64", "arm64": "aarch64", "aarch64": "aarch64",
}
FNOS_PLATFORM = {"x86_64": "x86", "aarch64": "arm"}
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".git",
                                ".pytest_cache", "*.tar.gz", "build.json")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def download(url, dest, timeout=180):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    part = dest + ".part"
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "fnos-dashboard-build/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp, open(part, "wb") as f:
                while True:
                    chunk = resp.read(1024 * 256)
                    if not chunk:
                        break
                    f.write(chunk)
            os.replace(part, dest)
            return
        except Exception as e:
            last = e
            try:
                os.unlink(part)
            except OSError:
                pass
            time.sleep(1 + attempt)
    # urllib 失败时尝试 curl（部分网络/代理环境更稳）
    if shutil.which("curl"):
        try:
            subprocess.run(["curl", "-fL", "--retry", "2", "--max-time", "600",
                            "-A", "fnos-dashboard-build/1.0", "-o", part, url],
                           check=True)
            os.replace(part, dest)
            return
        except Exception as e:
            last = e
    raise RuntimeError("下载失败 %s：%s" % (url, last))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arch", default="auto")
    ap.add_argument("--stage", required=True)
    ap.add_argument("--cache-dir", default=os.path.join(ROOT, ".build-cache", "obscura"))
    args = ap.parse_args()

    raw_arch = args.arch
    if raw_arch == "auto":
        import platform
        raw_arch = platform.machine()
    arch = ARCH_ALIASES.get(str(raw_arch).lower())
    if not arch:
        print("不支持的架构：%s（可选 x86 / arm）" % raw_arch, file=sys.stderr)
        return 2
    fnos_platform = FNOS_PLATFORM[arch]

    with open(os.path.join(ROOT, "obscura.lock.json"), "r", encoding="utf-8") as f:
        lock = json.load(f)
    spec = (lock.get("arch") or {}).get(arch)
    if not spec:
        print("obscura.lock.json 缺少架构 %s" % arch, file=sys.stderr)
        return 2
    asset = spec["asset"]
    expected = spec["sha256"]
    version = lock["version"]
    cache = os.path.join(args.cache_dir, asset)
    if not os.path.isfile(cache) or sha256_file(cache) != expected:
        url = lock["base_url"].rstrip("/") + "/" + asset
        print("[obscura] 下载 %s (%s)..." % (asset, arch), flush=True)
        download(url, cache)
    actual = sha256_file(cache)
    if actual != expected:
        print("渲染内核归档校验失败：期望 %s 实际 %s" % (expected, actual),
              file=sys.stderr)
        return 1
    print("[obscura] %s v%s sha256 OK (%s)" % (asset, version, arch), flush=True)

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

    # 内置 Obscura 归档 + 构建元数据（运行时据此校验/解包）
    obdir = os.path.join(stage, "app", "obscura")
    os.makedirs(obdir, exist_ok=True)
    shutil.copy2(cache, os.path.join(obdir, asset))
    with open(os.path.join(obdir, "build.json"), "w", encoding="utf-8") as f:
        json.dump({"version": version, "arch": arch, "archive": asset,
                   "sha256": expected, "license": lock.get("license", "Apache-2.0")},
                  f, ensure_ascii=False, indent=2)

    # manifest platform：本包只支持当前架构（fnOS 规范：含原生二进制不要用 all）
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
