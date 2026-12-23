# neon-dashboard（状态监视）for 飞牛 fnOS

为飞牛 fnOS 打造的开源系统状态监视应用：**Web 只读面板**（局域网浏览器）+ **显示器直出**
（HDMI/VGA 帧缓冲，无需键鼠）+ **可扩展的用量模组系统**。遵循 FPK 规范打包（`appname=com.fnos.dashboard`）。

当前版本 **[0.4.2](CHANGELOG.md)**　·　[下载 AMD64 / ARM64 安装包](https://github.com/neon9809/fnos-dashboard/releases/tag/v0.4.2)

## 0.4.1 / 0.4.2 的原生分辨率、每核修复与显卡兼容说明

- **每核占用柱恢复**：修复每核 `total/idle` 接反导致柱形全为 0 的问题，总占用率、每根柱子与柱下百分比恢复一致。
- **设置页可选物理分辨率**：「显示器」选项卡直接通过 libdrm 读取当前屏幕支持的原生模式，标出首选与当前模式，不使用自定义 modeline，也不依赖 `fbset`。
- **15 秒测试确认**：测试期间服务端倒计时，未确认或手动取消会恢复原模式；只有点击「保留此分辨率」才写入配置，重启后自动应用。网页关闭不影响自动回滚；恢复未完成时不能确认，恢复本身连续失败时会释放 DRM 会话并退回原 `/dev/fb0` 输出。
- **DRM 直出不叠控制台文字**：选择并确认原生模式后，显示进程持有 DRM master，把画面写入自己的 dumb buffer，不再让 fbcon 控制台数字叠在仪表盘上；设置页预览改为读取最近渲染的完整帧。
- **升级注意**：走 DRM 原生模式时，`/dev/fb0` 自身尺寸可能仍保持原值（如 `1024×768`），以物理屏幕画面与设置页分辨率信息为准。从枚举、切换、回滚到重启后重新应用，任何一步失败都会回到原 `/dev/fb0` 输出，失败的模式不会写入配置。

### 显卡与显示器兼容说明

- **Intel 核显（已实机验证）**：现阶段仅承诺 Intel 核显可实现 libdrm 原生点对点分辨率选择与 DRM 直出，画面直接由 CRTC 扫描输出，避免与控制台文字重叠。
- **NVIDIA 显卡（暂不支持 DRM 点对点）**：受限于当前 Linux 环境下 NVIDIA 显卡驱动对 DRM/KMS 物理接口的默认支持情况，应用侧目前无法接管 NVIDIA 显卡的物理显示接口与原生分辨率。使用 NVIDIA 显卡的设备会自动沿用传统的 `/dev/fb0` 方案，在基础控制台输出上叠加绘制画面——分辨率跟随系统基础控制台默认（常见为 `800×600`），且可能与控制台上活动的文字出现重叠干扰。这在现阶段暂无应用层绕过办法，敬请使用 NVIDIA 显卡的用户理解；后续待底层驱动与系统环境完善支持后，应用会及时跟进适配。
- **其他平台（AMD / ARM 等）**：视本机内核 DRM/KMS 驱动的实际支持情况自动生效；若不支持或切换失败，均会自动回退到原 `/dev/fb0` 显示路径（ARM64 安装包已通过构建与 QEMU 校验，原生模式真机切换尚未在 ARM 显卡上验证）。

## 0.4.0 的低占用显示模式

给 NAS 接上 HDMI 或 VGA 显示器后，随包的 Rust 渲染器直接绘制画面，省去了在 NAS 上常驻的无头浏览器。中文字体随包提供，离线也能启动。系统、日历天气、用量拼卡、扩展模组和相册仍可完整轮播，局域网 Web 面板的访问方式保持不变。

当只有时钟变化时，渲染器复用已经画好的页面。正向屏只需传输页头。旋转屏更新对应区域后输出整帧，照片无需每秒重新读取和解码。

| 实测场景 | 结果 |
| --- | --- |
| AMD64 安装包 | 0.3.2 约 76.1 MiB，0.4.0 约 9.1 MiB，缩小约 88% |
| 800×600 开启直出并读取预览 | 后端、显示驱动和 Rust 渲染器合计占用约 55 MiB 内存（PSS） |
| 1920×1080 正向屏，只刷新时钟 | 进程间传输量从整帧的 8,294,400 字节降至 706,560 字节，减少约 91.5% |

数据来自 AMD64 签名测试包在 Linux 模拟帧缓冲上的测试。内存为一次采样，实际占用随分辨率、图片和模组变化。[查看测试方法与验收清单](native-renderer/ACCEPTANCE.md)

**从 0.3.2 升级**　原有 PNG / WebP 照片升级时保留，但不再显示。需要继续展示时，请将照片转为 JPG 后重新上传，单张不超过 2 MB 和 3200 万像素。

---

## 功能一览

### 显示器直出（默认 /dev/fb0，可选 DRM 原生模式）

- **原生渲染**使用 Taffy 的 Flexbox 与 Grid 排版，cosmic-text 按实际字形测宽，tiny-skia 与 resvg 绘制图形。Python 负责采集数据、轮播和写屏（fb0 或 DRM dumb buffer）；显示方向旋转由 Rust 直接输出整帧。
- **原生物理分辨率**：设置页通过系统 `libdrm` 枚举原生 connector 模式，测试 15 秒未确认自动回滚，确认后持久化指纹并在重启后重新匹配。不使用自定义 modeline 或 `fbset`。
- **离线启动**使用随包静态程序和中文字体，设置页可查看运行状态。渲染进程退出或超时后自动重启。
- **响应式布局**按屏幕比例切换宽屏、紧凑和竖屏排列。文字过长时先缩小再省略，限制在所属区域内。
- **页面轮换**依次显示系统、日历与天气、用量拼卡、自定义模组和相册，自动跳过未启用的内容。
- **系统页**：CPU（最忙 4 核柱状图：柱顶核温、柱下核号 + 频率，另附全核最高/最低/中位/平均与负载）、
  内存环（已用/缓存/可用/Swap）、网络（↓↑ 实时速率 + 累计）、温度传感器（≤4 全部列名，>4 出统计）、
  存储（一圈一卷：环心百分比 + 卷名 + 剩余；>12 卷时前 11 按用量降序 + 第 12 圈为全部卷合计）。
- **日历 + 天气**：横屏并排、竖屏上下排列，日历顶部大日期 + 星期、下方月历表；天气顶部当前温度、下方逐日预报。
- **用量模组拼卡**：官方 Plan 模组固定**半宽**，两张并排一屏；单张时右半页由相册按 `album_mode` 补位。
- 支持显示方向旋转（0°/90°/180°/270°）、屏幕尺寸（PPI 修正缩放）、主题与强调色实时同步。

### Web 只读面板（`http://<NAS>:<端口>/`）
- CPU（含每核心）/ 内存 / 存储 / 磁盘 IO / 网络 / 温度 / 系统信息卡片
- 6 款内置主题（午夜蓝 / 石墨黑 / 翡翠绿 / 日光橙 / 樱粉 / 云白）+ 12 色强调色 + 自定义颜色
- 卡片开关、刷新间隔、温度单位（℃/℉）；纯查看端，跟随全局配置
- 局域网内任何人可看；**不暴露任何密钥**（公开接口中的 API Key / 管理密码一律掩码）

### 设置页（唯一入口：飞牛桌面「状态监视设置」图标，管理员鉴权）
- 入口经飞牛统一网关校验登录态 + 管理员身份（`ui/config` 中 `allUsers: false`，普通用户不可见）
- 左侧配置（主题 / 显示 / 显示器 / 模组 四个选项卡），右侧**显示器实时预览**（读取显示控制器最近渲染的完整帧）
- 显示器：帧缓冲输出开关、屏幕尺寸、显示方向、渲染内核状态、物理输出原生模式（测试 / 保留 / 立即恢复）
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
- 模组返回的数值若为 NaN / Infinity 等无效值，显示器按未知显示「--」，不会中断出图

官方预装：**volc-plan**（火山方舟 Plan：Coding / Agent，5h/周/月窗口）、**glm-plan**（智谱 GLM Coding Plan）、
**minimax-plan**（MiniMax M Plan）、**kimi-plan**（Kimi Coding Plan）。

### 相册（显示器轮换）
- 仅支持 **JPG**，单张不超过 **2MB** 和 **3200 万像素**。通过解码校验后才替换 `var/photos/` 中的原图，任意比例按 cover 裁切上屏。
- 旧版本上传的 PNG / WebP 不再显示（文件保留在磁盘上），重新上传一张 JPG 即可
- `album_mode`：`filler`（只补 Plan 拼卡页的空半页，默认）/ `page`（独立整屏页）/ `both`

### 安装 / 配置 / 卸载向导
- **安装**：[MITNC-1.0 许可证](LICENSE)说明、服务端口（`service_port=${wizard_port}`，默认 8199）、主题、面板刷新间隔、轮换间隔、温度单位、显示器输出开关
- **配置**：主题 / 刷新 / 轮换 / 温度单位 / 显示器输出
- **卸载**：数据处理「保留数据（默认）｜清除全部数据（配置 / 模组 / 相册 / 日志）」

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
- 应用以专用用户运行（`config/privilege`: run-as package + `join-groups: ["video"]`，读写 `/dev/fb0` 和 `/dev/dri/card*` 需要）
- 卸载「清除数据」会清空 `TRIM_PKGVAR` 与 `TRIM_PKGETC` 内容（含隐藏文件）；`uninstall_init` 记录向导选择，
  `uninstall_callback` 拿不到环境变量时回退读取；清理失败会如实写入日志

---

## 显示器运行方式

- 默认使用 `/dev/fb0` 路径：从 `/sys/class/graphics/fb0/` 读取尺寸、色深和每行字节数，当前支持 32 bpp BGRA，写屏时保留行尾填充。
- 渲染进程通过匿名管道接收 JSON，返回长度和 BGRA 像素。未旋转且只有页头变化时，只传输并写入顶部几行；旋转方向下由 Rust 输出显示器方向的整帧。
- 设置页可选择原生物理输出模式：只枚举系统 libdrm 报告的 connector 原生 `modes[]`（不使用自定义 modeline），测试期间由显示进程持有 DRM master 并把 BGRA 帧写入自己的 dumb buffer，因此不会叠加 fbcon 控制台文字。15 秒未确认自动回滚，确认后才写入配置；应用需通过 video 组具备对应 `/dev/dri/card*` 的读写权限。
- `/api/fb/boot` 报告原生进程、当前页、页数和错误。设置页预览优先读取显示控制器最近渲染的完整帧（DRM 直出时不依赖旧 fb0 内容）。Web 面板仍可独立使用。
- 分辨率测试通过 `var_dir` 下私有目录中的 Unix socket（0700 目录、0600 socket，Linux 校验 `SO_PEERCRED`）在 HTTP 后端与显示进程之间传递；客户端只提交 libdrm 枚举出的 mode token，后端只接受通过测试确认的原生时序指纹。
- 升级时保留用户数据。旧版本遗留的 `var/obscura/` 缓存不会再被加载，确认无需回退后可自行清理。

## 目录结构

```
fnos-dashboard/
├── app/                    # 打包后 → target（TRIM_APPDEST）
│   ├── bin/
│   │   ├── dashboard.py    # 后端入口：装配 + HTTP 服务 + 后台线程（看门狗）
│   │   ├── dash_config.py  # 配置读写、白名单校验、python_exe()
│   │   ├── dash_stats.py   # /proc 系统状态采集
│   │   ├── dash_modules.py # 日历/天气 + .neon-dash 扩展模组（子进程隔离、预装）
│   │   ├── dash_http.py    # HTTP API、鉴权、静态页、相册
│   │   ├── fb_render.py    # 采集、轮播和写入 /dev/fb0
│   │   ├── fb_native.py    # 进程通信和架构选择
│   │   ├── neon_crypto.py  # .neon-dash 签名验证（纯标准库 ed25519）
│   │   ├── neon_mod_runner.py  # 模组子进程执行器
│   │   └── *.neon-dash     # 官方预装模组（构建产物）
│   ├── web/                # Web 面板（index.html）+ 设置页（settings.html）
│   ├── fonts/              # NotoSansSC-Regular.otf（OFL，随包中文字体）
│   └── ui/                 # 桌面入口配置（仅「状态监视设置」，管理员）
├── neon-dash/              # 模组开发者套件（ndash.py / MODULE_SPEC.md / preview.py / example/）
├── cmd/                    # FPK 生命周期脚本（main / install / upgrade / uninstall / config）
├── config/                 # privilege（run-as package + video 组）+ resource
├── wizard/                 # 安装 / 配置 / 卸载向导
├── docs/打包上架指南.md     # 给打包同事的交接文档（证书、fnpack、上架）
├── tools/                  # 图标生成、打包转发脚本
├── manifest                # 应用标识、版本、端口及平台
├── native-renderer/        # Rust 布局、字体、图形、相册，验收清单与第三方许可声明
└── build.sh                # 构建入口
```

## 构建与打包

在 Linux 上准备 Python 3.12、Pillow、Rust stable、fnpack 1.3.4。Pillow 用于预览图的自动化检查。运行时渲染器随包提供。

```bash
rustup target add x86_64-unknown-linux-musl aarch64-unknown-linux-musl
bash build.sh --arch all --nosign
python3 tools/verify_native_fpk.py dist/*_all.fpk --e2e --output dist/installed
```

默认生成 `dist/com.fnos.dashboard_<版本>_all.fpk`，供本地手动安装测试。同一个包包含两份静态可执行文件，启动时根据 CPU 选择一个。所有页面共用同一套源码和测试。

[飞牛 manifest 规范](https://developer.fnnas.com/docs/core-concepts/manifest/) 对 `platform=all` 有架构相关二进制限制。商店构建可使用 `--arch x86` 和 `--arch arm`。详见[构建指南](docs/打包上架指南.md)和[原生渲染验收清单](native-renderer/ACCEPTANCE.md)。

正式发布按架构提供两个签名安装包。触发方式与证书配置见[构建指南](docs/打包上架指南.md)。

本地预览（无需 fnOS）：`python3 app/bin/dashboard.py --host 127.0.0.1 --port 8199 --web app/web --allow-loopback-admin`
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
| `/api/photos/current` `info` | GET | 管理员 | 相册当前图 / 状态 |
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

## 旧版真机记录（1.2.1202 / Debian 12 / x86_64）

- 80 线程双路 Xeon、3 卷、8 温度传感器、真实网卡速率；800×600 显示器（紧凑档）与宽屏（标准档）均实测
- 4 个官方模组半宽拼卡、日历 + 天气、相册、主题/强调色实时同步
- 统一网关管理员入口、公开接口脱敏、管理接口 403、卸载「清除数据」、安装/配置/卸载向导
