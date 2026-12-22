# 原生显示器迁移与验收

## 实施顺序

1. 固定现有系统页、日历天气、模组和相册的顺序、数据契约和异常行为。
2. 用 Taffy 约束子容器，用 cosmic-text 测量和裁剪文字。渲染器复用字体、图标和布局，只有页头变化时复用主体。旋转屏更新页头对应的区域后输出整帧。
3. 启动、看门狗、设置、预览和构建只使用原生内核。打包前检查架构，解包后检查内容和可执行权限。
4. 在临时目录启动真实 HTTP 后端和渲染进程，通过管理 API 改配置、上传相册、轮转和停止。模拟 Linux 显示设备、sysfs 和外部天气 HTTP 服务，使用真实后端和原生程序。
5. 检查测试生成的画面。记录自动化验证的范围和仍需真机验证的项目。

## 检查表

- [x] 系统页覆盖 CPU、内存、网络、传感器、存储卷，检查 0、1、12 和超过 12 卷。
- [x] 检查横屏、紧凑、竖屏、超长中文、六套主题、强调色与摄氏/华氏切换。
- [x] 验证日历与天气单开、双开、预报、缓存与错误状态。
- [x] 验证用量卡配对、单卡相册补位、计时与节奏、自定义列表与进度条。
- [x] 验证 JPEG（0.4.0 起相册只收 JPG、单张不超过 2MB 和 3200 万像素），替换与删除，三种相册模式。上传截断图片或像素超限图片时保留原图。
- [x] 检查时钟增量帧等于全帧，四个旋转方向、行填充、超时、重启和关闭。旋转屏更新时钟不重新读取照片，从 180° 切回 0° 时首帧完整刷新。
- [x] 旋转由 Rust 输出：3×2 与 71×45 画布逐像素核对映射；真实页面在 90/180/270° 下与旧 Python 实现逐字节一致，旧实现再与 Pillow 对照。
- [x] 模组数值含 NaN / Infinity、溢出或非数字字符串时按未知处理，出图与显式 `None` 逐字节一致。
- [x] 运行 Rust 与 Python 测试（含 Node.js 设置页回归）、端到端测试和脚本语法检查。Linux CI 覆盖 AMD64 与 QEMU 模拟 ARM64。
- [x] 检查包内无浏览器、无旧版 HTML 显示页，AMD64 和 ARM64 启动选择正确，解包后完成一次完整轮播并返回系统页。
- [ ] 在 fnOS 实机验收显示权限、色序、方向、升级和长时间运行。

## 本地复现

Linux 环境需要 Python 3.12、Pillow、Node.js、Rust stable 和 fnpack 1.3.4。ARM64 模拟测试还需要 qemu-aarch64。

```bash
cargo fmt --manifest-path native-renderer/Cargo.toml --check
cargo test --release --locked --manifest-path native-renderer/Cargo.toml
cargo build --release --locked --manifest-path native-renderer/Cargo.toml
python3 -m unittest discover -s tests -v
python3 tests/native_e2e.py --output dist/e2e
python3 tools/native_preview.py --output dist/previews
rustup target add x86_64-unknown-linux-musl aarch64-unknown-linux-musl
bash build.sh --arch all --nosign
python3 tools/verify_native_fpk.py dist/*_all.fpk --e2e --output dist/installed
python3 tools/verify_native_fpk.py dist/*_all.fpk --qemu-aarch64 qemu-aarch64
python3 tools/native_bench.py --binary dist/build-all/app/bin/native/x86_64/fnos-native-renderer
```

- 系统页用 11 组尺寸 × 11 种卷数，模组用 7 组尺寸 × 7 种页面。逐节点检查正面积、父容器边界和同级交叠。
- 端到端测试在临时目录启动实际 HTTP 服务，通过管理 API 保存设置、启停显示器、上传和删除照片。每行附加 64 字节填充，检查读回预览尺寸、颜色和填充完整性。
- 天气走本地 HTTP 服务，地理解析、当前温度和五天预报均由应用处理。模拟模组使用正式子进程执行器，验证用量卡、列表和进度条。只在实际写屏后读取页面状态，检查系统 → 日历天气 → 用量与照片 → 扩展 → 相册 → 系统。
- ARM64 模式下在临时副本中指定系统架构，运行包内 ARM64 ELF。宿主机仍负责 Python 服务和设备模拟。
- 性能脚本针对 1920×1080，预热后交替修改 CPU 用量和时钟。记录 Rust 进程 PSS、CPU 时间、管道传输量和延时。端到端测试另记录 800×600 下三个常驻进程的 PSS 快照。真机应同屏、同配置、同刷新率对比旧版。

## 实验分支签名测试包

在 `experimental/native-renderer` 分支推送的最新提交说明中加入 `[sign-amd64]`，或在该分支手动触发实验工作流，可在双架构检查通过后构建 AMD64 测试包。
仅签包步骤使用 `FPK_SIGNING_KEY` 和 `FPK_SIGNING_CERT`。缺少任一项即中止，内置模组不另行签名。
工作流核对证书指纹、文件摘要、架构和静态链接，再对签名包执行完整轮播。产物 `fnos-dashboard-amd64-signed` 保留 7 天，包含 FPK 和 SHA-256 校验文件。

## 本地测量记录

下表为双架构测试包在共享 Linux 测试环境中的单次记录，未连接物理屏幕。预览使用模拟天气和模组数据。

| 场景 | 测量结果 |
| --- | --- |
| 800×600 开启显示器并读取预览 | 后端、Python 显示驱动、原生进程合计 PSS 56,353 KiB，约 55.0 MiB |
| 1920×1080 系统页，30 对全帧和时钟帧 | Rust 单进程 PSS 20,844 KiB，约 20.4 MiB |
| 1920×1080 数据传输 | 全帧 8,294,400 字节，页头 706,560 字节，时钟刷新传输量减少约 91.5% |

以上数字仅描述本次采样，无法直接推算实际 NAS 的内存峰值或相对旧版的性能提升。

0.4.0 在 macOS Intel i9 构建上另测得（仅供量级参考，弱 CPU 会相应变慢）：1920×1080 未旋转整帧中位 15 ms、仅页头约 1 ms；
旋转 90° 时绘制加旋转合计中位 23 ms，而此前 Python 逐像素旋转一步就需要约 48 ms。

## 0.4.1 原生分辨率与每核占用回归

- [x] 两帧 `/proc/stat` 测试同时断言总 CPU `usage=50.0` 与每核 `cores=[50.0]`，防止每核 `total/idle` 再次接反导致柱形全为 0。
- [x] 自动测试覆盖 libdrm 原生 mode 枚举与 token 指纹（含同名不同刷新率的 `800×600`）、15 秒单调时钟自动回滚、手动取消、回滚失败禁止确认、恢复连续失败 4 次后释放 DRM 会话并强制退回 fb0、并发确认互斥、普通配置保存不可绕过确认、进程退出清理、启动从 `config.json` 读取持久化指纹及 Linux 权限/包内文件检查。
- [x] HP i5-4590（i915 / VGA-1，`video` 组权限）+ SONGZUO 1280×800 屏实机验证：从 fbcon `1024×768` 选择 libdrm 首选原生 `1280×800 @ 59.81Hz`（flags `0x5`）经 DRM 直出上屏，控制台数字不再叠在画面上；设置页预览改为读取最近渲染帧。
- [ ] 三台目标主机全部安装签名正式包后，核对各自下拉列表均来自本机实时 libdrm 原生模式，并验证确认保留后重启应用 / 重启 NAS 的恢复表现（不依赖 `fb0` 的 `virtual_size` 判断）。
- [ ] ARM64 真机：确认 libdrm 能枚举原生模式；若显卡驱动拒绝切换或上屏异常，核对 15 秒内退回原 `/dev/fb0` 显示且配置未写入。目前仅有交叉编译 ABI 断言、CI 构建与 QEMU 包校验。

## fnOS 真机

- [ ] 两种设备手动安装，验证桌面管理员入口、设备权限和用户配置保留。
- [ ] 实际 HDMI/VGA 输出检查中文、色序、行宽、旋转、显示器休眠与唤醒。
- [ ] 用真实城市、天气源及已配置的官方模组跑两轮，检查断网、恢复和慢请求。
- [ ] 连续运行 24 小时，记录 CPU、内存和子进程数量。停止后检查设备锁释放和子进程回收。
