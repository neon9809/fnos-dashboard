# neon-dashboard（状态监视）for 飞牛 fnOS

为飞牛 fnOS 打造的开源系统状态监视应用：**Web 只读面板**（局域网浏览器）+ **显示器直出**
（HDMI/VGA 帧缓冲，无需键鼠）+ **可扩展的用量模组系统**。遵循 FPK 规范打包（`appname=neon-dashboard`）。

当前版本：**0.2.0**（`manifest` 的 `version` 与 `app/bin/dash_config.py` 的 `APP_VERSION` 保持一致）。

---

## 功能一览

### 显示器直出（/dev/fb0）
- **渲染管线**：显示器页面是内置 HTML（`app/web/fb.html`），由内置无头渲染内核 **Obscura**（Rust+V8，
  兼容 CDP，Apache-2.0）渲染并截图，直接写入帧缓冲（BGRA）。排版交给浏览器引擎，Python 不手工对位。
- **渲染内核**：Obscura v0.2.9 随安装包按架构内置（x86_64 / arm64 分别出包，各约 70MB），
  首次启用自动校验 SHA256 并解包到 `var/obscura/`（约 220MB），**全程离线、无需联网下载**；
  启动时自动加载随包中文字体（`app/fonts/NotoSansSC-Regular.otf`）与系统字体目录；
  设置页「渲染内核」卡实时显示解包/就绪/失败状态；渲染进程有看门狗，挂掉自动拉起。
- **自适应两档**：按屏幕宽高比自动切换——标准档（ar ≥ 1.4，宽屏）与紧凑档（ar < 1.4，如 800×600）。
- **页面轮换**：系统页 → 日历 + 天气 → 用量模组半宽拼卡（每页 2 张）→ 相册页；轮换间隔可配。
- **系统页**：CPU（最忙 4 核柱状图：柱顶核温、柱下核号 + 频率，另附全核最高/最低/中位/平均与负载）、
  内存环（已用/缓存/可用/Swap）、网络（↓↑ 实时速率 + 累计）、温度传感器（≤4 全部列名，>4 出统计）、
  存储（一圈一卷：环心百分比 + 卷名 + 剩余；>12 卷时前 11 按用量降序 + 第 12 圈为全部卷合计）。
- **日历 + 天气**：两张竖卡并排——日历顶部大日期 + 星期、下方月历表；天气顶部当前温度、下方逐日预报。
- **用量模组拼卡**：官方 Plan 模组固定**半宽**，两张并排一屏；单张时右半页由相册按 `album_mode` 补位。
- 支持显示方向旋转（0°/90°/180°/270°）、屏幕尺寸（PPI 修正缩放）、主题与强调色实时同步。

### Web 只读面板（`http://<NAS>:<端口>/`）
- CPU（含每核心）/ 内存 / 存储 / 磁盘 IO / 网络 / 温度 / 系统信息卡片
- 6 款内置主题（午夜蓝 / 石墨黑 / 翡翠绿 / 日光橙 / 樱粉 / 云白）+ 12 色强调色 + 自定义颜色
- 卡片开关、刷新间隔、温度单位（℃/℉）；纯查看端，跟随全局配置
- 局域网内任何人可看；**不暴露任何密钥**（公开接口中的 API Key / 管理密码一律掩码）

### 设置页（唯一入口：飞牛桌面「状态监视设置」图标，管理员鉴权）
- 入口经飞牛统一网关校验登录态 + 管理员身份（`ui/config` 中 `allUsers: false`，普通用户不可见）
- 左侧配置（主题 / 显示 / 显示器 / 模组 四个选项卡），右侧**显示器实时预览**（帧缓冲真图）
- 显示器：帧缓冲输出开关、屏幕尺寸、显示方向、渲染内核状态
- 模组：内置模组开关；扩展模组（.neon-dash）安装 / 启用 / 卸载 / 信任密钥管理；**相册**上传/删除
- 「保存并同步」后约 2 秒内生效

### 内置模组（设置页开关）
| 模组 | 说明 | 数据来源 |
|------|------|----------|
| 日历 | 月历 + 今日高亮 + 大日期 / 星期 | 本地计算 |
| 天气 | 当前温度 + 逐日预报 | **Open-Meteo**（免密钥，默认）；可选 **和风天气**（需 API Key，含花粉过敏指数等生活指数），城市/位置可配 |

### 扩展模组（.neon-dash）
- 社区/自定义模组以 `.neon-dash`（ZIP）安装：`manifest.json` + Python 入口 `mod.py`（实现 `get_payload(config)`）
- **ed25519 签名校验**：未签名/未知签名者 → 风险告知后允许；签名与内容不符 → 拒绝安装
- 模组在独立子进程执行（`neon_mod_runner.py`，15s 超时），崩溃/挂起不影响主程序
- `app/bin/*.neon-dash` 为**官方预装包**：启动时按内容摘要比对自动更新（改了源码没 bump 版本也会覆盖）
- 官方 Plan 类模组由服务端统一补 `layout: half`（无论模组版本/报错兜底，都保持半宽拼卡）

官方预装：**volc-plan**（火山方舟 Plan：Coding / Agent，5h/周/月窗口）、**glm-plan**（智谱 GLM Coding Plan）、
**minimax-plan**（MiniMax M Plan）、**kimi-plan**（Kimi Coding Plan）。

### 相册（显示器轮换）
- 上传图片存 `var/photos/`（任意比例，cover 裁切上屏）
- `album_mode`：`filler`（只补 Plan 拼卡页的空半页，默认）/ `page`（独立整屏页）/ `both`

### 安装 / 配置 / 卸载向导
- **安装**：MIT 许可展示、服务端口（`service_port=${wizard_port}`，默认 8199）、主题、面板刷新间隔、轮换间隔、温度单位、显示器输出开关
- **配置**：主题 / 刷新 / 轮换 / 温度单位 / 显示器输出
- **卸载**：数据处理「保留数据（默认）｜清除全部数据（配置 / 模组 / 相册 / 日志 / 渲染内核）」

---

## 访问与安全模型

| 面 | 谁可以访问 | 说明 |
|---|---|---|
| 只读面板 `/`、`/api/status`、`/api/config`、`/api/modules` | 局域网任何人 | 数据只读；**配置中的密钥、管理密码一律掩码**（与请求者身份无关） |
| 设置页 `/settings` 与管理接口 `/api/settings`、`/api/fb/*`、`/api/ext/*`、`/api/photos/*` | 仅管理员 | 飞牛统一网关（Unix Socket + `X-Trim-Isadmin` 头）；或 TCP 回环 + Host 指向本机；或 `X-Admin-Token`（`admin_password` 派生） |
| `GET /api/settings` | 仅管理员 | 返回完整配置（含明文密钥），供设置页编辑 |

- 公开数据接口（`/api/status` `/api/config` `/api/modules`）**永远脱敏**：`qweather_key`、`admin_password`、
  扩展模组配置里键名含 key/token/secret/passw 的字段都只回 `••••••••`
- 管理接口有 Host 校验（防 DNS rebinding）、静态文件路径穿越防护、配置更新白名单校验
- 应用以专用用户运行（`config/privilege`: run-as package + `join-groups: ["video"]`，写 `/dev/fb0` 需要）
- 卸载「清除数据」会清空 `TRIM_PKGVAR` 与 `TRIM_PKGETC` 内容（含隐藏文件）；`uninstall_init` 记录向导选择，
  `uninstall_callback` 拿不到环境变量时回退读取；清理失败会如实写入日志

---

## GPU-less 渲染细节（显示器）

- 帧缓冲信息来自 `/sys/class/graphics/fb0/{virtual_size,bits_per_pixel,stride}`
- Obscura `serve` 通过浏览器级 CDP WebSocket 驱动（`--ready-file` 输出地址），页面由 `/fb` 提供
- 渲染进程 `/api/fb/boot` 状态机：`pending → probe → extract → browser-ready → page-ready → ready / error`
- 后端每 2 秒轮询配置（配置向导 / 手动覆盖也能生效），15 秒看门狗检查 `fb_render.py` 存活
- 安装包按架构拆分：`x86_64` 包（`platform=x86`）与 `arm64` 包（`platform=arm`）各自内置对应内核，
  不要把两种架构塞进同一个 `platform=all` 包（fnOS 官方规范要求）

## 目录结构

```
fnos-dashboard/
├── app/                    # 打包后 → target（TRIM_APPDEST）
│   ├── bin/
│   │   ├── dashboard.py    # 后端入口：装配 + HTTP 服务 + 后台线程（内核解包 / 看门狗）
│   │   ├── dash_config.py  # 配置读写、白名单校验、python_exe()
│   │   ├── dash_stats.py   # /proc 系统状态采集
│   │   ├── dash_modules.py # 日历/天气 + .neon-dash 扩展模组（子进程隔离、预装）
│   │   ├── dash_http.py    # HTTP API、鉴权、静态页、相册
│   │   ├── fb_render.py    # 显示器渲染器（内置 Obscura 截图 → /dev/fb0）
│   │   ├── neon_crypto.py  # .neon-dash 签名验证（纯标准库 ed25519）
│   │   ├── neon_mod_runner.py  # 模组子进程执行器
│   │   └── *.neon-dash     # 官方预装模组（构建产物）
│   ├── web/                # Web 面板 + 设置页 + fb.html（显示器页面）
│   ├── fonts/              # NotoSansSC-Regular.otf（OFL，随包中文字体）
│   ├── obscura/            # Obscura 归档（构建时注入）+ LICENSE + build.json（架构/摘要）
│   └── ui/                 # 桌面入口配置（仅「状态监视设置」，管理员）
├── neon-dash/              # 模组开发者套件（ndash.py / MODULE_SPEC.md / preview.py / example/）
├── cmd/                    # FPK 生命周期脚本（main / install / upgrade / uninstall / config）
├── config/                 # privilege（run-as package + video 组）+ resource
├── wizard/                 # 安装 / 配置 / 卸载向导
├── docs/打包上架指南.md     # 给打包同事的交接文档（证书、fnpack、上架）
├── tools/                  # 图标生成、打包转发脚本
├── manifest                # neon-dashboard, version/服务端口；构建时按架构改写 platform=x86|arm
├── obscura.lock.json       # 内置 Obscura 版本/资产/SHA256 锁定清单
└── build.sh                # 构建入口（--arch x86|arm 分别出包）
```

## 构建与打包

> 完整流程（证书准备、fnpack、自检、提交商店）见 **[docs/打包上架指南.md](docs/打包上架指南.md)**。

```bash
# 开发者证书（FPK 签名，上架必须）：导入一次，或 export FPK_KEY / FPK_CERT
fnpack cert import -key ./developer.key -crt ./developer.crt
# 官方模组签名私钥（可选；不设则官方 .neon-dash 为「未签名」）
export NDASH_KEY=/path/to/neon-dash.secret
bash build.sh --arch x86   # 生成 dist/neon-dashboard_<ver>_x86_64.fpk（内置 linux x86_64 Obscura 内核）
bash build.sh --arch arm   # 生成 dist/neon-dashboard_<ver>_arm64.fpk（内置 linux arm64 Obscura 内核）
# 两个包各自独立签名/上架；本地未签名调试可加 --nosign
bash build.sh --prepare    # 只准备图标/模组/权限，不下载内核、不生成包
```

`build.sh --arch` 会按 `obscura.lock.json` 下载并校验对应架构的 Obscura 归档（缓存于 `.build-cache/obscura/`），
写入 `app/obscura/build.json` 并把该包 `manifest` 的 `platform` 设为 `x86` 或 `arm`（fnOS 规范：含原生二进制不共用 `all`）。

CI（`.github/workflows/fpk-release.yml`）：推 `vX.Y.Z` 标签（须与 `manifest` 版本一致）或手动触发；
Secrets：`FPK_SIGNING_KEY` / `FPK_SIGNING_CERT`（证书，不配只出未签名包）、`NDASH_SIGNING_KEY`（可选）。

本地预览（无需 fnOS）：`python3 app/bin/dashboard.py --port 8199 --web app/web`
- fnOS 安装后桌面只有「**状态监视设置**」图标（管理员）；面板用 `http://<NAS>:<端口>/` 直接看
- 显示器模式在设置页「显示器」里开关；`cmd/main` 启动时拉起 `fb_render.py`

## 配置文件

`etc/config.json`（FPK 安装后由系统挂载到 `@appconf`）：

```json
{
  "theme": "midnight", "accent": "", "refresh": 2, "temp_unit": "C",
  "fb_enabled": true, "rotate_seconds": 15, "screen_inches": 0, "fb_rotate": 0,
  "modules": { "calendar": true, "weather": true },
  "weather_city": "北京", "weather_provider": "open-meteo",
  "ext_modules": { "volc-plan": { "enabled": true, "config": { "plan_type": "coding" } } },
  "album_mode": "filler", "admin_password": ""
}
```

`TRIM_PKGVAR/config.json` 存在时整文件覆盖（手动覆盖通道）。

## API

| 端点 | 方法 | 访问 | 说明 |
|------|------|------|------|
| `/` `/assets/*` | GET | 局域网 | 只读面板 |
| `/api/status` | GET | 局域网 | 系统 JSON 快照 + 当前配置（脱敏） |
| `/api/modules` | GET | 局域网 | 已启用模组数据 + 配置（脱敏） |
| `/api/config` | GET | 局域网 | 显示配置（脱敏） |
| `/api/photos/current` `info` | GET | 局域网 | 相册当前图 / 状态 |
| `/settings` | GET | 管理员 | 设置页 |
| `/api/settings` | GET / POST | 管理员 | 完整配置读取 / 保存（白名单 + 原子写盘） |
| `/api/fb/info` `dump.png` `boot` | GET | 管理员 | 显示器状态 / 预览图 / 渲染内核状态 |
| `/api/ext/*` | GET / POST | 管理员 | 模组列表、安装、启停、卸载、信任密钥 |
| `/api/photos/upload` `current` | POST / DELETE | 管理员 | 相册上传 / 删除 |

## 开发者文档

- [`CONTRIBUTING.md`](CONTRIBUTING.md) —— 架构总览、开发环境、自检清单、PR 流程
- [`neon-dash/MODULE_SPEC.md`](neon-dash/MODULE_SPEC.md) —— .neon-dash 模组规范
- [`neon-dash/preview.py`](neon-dash/preview.py) —— 模组实时预览器
- [`neon-dash/ndash.py`](neon-dash/ndash.py) —— 打包 / 签名 / 验证
- [`docs/打包上架指南.md`](docs/打包上架指南.md) —— 打包上架交接

## 已在真实 fnOS 上验证（1.2.1202 / Debian 12 / x86_64）

- 80 线程双路 Xeon、3 卷、8 温度传感器、真实网卡速率；800×600 显示器（紧凑档）与宽屏（标准档）均实测
- HTML 渲染管线（chrome-headless + DevTools WebSocket → /dev/fb0）全链路（0.2.x 历史记录；0.3.0 起渲染内核改为内置 Obscura）
- 4 个官方模组半宽拼卡、日历 + 天气、相册、主题/强调色实时同步
- 统一网关管理员入口、公开接口脱敏、管理接口 403、卸载「清除数据」、安装/配置/卸载向导
