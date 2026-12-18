#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""neon-dash 模组子进程执行器：宿主进程以独立解释器运行模组 get_payload。

用法: neon_mod_runner.py <module_dir> <entry_file>   （配置 JSON 经 stdin 传入）
兼容: neon_mod_runner.py <module_dir> <entry_file> <config_json>（仅 stdin 为空时回退）
输出: stdout 仅写一行 JSON（get_payload 返回值）；模组自身的 print 全部重定向
到 stderr，避免污染协议通道；异常/崩溃以 {"error": ...} 表达并以非零退出。
"""

import contextlib
import importlib.util
import json
import os
import sys


def main():
    if len(sys.argv) < 3:
        raise SystemExit("用法: neon_mod_runner.py <module_dir> <entry_file>")
    mdir, entry_rel = sys.argv[1], sys.argv[2]
    root = os.path.realpath(mdir)
    entry = os.path.realpath(os.path.join(root, entry_rel))
    if entry != root and not entry.startswith(root + os.sep):
        raise SystemExit("entry 越界")
    raw = sys.stdin.buffer.read(1024 * 1024)
    if not raw.strip() and len(sys.argv) > 3:
        raw = sys.argv[3].encode("utf-8")
    conf = json.loads(raw.decode("utf-8") or "{}")
    if not isinstance(conf, dict):
        raise SystemExit("config 应为 dict")
    spec = importlib.util.spec_from_file_location("neon_mod", entry)
    if spec is None or spec.loader is None:
        raise SystemExit("入口不可加载：%s" % entry_rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 模组内 print 一律进 stderr；stdout 只承载 JSON 协议
    with contextlib.redirect_stdout(sys.stderr):
        data = mod.get_payload(conf)
    sys.stdout.write(json.dumps(data, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if e.code:
            print(json.dumps({"error": str(e)[:100]}, ensure_ascii=False),
                  file=sys.stderr)
            raise
    except BaseException as e:
        print(json.dumps({"error": "%s: %s" % (type(e).__name__, str(e)[:90])},
                         ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
