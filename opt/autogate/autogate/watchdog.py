#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoGate 连接看门狗（常驻）。

定期检查当前隧道是否还活着：
  - 断了先尝试重连同一个节点；
  - 若同一节点在设定时间窗口内断联次数达到阈值，判定它本身不稳定，
    主动切换到下一个节点，而不是死磕同一个不稳定节点。

所有阈值从 autogate.conf 读，每轮重读，改配置不用重启看门狗。
健康判定（PID+comm、网卡存在）直接复用 vpn / netutil，不再自己写一份。
"""

import json
import subprocess
import time

from . import config
from .netutil import iface_exists, pid_alive
from .vpn import _openvpn_pid, _read


def _log(msg):
    print("[{}] {}".format(time.strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


def _conf():
    return {
        "interval": config.get_int("WATCHDOG_INTERVAL_SEC"),
        "threshold": config.get_int("DISCONNECT_THRESHOLD"),
        "window_min": config.get_int("DISCONNECT_WINDOW_MIN"),
        "switch_country": config.get("AUTO_SWITCH_COUNTRY", ""),
    }


def _conf_safe(last_good):
    """配置被改坏时不能让常驻看门狗崩，退回上一次有效配置并告警。"""
    try:
        return _conf()
    except Exception as e:
        _log("[警告] 读取 autogate.conf 失败（{}），本轮沿用上一次的有效配置".format(e))
        return last_good


def _tunnel_healthy():
    """当前是否'应该'且'确实'处于连接状态。None=没有目标节点（用户主动断开），无需监控。"""
    current_id = _read(config.CURRENT_ID_FILE)
    if not current_id:
        return None
    pid = _openvpn_pid()
    iface = _read(config.CURRENT_IFACE_FILE)
    if not pid or not iface:
        return False
    if not pid_alive(pid, "openvpn"):
        return False
    if not iface_exists(iface):
        return False
    return True


def _load_disconnects():
    try:
        with open(config.DISCONNECTS_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _save_disconnects(events):
    with open(config.DISCONNECTS_FILE, "w") as f:
        json.dump(events, f)


def _record_disconnect(window_sec):
    now = time.time()
    events = [t for t in _load_disconnects() if now - t <= window_sec]
    events.append(now)
    _save_disconnects(events)
    return len(events)


def _reset_disconnects():
    _save_disconnects([])


def _run_gate(*args):
    # 通过 gate 命令行走一遍，进程边界隔离：connect 里出异常也不会带崩看门狗，
    # 比在进程内直接调用、再靠 systemd 反复重启刷屏更稳妥。
    try:
        r = subprocess.run([config.GATE_BIN, *args], capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout, r.stderr
    except Exception as e:
        return 1, "", str(e)


def run():
    _log("AutoGate watchdog 启动")
    # 启动时若已有连接，先假设健康，避免刚起来就因一次巧合探测误判
    grace_until = time.time() + 15
    last_good = _conf()

    while True:
        try:
            conf = _conf_safe(last_good)
            last_good = conf
            interval = conf["interval"]
            window_sec = conf["window_min"] * 60
            threshold = conf["threshold"]

            healthy = _tunnel_healthy()
            if healthy is None or healthy or time.time() < grace_until:
                time.sleep(interval)
                continue

            current_id = _read(config.CURRENT_ID_FILE)
            _log("检测到隧道断开（节点: {}）".format(current_id or "未知"))
            count = _record_disconnect(window_sec)

            if count >= threshold:
                _log("节点 {} 在最近 {} 分钟内断联 {} 次，判定不稳定，主动切换节点".format(
                    current_id, conf["window_min"], count))
                rc, out, err = _run_gate("i", conf["switch_country"])
                if rc == 0:
                    _reset_disconnects()
                    _log("已切换到新节点: {}".format(_read(config.CURRENT_ID_FILE)))
                else:
                    _log("切换节点失败: {}".format(err.strip() or out.strip()))
            else:
                _log("尝试重连同一节点 {}（本窗口内第 {} 次断联，阈值 {} 次后自动切换）".format(
                    current_id, count, threshold))
                rc, out, err = _run_gate("c", current_id)
                if rc != 0:
                    _log("重连失败: {}".format(err.strip() or out.strip()))

            # 给刚发起的连接一点建立时间，避免下轮它还没起来就被误判
            grace_until = time.time() + max(interval, 15)
            time.sleep(interval)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as e:
            # 任何没预料到的异常都不该让常驻看门狗直接退出崩溃
            _log("[警告] watchdog 本轮出现异常，已忽略并继续运行: {}".format(e))
            time.sleep(20)
