#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
systemd 服务与定时器管理 —— 全部 unit 定义的唯一出处。

旧版把 unit 模板同时写在 install.sh 和 gate.sh（cmd_auto/cmd_auto_update 会重新生成
rotate/update 单元）里，改一处得同步好几处。这里集中收口：安装、开关定时器、卸载，
都只认这一份模板。

注意：代理服务不再把账号密码写进 unit 的 Environment（proxy 现在直接读 autogate.conf），
所以 regen-creds 改密后只需 restart 代理，不必再改 unit。
"""

import os
import subprocess

from . import config

SYSTEMD_DIR = "/etc/systemd/system"
GATE = config.GATE_BIN

UNIT_FILES = [
    "autogate-proxy.service",
    "autogate-watchdog.service",
    "autogate-autostart.service",
    "autogate-rotate.service",
    "autogate-rotate.timer",
    "autogate-update.service",
    "autogate-update.timer",
]

PROXY_SERVICE = """\
[Unit]
Description=AutoGate local SOCKS5 proxy (bind to current VPN tunnel)
After=network.target

[Service]
ExecStart={gate} _serve-proxy
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
""".format(gate=GATE)

WATCHDOG_SERVICE = """\
[Unit]
Description=AutoGate connection watchdog (auto rotate on frequent disconnects)
After=network.target

[Service]
ExecStart={gate} _run-watchdog
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
""".format(gate=GATE)

AUTOSTART_SERVICE = """\
[Unit]
Description=AutoGate restore last connected node on boot
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart={gate} _autostart
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
""".format(gate=GATE)

ROTATE_SERVICE = """\
[Unit]
Description=AutoGate auto rotate node (same country as current, unless overridden)

[Service]
Type=oneshot
ExecStart={gate} i
""".format(gate=GATE)

UPDATE_SERVICE = """\
[Unit]
Description=AutoGate refresh node catalog (re-fetch and re-filter from vpngate.net)

[Service]
Type=oneshot
ExecStart={gate} n
""".format(gate=GATE)


def _rotate_timer(minutes):
    return ("[Unit]\nDescription=AutoGate auto rotate timer (every {m}m)\n\n"
            "[Timer]\nOnBootSec={m}min\nOnUnitActiveSec={m}min\nPersistent=true\n\n"
            "[Install]\nWantedBy=timers.target\n").format(m=minutes)


def _update_timer(minutes):
    return ("[Unit]\nDescription=AutoGate refresh node catalog timer (every {m}m)\n\n"
            "[Timer]\nOnBootSec=5min\nOnUnitActiveSec={m}min\nPersistent=true\n\n"
            "[Install]\nWantedBy=timers.target\n").format(m=minutes)


def has_systemd():
    return os.path.isdir("/run/systemd/system") and _which("systemctl")


def _which(name):
    from shutil import which
    return which(name) is not None


def systemctl(*args, check=False):
    try:
        r = subprocess.run(["systemctl", *args], capture_output=True, text=True)
        if check and r.returncode != 0:
            return r.returncode, r.stdout, r.stderr
        return r.returncode, r.stdout, r.stderr
    except Exception as e:
        return 1, "", str(e)


def _write_unit(name, content):
    with open(os.path.join(SYSTEMD_DIR, name), "w") as f:
        f.write(content)


def _reload():
    systemctl("daemon-reload")


def install_all():
    """写入所有常驻单元 + oneshot 单元，启用默认服务，并按配置设定两个定时器。"""
    _write_unit("autogate-proxy.service", PROXY_SERVICE)
    _write_unit("autogate-watchdog.service", WATCHDOG_SERVICE)
    _write_unit("autogate-autostart.service", AUTOSTART_SERVICE)
    _write_unit("autogate-rotate.service", ROTATE_SERVICE)
    _write_unit("autogate-update.service", UPDATE_SERVICE)
    _reload()
    for svc in ("autogate-proxy", "autogate-watchdog", "autogate-autostart"):
        systemctl("enable", "--now", svc)
    set_rotate(config.get_int("AUTO_ROTATE_INTERVAL_MIN"))
    set_update(config.get_int("UPDATE_INTERVAL_MIN"))


def set_rotate(minutes):
    """按分钟数启用/关闭定时轮换。"""
    _write_unit("autogate-rotate.service", ROTATE_SERVICE)
    if minutes > 0:
        _write_unit("autogate-rotate.timer", _rotate_timer(minutes))
        _reload()
        systemctl("enable", "--now", "autogate-rotate.timer")
    else:
        systemctl("disable", "--now", "autogate-rotate.timer")


def set_update(minutes):
    """按分钟数启用/关闭节点目录定时刷新。"""
    _write_unit("autogate-update.service", UPDATE_SERVICE)
    if minutes > 0:
        _write_unit("autogate-update.timer", _update_timer(minutes))
        _reload()
        systemctl("enable", "--now", "autogate-update.timer")
    else:
        systemctl("disable", "--now", "autogate-update.timer")


def restart_proxy():
    systemctl("restart", "autogate-proxy")


def remove_all():
    """停用并删除所有 AutoGate 单元。"""
    for svc in ("autogate-watchdog", "autogate-rotate.timer", "autogate-update.timer"):
        systemctl("disable", "--now", svc)
    systemctl("disable", "--now", "autogate-proxy")
    systemctl("disable", "autogate-autostart")
    for name in UNIT_FILES:
        try:
            os.remove(os.path.join(SYSTEMD_DIR, name))
        except FileNotFoundError:
            pass
    _reload()
