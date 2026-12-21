#!/bin/bash
# fnOS 原生显示器构建。默认生成含两份静态渲染器的本地测试包。
#   ./build.sh --arch all --nosign  # 双架构，供本地安装测试
#   ./build.sh --arch x86           # AMD64
#   ./build.sh --arch arm           # ARM64
#   ./build.sh --prepare            # 准备图标、模组和权限
# 签名：
#   1) 开发者证书（FPK 包签名，上架必须）二选一：
#        fnpack cert import -key ./developer.key -crt ./developer.crt   # 导入一次
#      或
#        export FPK_KEY=./developer.key FPK_CERT=./developer.crt
#   2) 官方模组签名私钥（可选，不设则官方 .neon-dash 为「未签名」）：
#        export NDASH_KEY=/path/to/neon-dash.secret
set -e
cd "$(dirname "$0")"
export PYTHONDONTWRITEBYTECODE=1

# 清理字节码缓存：fnpack 会把 app/ 下的 __pycache__ 一并打进 app.tgz
find app config cmd tools neon-dash -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
find app config cmd tools neon-dash -name '*.pyc' -delete 2>/dev/null || true

PREPARE_ONLY=0
ARCH_ARG="all"
NOSIGN=0
while [ $# -gt 0 ]; do
    case "$1" in
        --prepare|--prepare-only) PREPARE_ONLY=1 ;;
        --arch)
            shift
            [ $# -gt 0 ] || { echo "--arch 需要参数（all / x86 / arm）" >&2; exit 2; }
            ARCH_ARG="$1" ;;
        --arch=*) ARCH_ARG="${1#--arch=}" ;;
        --nosign) NOSIGN=1 ;;
        *) echo "未知参数：$1" >&2; exit 2 ;;
    esac
    shift
done

if [ -z "${NDASH_KEY:-}" ]; then
    echo "⚠ 未设置 NDASH_KEY：官方模组 (.neon-dash) 将不打签名（安装时显示「未签名」，不影响其它流程）。"
    echo "  如需签名：export NDASH_KEY=<ed25519 私钥文件路径> 后重跑。"
fi

echo "[1/4] 生成应用图标..."
python3 tools/make_icons.py

echo "[2/4] 打包官方模组（neon-dash/example/* 全量重打，防遗漏）..."
for d in neon-dash/example/*/; do
    mid="$(basename "$d")"
    [ -f "$d/manifest.json" ] || continue
    python3 neon-dash/ndash.py pack "$d" -o "app/bin/${mid}.neon-dash"
    if [ -n "${NDASH_KEY:-}" ]; then
        python3 neon-dash/ndash.py sign "app/bin/${mid}.neon-dash" --key "$NDASH_KEY" --signer neon
    fi
done

echo "[3/4] 设置脚本执行权限..."
chmod +x build.sh cmd/* app/bin/*.py
if [ "$PREPARE_ONLY" = "1" ]; then
    echo "[4/4] --prepare 模式：仅准备文件，未编译渲染器、未生成 .fpk。"
    exit 0
fi

case "$(echo "$ARCH_ARG" | tr '[:upper:]' '[:lower:]')" in
    all) ARCH_KEY="all" ;;
    auto|x86|x86_64|amd64|x64) ARCH_KEY="x86_64" ;;
    arm|arm64|aarch64) ARCH_KEY="aarch64" ;;
    *) echo "不支持的架构：$ARCH_ARG（可选 all / x86 / arm）" >&2; exit 2 ;;
esac
if [ "$ARCH_ARG" = "auto" ]; then
    M="$(uname -m | tr '[:upper:]' '[:lower:]')"
    case "$M" in
        x86_64|amd64) ARCH_KEY="x86_64" ;;
        aarch64|arm64) ARCH_KEY="aarch64" ;;
        *) echo "当前主机架构 $M 不在支持列表，请显式指定 --arch x86|arm" >&2; exit 2 ;;
    esac
fi
VER="$(grep -E '^version=' manifest | head -1 | cut -d= -f2 | tr -d '[:space:]')"
STAGE="dist/build-${ARCH_KEY}"
ARCH_TAG="$ARCH_KEY"
if [ "$ARCH_KEY" = "aarch64" ]; then ARCH_TAG="arm64"; fi
targets=("$ARCH_KEY")
if [ "$ARCH_KEY" = "all" ]; then targets=(x86_64 aarch64); fi
echo "[4/4] 编译原生显示器程序并准备构建目录..."
(
    cd native-renderer
    # The crates are pure Rust; rust-lld from the toolchain links both musl targets
    # from any host (Linux, macOS, x86_64 or ARM) without a cross C toolchain.
    export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_LINKER="${CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_LINKER:-rust-lld}"
    export CARGO_TARGET_X86_64_UNKNOWN_LINUX_MUSL_LINKER="${CARGO_TARGET_X86_64_UNKNOWN_LINUX_MUSL_LINKER:-rust-lld}"
    target_args=()
    for arch in "${targets[@]}"; do
        target_args+=(--target "$arch-unknown-linux-musl")
    done
    cargo build --locked --release "${target_args[@]}" --target-dir target
)
python3 tools/prepare_fpk.py --arch "$ARCH_KEY" --stage "$STAGE"

if ! command -v fnpack >/dev/null 2>&1; then
    echo "错误：未检测到 fnpack，无法生成 .fpk。" >&2
    echo "  安装 fnpack 后执行 './build.sh --arch $ARCH_ARG'，或用 './build.sh --prepare' 仅准备文件（不生成包）。" >&2
    echo "  https://developer.fnnas.com/docs/cli/fnpack" >&2
    exit 1
fi

fnpack_run() {
    if [ "$NOSIGN" = "1" ]; then
        fnpack build --nosign -d "$STAGE"
        return
    fi
    if [ -n "${FPK_KEY:-}" ] && [ -n "${FPK_CERT:-}" ]; then
        fnpack build --key "$FPK_KEY" --cert "$FPK_CERT" -d "$STAGE"
        return
    fi
    if fnpack build -d "$STAGE"; then
        return 0
    fi
    return 1
}

if [ "$NOSIGN" = "1" ]; then
    echo "使用 --nosign 生成未签名包（仅本地调试）。"
    fnpack_run
elif [ -n "${FPK_KEY:-}" ] && [ -n "${FPK_CERT:-}" ]; then
    fnpack_run
    echo "完成：已用指定开发者证书签名，生成【已签名】.fpk。"
elif fnpack_run; then
    echo "完成：使用已导入的开发者证书签名，生成【已签名】.fpk。"
else
    echo "未找到可用的开发者证书，无法生成签名包。请任选其一："
    echo "  fnpack cert import -key ./developer.key -crt ./developer.crt   # 导入一次"
    echo "  FPK_KEY=./developer.key FPK_CERT=./developer.crt ./build.sh --arch $ARCH_ARG   # 临时指定"
    echo "  ./build.sh --arch $ARCH_ARG --nosign   # 未签名，仅本地调试"
    exit 1
fi

FPK_RAW="$(find . -maxdepth 3 -name '*.fpk' -newer "$STAGE/manifest" -not -path './dist/build-*/*' 2>/dev/null | head -n 1)"
if [ -z "$FPK_RAW" ]; then
    FPK_RAW="$(ls -t *.fpk dist/build-*/*.fpk 2>/dev/null | head -n 1 || true)"
fi
if [ -z "$FPK_RAW" ] || [ ! -f "$FPK_RAW" ]; then
    echo "错误：fnpack 未产出 .fpk" >&2
    exit 1
fi
mkdir -p dist
# 产物命名以 manifest 的 appname 为准（APPNAME 环境变量可覆盖）
APPNAME="${APPNAME:-$(grep -E '^appname=' manifest | head -1 | cut -d= -f2 | tr -d '[:space:]')}"
OUT="dist/${APPNAME}_${VER}_${ARCH_TAG}.fpk"
mv "$FPK_RAW" "$OUT"
echo "输出：$OUT ($(du -h "$OUT" | cut -f1))"

echo ""
echo "本地预览（无需安装）：python3 app/bin/dashboard.py --port 8199 --web app/web --allow-loopback-admin"
echo "（--allow-loopback-admin 仅用于本机开发；生产入口为飞牛桌面应用/统一网关）"
echo "设置页：http://127.0.0.1:8199/settings（仅限本机开发模式）"
