#!/bin/bash
# fnOS 状态监视 —— 构建与打包脚本
#
# 用法（两种签名材料）：
#   1) 开发者证书（FPK 包签名，上架必须）二选一：
#        fnpack cert import -key ./developer.key -crt ./developer.crt   # 导入一次
#      或
#        export FPK_KEY=./developer.key FPK_CERT=./developer.crt
#   2) 官方模组签名私钥（可选，不设则官方 .neon-dash 为「未签名」）：
#        export NDASH_KEY=/path/to/neon-dash.secret
#   然后：./build.sh
set -e
cd "$(dirname "$0")"
export PYTHONDONTWRITEBYTECODE=1

# 清理字节码缓存：fnpack 会把 app/ 下的 __pycache__ 一并打进 app.tgz
find app config cmd tools neon-dash -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
find app config cmd tools neon-dash -name '*.pyc' -delete 2>/dev/null || true

# 可选参数 --prepare：只准备图标/模组/权限，不要求生成 .fpk；
# 默认模式必须真正产出 .fpk，找不到 fnpack 时以非零退出（避免假成功）。
PREPARE_ONLY=0
for arg in "$@"; do
    case "$arg" in
        --prepare|--prepare-only) PREPARE_ONLY=1 ;;
        *) echo "未知参数：$arg"; exit 2 ;;
    esac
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
chmod +x build.sh cmd/* app/bin/*.py tools/*.py
if [ "$PREPARE_ONLY" = "1" ]; then
    echo "[4/4] --prepare 模式：仅准备文件，未生成 .fpk。"
    exit 0
fi
if command -v fnpack >/dev/null 2>&1; then
    echo "[4/4] 使用 fnpack 打包（需 V1.3.3+，支持签名）..."
    if [ -n "${FPK_KEY:-}" ] && [ -n "${FPK_CERT:-}" ]; then
        # 显式传入签名材料：export FPK_KEY=developer.key FPK_CERT=developer.crt
        fnpack build --key "$FPK_KEY" --cert "$FPK_CERT"
        echo "完成：已用指定开发者证书签名，生成【已签名】.fpk（可提交上架）。"
    elif fnpack build; then
        # fnpack cert import 导入过开发者证书时，默认即用已导入证书签名
        echo "完成：使用已导入的开发者证书签名，生成【已签名】.fpk（可提交上架）。"
    else
        echo "未找到可用的开发者证书，无法生成签名包。请任选其一："
        echo "  fnpack cert import -key ./developer.key -crt ./developer.crt   # 导入一次"
        echo "  FPK_KEY=./developer.key FPK_CERT=./developer.crt ./build.sh   # 临时指定"
        echo "  （仅本地调试可改用未签名包：fnpack build --nosign，不可提交上架）"
        exit 1
    fi
else
    echo "错误：未检测到 fnpack，无法生成 .fpk。" >&2
    echo "  安装 fnpack 后执行 'fnpack build'，或用 './build.sh --prepare' 仅准备文件（不生成包）。" >&2
    echo "  https://developer.fnnas.com/docs/cli/fnpack" >&2
    exit 1
fi

echo ""
echo "本地预览（无需安装）：python3 app/bin/dashboard.py --port 8199 --web app/web --allow-loopback-admin"
echo "（--allow-loopback-admin 仅用于本机开发；生产入口为飞牛桌面应用/统一网关）"
echo "设置页：http://127.0.0.1:8199/settings（仅限本机开发模式）"
