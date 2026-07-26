#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
底层网络 / 进程探测工具（无副作用，可被各模块复用）。

收拢了旧版散落的重复实现：
  - SO_BINDTODEVICE 连通性验证：旧 verify_connectivity.py 和 proxy_server.py 各一份；
  - PID 存活 + /proc/<pid>/comm 名称校验：旧 gate.sh 和 watchdog.py 各一份；
  - ping / 端口探测：旧 fetch_filter.py。
"""

import os
import socket
import subprocess

# 验证隧道是否真能出网时连的几个知名公网 IP。用固定 IP 而非域名，
# 避免这一步还要依赖隧道内的 DNS 解析是否正常。
VERIFY_TARGETS = [("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443)]


def bind_to_device(sock, iface):
    """把 socket 强制绑定到指定网卡（需要 root / CAP_NET_RAW）。失败抛异常。"""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, iface.encode() + b"\x00")


def verify_connectivity(iface, timeout=4.0):
    """通过指定隧道网卡实际尝试连接几个公网 IP，任一连通即判定隧道真的可用。
    网卡'起来了'不代表真能上网（VPNGate 志愿者节点那头出口本身可能有问题）。"""
    for host, port in VERIFY_TARGETS:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            try:
                bind_to_device(s, iface)
            except (PermissionError, OSError):
                return False  # 绑不了网卡的话所有目标结果都一样，没必要重复试
            s.settimeout(timeout)
            s.connect((host, port))
            return True
        except Exception:
            continue
        finally:
            s.close()
    return False


def ping_ok(host, timeout_sec):
    try:
        timeout_int = max(1, int(round(timeout_sec)))
        r = subprocess.run(
            ["ping", "-c", "1", "-W", str(timeout_int), host],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout_sec + 2)
        return r.returncode == 0
    except Exception:
        return False


def probe_port(host, port, proto, timeout_sec):
    """proto=tcp: 真实 TCP 三次握手。proto=udp: 用已连接 UDP socket 发探测包，
    收到 ICMP port-unreachable（Linux 上表现为 ConnectionRefusedError）判端口不可用；
    超时无响应属正常（UDP 本就不保证应答），从宽判定可能可用。"""
    try:
        if proto.startswith("tcp"):
            with socket.create_connection((host, port), timeout=timeout_sec):
                return True
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(timeout_sec)
        try:
            s.connect((host, port))
            s.send(b"\x00")
            try:
                s.recv(1)
                return True           # 有响应，肯定可用
            except socket.timeout:
                return True           # 无响应但也没被拒绝，从宽判定可用
            except ConnectionRefusedError:
                return False          # 收到 ICMP port-unreachable，端口确实没开
        finally:
            s.close()
    except Exception:
        return False


def pid_alive(pid, expect_comm="openvpn"):
    """PID 是否存活，且 /proc/<pid>/comm 确实是期望的进程名，
    防止 PID 被系统回收给无关进程后误判/误杀。"""
    try:
        pid = int(pid)
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    comm_path = "/proc/{}/comm".format(pid)
    try:
        with open(comm_path) as f:
            return f.read().strip().startswith(expect_comm)
    except FileNotFoundError:
        return True  # /proc 不可用（非常规环境），退回只判断 PID 是否存活


def ensure_tun():
    """确认 TUN 设备可用（OpenVPN 建隧道的硬性前提）。没有就先尝试
    `modprobe tun` 加载内核模块再查一次（做法参考 fscarmen/warp 脚本）。
    LXC / OpenVZ 等容器 VPS 常见默认没开 TUN，需要在宿主/服务商面板开启。
    返回 (ok, message)：ok=False 时 message 是给用户看的错误说明。"""
    dev = "/dev/net/tun"
    if os.path.exists(dev):
        return True, ""
    try:
        subprocess.run(["modprobe", "tun"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except Exception:
        pass
    if os.path.exists(dev):
        return True, "检测到 TUN 模块未加载，已自动 modprobe tun 加载成功。"
    return False, ("/dev/net/tun 不存在，且自动加载 tun 内核模块失败。OpenVPN 需要 TUN "
                   "设备才能建立隧道。如果这是 LXC/OpenVZ 等容器类 VPS，"
                   "请到服务商控制面板开启 TUN/TAP 功能后重试。")


def ip_geo(ip, timeout=5):
    """查 IP 归属地（国家 / ISP），返回如 'Japan / XX Telecom' 的展示串，
    失败返回空串。只用于连接成功后的信息展示，失败不影响主流程。"""
    if not ip:
        return ""
    try:
        import json
        import urllib.request
        url = "http://ip-api.com/json/{}?fields=status,country,isp".format(ip)
        with urllib.request.urlopen(url, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", errors="ignore"))
        if data.get("status") == "success":
            parts = [p for p in (data.get("country"), data.get("isp")) if p]
            return " / ".join(parts)
    except Exception:
        pass
    return ""


def iface_exists(iface):
    return os.path.exists("/sys/class/net/{}".format(iface))


def list_tun_ifaces():
    """列出当前 up 的 tun 网卡集合。用 iproute2 的 `ip`（已声明依赖），
    比手撸 /sys 解析更稳，也能拿到 up/type 过滤。"""
    try:
        out = subprocess.run(
            ["ip", "-o", "link", "show", "up", "type", "tun"],
            capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return set()
    ifaces = set()
    for line in out.splitlines():
        # 形如 "3: tun0: <...>"，取第二段冒号前的网卡名
        parts = line.split(": ", 2)
        if len(parts) >= 2 and parts[1]:
            ifaces.add(parts[1].split("@")[0].strip())
    return ifaces


def public_ip(iface=None, timeout=5):
    """查出口公网 IP。指定 iface 时强制从该网卡出（curl --interface）。"""
    cmd = ["curl", "-s", "--max-time", str(timeout)]
    if iface:
        cmd += ["--interface", iface]
    cmd.append("https://ifconfig.me")
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 2).stdout.strip()
    except Exception:
        return ""
    return out
