#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoGate 配置与路径的唯一出处。

旧版本里读配置这件事在 gate.sh / fetch_filter.py / watchdog.py 各写了一遍，
默认值还对不上；所有路径常量也到处硬编码复制。这里统一收口：
  - 全部路径常量集中在这里；
  - 一张默认值表 DEFAULTS，谁都从它取默认，不会再各写各的；
  - get/set 保留旧版 gate.sh 的 grep/sed 语义（按行 KEY=VALUE，最后一行生效，
    去掉引号，空值退回默认），因此能原地读写这个带大量注释的配置文件而不破坏注释。
"""

import os
import secrets

# ------------------------------------------------------------------ 路径
CONF_DIR = "/etc/autogate"
CONF_FILE = os.path.join(CONF_DIR, "autogate.conf")
CONFIGS_DIR = os.path.join(CONF_DIR, "configs")
NODES_FILE = os.path.join(CONF_DIR, "nodes.json")
CURRENT_ID_FILE = os.path.join(CONF_DIR, "current.id")
CURRENT_IFACE_FILE = os.path.join(CONF_DIR, "current.iface")
DISCONNECTS_FILE = os.path.join(CONF_DIR, "disconnects.json")
LAST_ID_FILE = os.path.join(CONF_DIR, "last.id")  # 最近一次连过的节点（gate o 接回用）

APP_DIR = "/opt/autogate"
RUN_DIR = "/var/run/autogate"
LOG_DIR = "/var/log/autogate"
PID_FILE = os.path.join(RUN_DIR, "openvpn.pid")
OPENVPN_LOG = os.path.join(LOG_DIR, "openvpn.log")

GATE_BIN = "/usr/local/bin/gate"

# 问题反馈地址（致命错误提示里会带上，方便用户直接来报 bug）
FEEDBACK_URL = "https://github.com/LoveMyReol/autogate/issues"

# ------------------------------------------------------------------ 在线升级来源
# `gate self-update` 从这里拉取最新程序文件（做法参考 fscarmen/warp 的 `warp v`）。
# 注意与 install.sh 顶部的 GH_USER/GH_REPO/GH_BRANCH 保持一致。
GH_USER = "LoveMyReol"
GH_REPO = "autogate"
GH_BRANCH = "main"
RAW_BASE = "https://raw.githubusercontent.com/{}/{}/{}".format(GH_USER, GH_REPO, GH_BRANCH)

# 包内文件清单（self-update 的下载列表；新增模块时记得同步 install.sh 的 PKG_FILES）
PKG_FILES = ("__init__.py", "__main__.py", "config.py", "netutil.py", "ui.py",
             "catalog.py", "vpn.py", "proxy.py", "watchdog.py", "service.py", "cli.py")

# ------------------------------------------------------------------ 默认值
# 只在这里写一次。CLI、抓取筛选、代理、看门狗都从这张表取默认。
DEFAULTS = {
    # 节点抓取 / 筛选
    "TOP_N_PER_COUNTRY": "8",
    # 保留哪类节点：both=ISP与机房都要（默认，候选最多）；isp=只留家宽/运营商出口；
    # hosting=只留机房。机房节点连通率通常更高，纯 ISP 太少时用 both 能显著增加可选节点
    "NODE_TYPE": "both",
    # both 模式下，每个国家里机房类节点单独的名额上限（ISP 类用 TOP_N_PER_COUNTRY）
    "TOP_N_HOSTING": "8",
    "MAX_PING_MS": "300",
    "MIN_SCORE": "1000000",
    "ONLY_COUNTRIES": "",
    # 连通性测活是强制的（每次 gate n 都会测，剔除连不上的节点），无法关闭。
    # 只能调超时/并发：机房节点通常测活快，ISP 节点慢一些，默认值对两类都够用。
    "AVAILABILITY_TIMEOUT_SEC": "3",
    "AVAILABILITY_WORKERS": "50",
    # 本地 SOCKS5 代理
    "SOCKS_PORT": "37829",
    "SOCKS_LISTEN_HOST": "0.0.0.0",
    "SOCKS_USER": "",
    "SOCKS_PASS": "",
    # 定时器
    # 节点目录自动刷新周期（分钟）。VPNGate 节点更替快，默认每 30 分钟重抓+重测一次，
    # 保证目录里始终是新鲜且当下测得通的节点。0=关闭。
    "UPDATE_INTERVAL_MIN": "30",
    "AUTO_ROTATE_INTERVAL_MIN": "30",
    # 看门狗
    "WATCHDOG_INTERVAL_SEC": "20",
    "DISCONNECT_THRESHOLD": "3",
    "DISCONNECT_WINDOW_MIN": "15",
    "AUTO_SWITCH_COUNTRY": "",
}


def ensure_dirs():
    for d in (CONF_DIR, CONFIGS_DIR, RUN_DIR, LOG_DIR):
        os.makedirs(d, exist_ok=True)


def _raw_lines():
    if not os.path.exists(CONF_FILE):
        return []
    with open(CONF_FILE, encoding="utf-8", errors="ignore") as f:
        return f.read().splitlines()


def get(key, default=None):
    """取字符串值。语义对齐旧 gate.sh 的 load_conf_var：
    只认 KEY=VALUE 行，同名多行取最后一行，去掉所有双引号；空值退回默认。
    default 为 None 时用 DEFAULTS 里的默认。"""
    if default is None:
        default = DEFAULTS.get(key, "")
    found = None
    for line in _raw_lines():
        if line.startswith(key + "="):
            found = line[len(key) + 1:].replace('"', "").strip()
    if found:
        return found
    return default


def get_int(key, default=None):
    try:
        return int(get(key, None if default is None else str(default)))
    except (TypeError, ValueError):
        return int(DEFAULTS.get(key, "0")) if default is None else default


def get_float(key, default=None):
    try:
        return float(get(key, None if default is None else str(default)))
    except (TypeError, ValueError):
        return float(DEFAULTS.get(key, "0")) if default is None else default


def get_bool(key):
    # 只有显式 false 才算关闭，其余（包括缺省）都算开启，对齐旧 fetch_filter 语义
    return get(key).lower() != "false"


def get_list(key):
    return [c.strip().upper() for c in get(key).split(",") if c.strip()]


def set(key, value):  # noqa: A003 - 故意用 set 这个名字，读起来顺
    """把 KEY=VALUE 写回配置文件：已存在就替换该行，不存在就追加。
    对齐旧 gate.sh 的 set_conf_var，保留文件里的注释和其他行。"""
    ensure_dirs()
    value = str(value)
    lines = _raw_lines()
    replaced = False
    for i, line in enumerate(lines):
        if line.startswith(key + "="):
            lines[i] = "{}={}".format(key, value)
            replaced = True
    if not replaced:
        lines.append("{}={}".format(key, value))
    with open(CONF_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def gen_credentials():
    """生成一份随机 SOCKS5 账号密码。"""
    user = "user_" + secrets.token_hex(4)
    passwd = secrets.token_urlsafe(18)
    return user, passwd
