#!/usr/bin/env bash
# AutoGate 安装脚本 —— https://github.com/LoveMyReol/autogate
# 适配主流 Linux 发行版：Debian/Ubuntu、RHEL/CentOS/Rocky/Alma/Fedora、
#                        openSUSE、Arch/Manjaro、Alpine
# 用法一（本地已 git clone 仓库）:  sudo bash install.sh
# 用法二（一键远程安装）:
#   bash <(curl -Ls https://raw.githubusercontent.com/LoveMyReol/autogate/main/install.sh)
set -euo pipefail

# 彩色输出（仅交互终端；进日志/管道自动退回纯文本）
if [[ -t 1 ]]; then
  _G=$'\033[32m'; _Y=$'\033[33m'; _R=$'\033[31m'; _C=$'\033[36m'; _N=$'\033[0m'
else
  _G=""; _Y=""; _R=""; _C=""; _N=""
fi
step() { echo "${_C}$*${_N}"; }
ok()   { echo "${_G}$*${_N}"; }
hint() { echo "${_Y}$*${_N}"; }
err()  { echo "${_R}$*${_N}" >&2; }

GH_USER="${GH_USER:-LoveMyReol}"
GH_REPO="${GH_REPO:-autogate}"
GH_BRANCH="${GH_BRANCH:-main}"
RAW_BASE="https://raw.githubusercontent.com/${GH_USER}/${GH_REPO}/${GH_BRANCH}"

if [[ $EUID -ne 0 ]]; then
  err "必须以 root 身份运行安装脚本。"
  err "可以输入 sudo -i 切换到 root 后重新运行，或执行: sudo bash install.sh"
  exit 1
fi

APP_DIR="/opt/autogate"
PKG_DIR="$APP_DIR/autogate"
CONF_DIR="/etc/autogate"

# ------------------------------------------------------------------
# 识别发行版 / 包管理器，安装依赖：openvpn, python3, curl, iproute2(ip命令), ping
# ------------------------------------------------------------------
install_deps() {
  if command -v apt-get >/dev/null 2>&1; then
    step "== 检测到 apt (Debian/Ubuntu 系) =="
    # 非交互模式，避免升级 openssh 等包时弹配置确认框把一键安装卡住
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -y || echo "[警告] apt-get update 部分源拉取失败（常见于过期的 backports 源等），如果主源正常，继续尝试安装依赖"
    apt-get install -y openvpn python3 curl iproute2 iputils-ping
  elif command -v dnf >/dev/null 2>&1; then
    echo "== 检测到 dnf (Fedora/RHEL9+/Rocky/Alma 系) =="
    dnf install -y epel-release 2>/dev/null || true
    dnf install -y openvpn python3 curl iproute iputils
  elif command -v yum >/dev/null 2>&1; then
    echo "== 检测到 yum (CentOS7/RHEL7 系) =="
    yum install -y epel-release 2>/dev/null || true
    yum install -y openvpn python3 curl iproute iputils
  elif command -v zypper >/dev/null 2>&1; then
    echo "== 检测到 zypper (openSUSE 系) =="
    zypper --non-interactive refresh || echo "[警告] zypper refresh 部分源拉取失败，如果主源正常，继续尝试安装依赖"
    zypper --non-interactive install openvpn python3 curl iproute2 iputils
  elif command -v pacman >/dev/null 2>&1; then
    echo "== 检测到 pacman (Arch/Manjaro 系) =="
    pacman -Sy --noconfirm openvpn python curl iproute2 iputils
  elif command -v apk >/dev/null 2>&1; then
    echo "== 检测到 apk (Alpine) =="
    apk update || echo "[警告] apk update 部分源拉取失败，如果主源正常，继续尝试安装依赖"
    apk add openvpn python3 curl iproute2 iputils
  else
    echo "[error] 无法识别当前系统的包管理器（不是 apt/dnf/yum/zypper/pacman/apk）。" >&2
    echo "        请手动安装 openvpn, python3, curl, iproute2(ip命令), ping 后重新运行本脚本。" >&2
    exit 1
  fi
}

step "== 安装依赖 =="
install_deps

# ------------------------------------------------------------------
# 检查 systemd（服务管理/开机自启/定时器都依赖 systemd，是当前主流发行版默认选择；
# 少数使用 OpenRC/sysvinit 的系统暂不支持自动服务管理）
# ------------------------------------------------------------------
if ! command -v systemctl >/dev/null 2>&1 || [[ ! -d /run/systemd/system ]]; then
  echo "[警告] 当前系统没有以 systemd 作为初始化系统运行（或未安装 systemctl）。" >&2
  echo "        gate 命令本身仍可正常使用（连接/切换/列表等），但自动代理服务、" >&2
  echo "        断线自动切换看门狗、定时轮换这几个依赖 systemd 的功能不会启用。" >&2
  HAS_SYSTEMD="no"
else
  HAS_SYSTEMD="yes"
fi

# ------------------------------------------------------------------
# 预检 TUN 设备（OpenVPN 建隧道的硬性前提；LXC/OpenVZ 容器 VPS 常见默认没开）
# ------------------------------------------------------------------
if [[ ! -e /dev/net/tun ]]; then
  modprobe tun 2>/dev/null || true
  if [[ ! -e /dev/net/tun ]]; then
    echo "[警告] /dev/net/tun 不存在且无法加载 tun 内核模块。" >&2
    echo "        OpenVPN 需要 TUN 设备才能建立隧道；如果这是 LXC/OpenVZ 容器 VPS，" >&2
    echo "        请到服务商控制面板开启 TUN/TAP 后再执行 gate connect。安装将继续。" >&2
  fi
fi

mkdir -p "$PKG_DIR" "$CONF_DIR/configs" /var/log/autogate /var/run/autogate

# ------------------------------------------------------------------
# 部署程序：优先用本地仓库文件，否则从 GitHub 下载
# ------------------------------------------------------------------
# 与 config.py 里的 PKG_FILES 保持一致（gate self-update 用的同一份清单）
PKG_FILES=(__init__.py __main__.py config.py netutil.py ui.py catalog.py vpn.py proxy.py watchdog.py service.py cli.py)
LOCAL_SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/opt/autogate"

# 下载工具：优先 curl，没有就退回 wget（个别精简系统只带其中一个）
fetch() { # fetch <url> <output>
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 2 --retry-delay 2 "$1" -o "$2"
  elif command -v wget >/dev/null 2>&1; then
    wget -q --tries=3 --timeout=20 -O "$2" "$1"
  else
    echo "[error] 系统里既没有 curl 也没有 wget，无法下载文件。" >&2
    return 1
  fi
}

if [[ -f "$LOCAL_SRC_DIR/gate" ]]; then
  step "== 检测到本地仓库文件，直接从本地部署到 $APP_DIR =="
  cp -f "$LOCAL_SRC_DIR/gate" "$APP_DIR/gate"
  for f in "${PKG_FILES[@]}"; do
    cp -f "$LOCAL_SRC_DIR/autogate/$f" "$PKG_DIR/$f"
  done
else
  step "== 从 ${RAW_BASE} 下载程序文件到 $APP_DIR =="
  fetch "${RAW_BASE}/opt/autogate/gate" "$APP_DIR/gate"
  for f in "${PKG_FILES[@]}"; do
    fetch "${RAW_BASE}/opt/autogate/autogate/${f}" "$PKG_DIR/${f}"
  done
fi
chmod +x "$APP_DIR/gate"

ln -sf "$APP_DIR/gate" /usr/local/bin/gate

# ------------------------------------------------------------------
# 生成默认配置文件（含大量注释，方便用户手动调参）
# ------------------------------------------------------------------
if [[ ! -f "$CONF_DIR/autogate.conf" ]]; then
  GEN_SOCKS_USER="user_$(python3 -c 'import secrets;print(secrets.token_hex(4))')"
  GEN_SOCKS_PASS="$(python3 -c 'import secrets;print(secrets.token_urlsafe(18))')"

  cat > "$CONF_DIR/autogate.conf" <<EOF
# AutoGate 配置文件
# ------------------------------------------------------------
# 节点抓取：在这台 VPS 上直接抓 vpngate.net，并用 ip-api.com 筛 ASN

# 每个国家最多保留多少 ISP（家宽/运营商出口）节点
TOP_N_PER_COUNTRY=8

# 保留哪类节点：
#   both    = ISP 和机房节点都要（默认，可选节点最多，推荐）
#   isp     = 只要家宽/运营商出口（出口更"住宅"，但 VPNGate 里这类少、连通率偏低）
#   hosting = 只要机房节点（数量多、连通率通常更高）
# 纯 ISP 节点太少连不上时，保持 both 能显著增加可用节点
NODE_TYPE=both
# both 模式下，每个国家额外保留多少机房节点（ISP 类走上面的 TOP_N_PER_COUNTRY）
TOP_N_HOSTING=8

# 初筛：最大 ping (ms) 与最低 score
MAX_PING_MS=300
MIN_SCORE=1000000

# 只保留哪些国家（留空=不限制），逗号分隔，如 "JP,US,SG"
ONLY_COUNTRIES=

# 连通性测活（强制执行，不可关闭）：每次刷新目录时，对所有候选节点做真实测活
# （TCP端口探测 + ICMP ping，两者都通过才保留），连不上的直接剔除，
# 保证目录里始终是当下真能连的节点。这里只能调超时和并发数：
AVAILABILITY_TIMEOUT_SEC=3
AVAILABILITY_WORKERS=50

# 本地 SOCKS5 代理端口和监听地址
# 默认监听 0.0.0.0（所有网卡），配合下面的账号密码认证使用；
# 如果只想给本机上的其他程序用，可以改回 127.0.0.1
SOCKS_PORT=37829
SOCKS_LISTEN_HOST=0.0.0.0
# SOCKS5 认证账号密码（装的时候随机生成，可以用 gate proxy creds 随时查看，
# gate proxy regen-creds 重新生成一份）
SOCKS_USER=${GEN_SOCKS_USER}
SOCKS_PASS=${GEN_SOCKS_PASS}

# ------------------------------------------------------------
# 定时自动刷新节点目录
# ------------------------------------------------------------
# 每隔多少分钟重新抓取/筛选一次节点目录（相当于自动跑 gate n，含强制测活），
# 0 = 关闭。VPNGate 节点更替快，默认每 30 分钟刷新一次，保证目录里始终是新鲜
# 且当下测得通的节点。跟"定时自动轮换"是两回事：轮换是在已抓好的节点里切换，
# 这个是重新抓一遍并重新测活
UPDATE_INTERVAL_MIN=30

# ------------------------------------------------------------
# 定时自动轮换
# ------------------------------------------------------------
# 每隔多少分钟主动切换一次节点，默认锁定在"当前节点所在国家"内轮换，
# 0 = 关闭定时轮换（断线自动切换 watchdog 不受这个开关影响，见下面）
AUTO_ROTATE_INTERVAL_MIN=30

# ------------------------------------------------------------
# 断线自动切换（watchdog）
# ------------------------------------------------------------
# 每隔多少秒检查一次当前隧道是否存活
WATCHDOG_INTERVAL_SEC=20
# 在 DISCONNECT_WINDOW_MIN 分钟内断联次数达到 DISCONNECT_THRESHOLD 次，
# 就判定这个节点不稳定，主动切换到下一个节点，而不是一直重连同一个
DISCONNECT_THRESHOLD=3
DISCONNECT_WINDOW_MIN=15
# 自动切换时限定的国家。留空 = 默认锁定在"当前节点所在国家"内轮换；
# 填 ALL = 不限国家，全局轮换；也可以填具体国家代码强制固定，如 JP
AUTO_SWITCH_COUNTRY=
EOF
  chmod 600 "$CONF_DIR/autogate.conf"  # 里面存着代理密码，只给 root 读写
fi

# ------------------------------------------------------------------
# 注册并启用 systemd 服务/定时器（unit 定义全部在 service.py 里，这里只触发一次）
# ------------------------------------------------------------------
if [[ "$HAS_SYSTEMD" == "yes" ]]; then
  step "== 注册并启用 systemd 服务（代理 / 看门狗 / 定时换节点 / 定时刷新 / 开机自启）=="
  gate _bootstrap
fi

AUTO_ROTATE_MIN=$(grep -E '^AUTO_ROTATE_INTERVAL_MIN=' "$CONF_DIR/autogate.conf" | cut -d= -f2)
UPDATE_MIN=$(grep -E '^UPDATE_INTERVAL_MIN=' "$CONF_DIR/autogate.conf" | cut -d= -f2)

echo
ok   " ✔ AutoGate 安装完成"
echo " ----------------------------------------------------"
echo " 默认已开启（都可随时关）："
echo "   · 本地 SOCKS5 代理（0.0.0.0 监听 + 随机账号密码强制认证）"
echo "   · 断线看门狗：断线自动重连，断联过多自动换节点"
echo "   · 定时换节点：每 ${AUTO_ROTATE_MIN:-30} 分钟（锁定当前节点所在国家）"
echo "   · 目录自动刷新：每 ${UPDATE_MIN:-30} 分钟重新抓取+筛选+强制测活一遍节点"
echo "   · 开机自启：重启后自动接回上次连接的节点"
echo " ----------------------------------------------------"
echo " 两步用起来："
echo "   gate n        # 1. 抓取并筛选节点目录"
echo "   gate c JP     # 2. 连接日本最优节点（或 gate c ALL 全球最优）"
echo
echo " 常用："
echo "   gate          # 交互菜单（带实时状态面板）"
echo "   gate s        # 状态 / 出口 IP 归属地      gate o  # 断开/接回开关"
echo "   gate i        # 换一个节点(换IP)           gate p  # 代理账号密码"
echo "   gate h        # 完整帮助（o/i/v/u 快捷键与 fscarmen/warp 对齐）"
echo
hint " 【重要】代理监听在 0.0.0.0：请在防火墙/安全组里把端口限制为可信来源 IP，"
hint "         账号密码只是第二层防护，不能替代网络层访问控制。"
echo " 配置文件: $CONF_DIR/autogate.conf    问题反馈: https://github.com/LoveMyReol/autogate/issues"
