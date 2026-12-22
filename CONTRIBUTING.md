# 参与开发（Contributing Guide）

欢迎加入 fnos-dashboard 开发！无论是修 Bug、新功能、新模组还是文档，都欢迎提交 Pull Request。
本文是面向整个项目的开发文档；显示器模组（.neon-dash）的专项规范见 [neon-dash/MODULE_SPEC.md](neon-dash/MODULE_SPEC.md)。

## 架构总览

```
fnOS 设备
├── dashboard.py          后端入口：装配并启动 HTTP 服务
│   ├── dash_config.py    配置读写 / 白名单校验（etc/config.json）
│   ├── dash_stats.py     /proc 采集（CPU/内存/磁盘/网络/温度）
│   ├── dash_modules.py   日历 / 天气（Open-Meteo + 和风）/ .neon-dash 扩展模组
│   └── dash_http.py      HTTP API / 静态页 / fb 渲染进程管理 / 帧预览
├── fb_render.py          显示器渲染器：拉取 API → 绘制 /dev/fb0
├── neon_crypto.py        .neon-dash ed25519 签名验证（纯标准库）
├── app/web/              前端：面板（app.js）+ 设置页（settings.js），原生 JS 无构建
├── app/ui/               桌面入口（统一网关 app.sock + 局域网端口）
├── cmd/                  FPK 生命周期脚本（start/stop/install/upgrade/config）
├── neon-dash/            模组开发者套件（ndash.py 打包签名 / preview.py 预览器）
└── tools/pack_fpk.py     .fpk 打包（官方格式，可复现构建）
```

数据流：前端/渲染器 → `GET /api/status`、`/api/modules` → 后端采集 + 模组缓存 → JSON。
显示器与 Web 面板共用同一后端与配置，主题/强调色实时同步。

## 开发环境

要求：Python ≥ 3.9（纯标准库即可跑通全部后端功能）、构建及端到端测试使用 Python 3.12、Pillow 和 Rust stable。

```bash
# 启动后端（macOS/Linux 均可；macOS 下部分 /proc 数据显示 "--" 属正常）
python3 app/bin/dashboard.py --host 127.0.0.1 --allow-loopback-admin --port 8199 --web app/web

# 设置页（含帧缓冲实时预览）：http://127.0.0.1:8199/settings
# 面板：http://127.0.0.1:8199/

# 显示器渲染离线预览（无需真机 fb）：
cargo build --locked --release --manifest-path native-renderer/Cargo.toml
python3 tools/native_preview.py

# 指定配置/数据目录（模拟 fnOS 布局）：
python3 app/bin/dashboard.py --host 127.0.0.1 --allow-loopback-admin --port 8199 --web app/web \
    --config /tmp/t/etc/config.json --var /tmp/t/var
```

## 各模块开发要点

### 后端（dash_*.py）
- **配置**：所有可写字段必须在 `dash_config.Config.update()` 白名单校验、`_sanitize()` 清洗，
  禁止直接透传用户输入。新增配置字段 = `DEFAULT_CONFIG` + `_sanitize` + `update` 三处。
- **访问模型**：管理面 = 统一网关管理员（X-Trim-Isadmin）或本机回环（Host 须为本机）；
  非可信请求敏感字段必须经 `_public_cfg` 掩码。
- **渲染进程管理**：`fb_restart_needed(prev, cur)` 为值比较语义——只有
  `fb_enabled / fb_rotate / screen_inches` 真变化才重启渲染进程，其余配置一律热加载
  （渲染器每秒轮询配置）。新增「需重启」字段前先考虑能否热加载。

### 显示器渲染

- `app/bin/fb_native.py` 按架构选择程序，生成轮播列表，校验返回的帧长和读写超时，并把 NaN / Infinity 归为未知后再发给渲染器。`fb_render.py` 独立拉取模组数据，控制重启和写屏；显示方向的旋转由 Rust 输出整帧。
- 相册只收 JPG（不超过 2MB 和 3200 万像素）。上传校验与显示共用原生解码器，修改格式或上限时同步 `dash_http.py`、`fb_native.py`、`media.rs` 和设置页。
- `native-renderer/THIRD-PARTY-NOTICES.md` 列出静态二进制链接的全部第三方库及许可全文，随包放在 `app/bin/native/`。改动 `Cargo.lock` 后要重新生成。
- `native-renderer/src/dashboard.rs` 和 `dashboard/pages.rs` 描述页面，`layout.rs` 统一计算边界。添加卡片时在布局测试中覆盖窄屏、长中文、空数据和满载情况。
- 文字和图形必须落在分配的区域内，只有页头变化时要验证局部刷新与整帧逐字节一致。
- 主题色需同步 Web 样式、面板与设置页、`fb_render.PALETTES` 和 `fb_native.PANELS`。
- `neon-dash/preview.py` 是模组作者的独立预览工具。显示器的实际效果用 `tools/native_preview.py` 检查。

### 前端（app/web/）
- 原生 ES5 风格 JS，无构建步骤；改动后 `node --check` 校验语法。
- 设置页保存载荷为**全量字段**，后端做白名单校验——新增字段需同步 `settings.js save()`。

### 模组（neon-dash/）
- 规范见 [neon-dash/MODULE_SPEC.md](neon-dash/MODULE_SPEC.md)；`get_payload(config)` 返回
  `{title, subtitle, lines, bars, text}`，渲染上限 lines 8 条 / bars 4 条（注意截断）。
- 模组版本号变更才会被真机 `preinstall` 覆盖升级；签名由 CI 用 `secrets.NDASH_SIGNING_KEY` 完成。
- 官方模组（volc-plan / glm-plan）源码在 `neon-dash/example/`，修改后必须升版本号。

## 提交前自检清单

```bash
python3 -m py_compile app/bin/*.py                  # 后端语法
node --check app/web/assets/app.js && node --check app/web/assets/settings.js
for f in cmd/* build.sh; do bash -n "$f" || exit 1; done
cargo fmt --manifest-path native-renderer/Cargo.toml --check
cargo test --locked --release --manifest-path native-renderer/Cargo.toml
cargo build --locked --release --manifest-path native-renderer/Cargo.toml
python3 -m unittest discover -s tests -v
python3 tests/native_e2e.py --output dist/e2e
```

完整的包内测试和真机检查项见[验收清单](native-renderer/ACCEPTANCE.md)。

## 构建与发布

```bash
export NDASH_KEY=/path/to/neon-dash.secret   # 官方模组签名私钥（可选）
bash build.sh --arch all --nosign              # 双架构本地测试包
```

正式发布流程（维护者）：
1. 同步 `manifest` 的 `version` 和 `app/bin/dash_config.py` 的 `APP_VERSION`。在 `CHANGELOG.md` 写入本版变更，将升级要点写入 `manifest` 的单行 `changelog`。
2. 推送与版本一致的 `vX.Y.Z` 或 `beta-X.Y.Z` 标签。正式版也可以用 `release: vX.Y.Z [release-fpk]` 作为合并到 `main` 的提交首行，由 CI 在校验通过后创建标签。详见[构建指南](docs/打包上架指南.md)。
3. CI（`.github/workflows/fpk-release.yml`）自动：冒烟测试 → 图标 → 模组签名 →
   fpk 打包 → 结构校验 → 附着到 GitHub Release。

## Pull Request 流程

1. Fork / 建分支（`feat/xxx`、`fix/xxx`），一个 PR 聚焦一件事。
2. 提交信息用一句话说明**用户可感知的变化**（如 `beta-0.0.16：修复保存后显示器卡死…`）。
3. PR 描述里写清：改了什么、为什么、如何验证（贴自检清单结果或截图）。
4. 涉及显示器渲染请附 preview.py 或真机帧预览截图。
5. 不要提交：私钥、API Key、真机配置、临时产物（dist/、__pycache__、.log/）。

## 安全基线

- 新增任何接受用户输入的接口：白名单校验 + 长度截断，遵循既有访问模型（管理面仅本机）。
- 引入第三方依赖前先讨论——本项目以「纯 Python 标准库、零构建」为设计原则。
- 发现安全问题请勿公开提 Issue，通过项目主页联系方式私下报告。

有拿不准的设计，先开 Issue/Discussion 聊一下再动手，欢迎交流！
