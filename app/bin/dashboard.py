#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fnOS 状态监视 —— 后端服务入口（纯 Python 标准库，无第三方依赖）。

实现思路参考 lcdsimple：采集器从系统接口读取数据、生成 JSON 快照，
前端按主题渲染并定时刷新。适配 fnOS FPK 环境：
  - TRIM_SERVICE_PORT / TRIM_PKGETC / TRIM_PKGVAR 定位端口与目录
  - 配置持久化在 etc/config.json，支持前端运行时修改主题

访问模型（双监听）：
  - TCP 0.0.0.0:$PORT —— 局域网只读面板 + fb_render 回源；
    管理面要求「本机回环 + Host 头指向本机」（防 DNS rebinding）
  - Unix Socket $TRIM_APPDEST/app.sock —— 飞牛统一网关回源（fnOS 校验登录态后
    转发，携带 X-Trim-Userid / X-Trim-Isadmin / X-Trim-Username 头）；管理面以
    X-Trim-Isadmin=true 为准

模块划分：
  dash_config  —— 配置读写与白名单校验
  dash_stats   —— /proc 系统状态采集
  dash_modules —— 日历/天气模组 + .neon-dash 扩展模组
  dash_http    —— HTTP API 与静态页
"""

import argparse
import os
import signal
import socket
import socketserver
import sys
import threading
import time
from http.server import ThreadingHTTPServer

import dash_config
import dash_http
import dash_modules
import dash_stats
import fb_render


class UnixThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """统一网关回源监听（同一 Handler，路径带 /app/<appname> 前缀）。"""
    daemon_threads = True


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="fnOS 状态监视后端")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("TRIM_SERVICE_PORT", "8199")))
    ap.add_argument("--web", default=os.path.normpath(os.path.join(here, "..", "web")))
    ap.add_argument("--config",
                    default=os.path.join(
                        os.environ.get("TRIM_PKGETC",
                                       os.path.normpath(os.path.join(here, "..", "etc"))),
                        "config.json"))
    ap.add_argument("--var",
                    default=os.environ.get("TRIM_PKGVAR",
                                           os.path.normpath(os.path.join(here, "..", "var"))))
    ap.add_argument("--socket", default="",
                    help="Unix Socket 路径（统一网关回源）；默认 TRIM_APPDEST/app.sock，传 none 禁用")
    ap.add_argument("--no-socket", action="store_true",
                    help="禁用 Unix Socket 监听（本地纯 TCP 调试）")
    args = ap.parse_args()

    var_dir = args.var
    try:
        os.makedirs(var_dir, exist_ok=True)
    except OSError:
        pass

    cfg = dash_config.Config(args.config, var_dir)
    stats = dash_stats.Stats()
    etc_dir = os.path.dirname(cfg.path)
    ext = dash_modules.ExtModules(var_dir, etc_dir)
    ext.preinstall(here)

    dash_http.Handler.web_root = args.web
    dash_http.Handler.config = cfg
    dash_http.Handler.stats = stats
    dash_http.Handler.var_dir = var_dir
    dash_http.Handler.etc_dir = etc_dir
    dash_http.Handler.ext = ext
    dash_http.Handler.http_port = args.port

    app_name = os.environ.get("TRIM_APPNAME", "neon-dashboard")
    # 网关前缀：cmd/main 统一注入（TRIM_GATEWAY_PREFIX）；未注入时按官方文档
    # 取 /app/<appname>。注意：1.2.1202 实测带点前缀未注册（Not Found），
    # 故打包配置使用无点前缀 /app/dashboard
    gateway_prefix = os.environ.get("TRIM_GATEWAY_PREFIX") or "/app/" + app_name
    dash_http.Handler.gateway_prefix = gateway_prefix

    server = ThreadingHTTPServer((args.host, args.port), dash_http.Handler)
    server.daemon_threads = True
    server.gateway_prefix = gateway_prefix

    # 渲染内核（chrome-headless-shell）：应用启动即在后台确保就位，
    # 进度写 var/boot_state.json（设置页实时可见），不依赖显示器开关
    import threading as _threading
    var_dir_for_chrome = args.var

    def _ensure_chrome_task():
        var_dir = var_dir_for_chrome   # 与 dash_http.var_dir 严格同源（args.var）
        fb_render.write_boot_state(var_dir, "probe", 0)
        try:
            chrome = fb_render.find_chrome()
            if not chrome:
                chrome = fb_render.ensure_chrome(
                    var_dir, progress=lambda st, p:
                    fb_render.write_boot_state(var_dir, st, p))
            fb_render.write_boot_state(var_dir, "chrome-ready", 100)
            print("[dashboard] 渲染内核就绪：%s" % chrome, flush=True)
        except Exception as e:
            fb_render.write_boot_state(var_dir, "error", 0, str(e)[:100])
            print("[dashboard] 渲染内核下载失败：%r（修复网络后重启应用重试）"
                  % e, flush=True)
    _threading.Thread(target=_ensure_chrome_task, daemon=True).start()

    # 统一网关监听：TRIM_APPDEST/app.sock（fnOS 校验登录态后转发并注入用户 Header）
    unix_server = None
    sock_path = args.socket
    if not sock_path and os.environ.get("TRIM_APPDEST"):
        sock_path = os.path.join(os.environ["TRIM_APPDEST"], "app.sock")
    if args.no_socket:
        sock_path = ""
    if sock_path and sock_path.lower() != "none":
        try:
            sock_dir = os.path.dirname(sock_path)
            if os.path.isdir(sock_dir):
                if os.path.exists(sock_path):
                    os.unlink(sock_path)
                unix_server = UnixThreadingHTTPServer(sock_path, dash_http.Handler)
                unix_server.daemon_threads = True
                unix_server.gateway_prefix = gateway_prefix
                # 网关进程与应用用户可能不同，遵循官方示例放开读写
                os.chmod(sock_path, 0o666)
                threading.Thread(target=unix_server.serve_forever,
                                 kwargs={"poll_interval": 0.5}, daemon=True).start()
                print("[fnos-dashboard] gateway socket: %s (prefix %s)"
                      % (sock_path, gateway_prefix), flush=True)
            else:
                print("[fnos-dashboard] socket 目录不存在，网关监听跳过：%s" % sock_dir,
                      flush=True)
        except OSError as e:
            print("[fnos-dashboard] 网关监听启动失败（TCP 服务不受影响）：%r" % e,
                  flush=True)
            unix_server = None

    def _shutdown(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()
        if unix_server is not None:
            threading.Thread(target=unix_server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    # 配置看门狗：配置向导/手动覆盖等旁路通道改写 config.json 后，
    # 2 秒内检测 fb 进程级配置变化并重启渲染进程（其余配置本就热加载）
    def _watchdog():
        while True:
            time.sleep(2)
            try:
                prev, cur = cfg.reload()
            except Exception:
                continue
            try:
                if dash_http.fb_restart_needed(prev, cur):
                    dash_http.restart_fb_renderer(cfg, var_dir, args.port)
            except Exception as e:
                print("[fnos-dashboard] fb 看门狗异常：%r" % e, flush=True)
    threading.Thread(target=_watchdog, daemon=True).start()

    # 渲染进程看门狗：fb_enabled 且 /dev/fb0 存在时，fb_render 死掉自动拉起
    def _fb_liveness():
        while True:
            time.sleep(15)
            try:
                cfgd = cfg.get()
                if not cfgd.get("fb_enabled") or not os.path.exists("/dev/fb0"):
                    continue
                alive = False
                try:
                    for name in os.listdir("/proc"):
                        if not name.isdigit():
                            continue
                        try:
                            with open("/proc/%s/cmdline" % name, "rb") as fh:
                                if b"fb_render.py" in fh.read():
                                    alive = True
                                    break
                        except OSError:
                            continue
                except OSError:
                    pass
                if not alive:
                    print("[fnos-dashboard] fb_render 不在运行，自动拉起",
                          flush=True)
                    dash_http.restart_fb_renderer(cfg, var_dir, args.port)
            except Exception as e:
                print("[fnos-dashboard] fb 存活看门狗异常：%r" % e, flush=True)
    threading.Thread(target=_fb_liveness, daemon=True).start()

    print("[fnos-dashboard] python=%s (sys.executable=%r)"
          % (dash_config.python_exe(), sys.executable), flush=True)
    print("[fnos-dashboard] v%s listening on %s:%d, web=%s, config=%s"
          % (dash_config.APP_VERSION, args.host, args.port, args.web, cfg.path),
          flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        if unix_server is not None:
            unix_server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
