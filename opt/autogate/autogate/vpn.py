#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoGate VPN 连接引擎（v3 重写版）。

连接逻辑推倒重来，核心是"候选列表"架构（不再是 v2 的 while 重试循环）：
  1. 任何连接请求先被翻译成一份候选节点列表（catalog.candidates）：
       - 明确节点 ID  -> 只有它自己（尊重明确选择，绝不偷偷换节点）
       - 国家代码     -> 该国延迟最低的前 3 个
       - ALL / 空     -> 全球延迟最低的前 3 个
  2. 然后由同一个执行器 _try_candidates 依次尝试，直到成功或用尽；
     连接、换节点、开机恢复、看门狗切换走的都是这一条路径，行为完全一致。

交互范式模仿 fscarmen/warp：动手前先做环境预检（root / TUN / openvpn），
过程有步骤进度，成功后输出出口 IP 与归属地，失败给出指向性的排查提示。

安全底线沿用旧版：openvpn 全程 --route-nopull，绝不动系统默认路由。
"""

import os
import signal
import shutil
import subprocess
import sys
import time

from . import catalog, config, ui
from .netutil import ensure_tun, ip_geo, list_tun_ifaces, pid_alive, public_ip, \
    verify_connectivity


# ============================================================ 连接状态
def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


def _write(path, value):
    with open(path, "w") as f:
        f.write(value)


def current_id():
    return _read(config.CURRENT_ID_FILE)


def current_iface():
    return _read(config.CURRENT_IFACE_FILE)


def _openvpn_pid():
    txt = _read(config.PID_FILE)
    try:
        return int(txt) if txt else None
    except ValueError:
        return None


def is_connected():
    pid = _openvpn_pid()
    return pid is not None and pid_alive(pid, "openvpn")


# ============================================================ 环境预检
def preflight():
    """动手连接前的环境体检（模仿 warp 脚本的"检查环境中……"阶段）。
    返回 True=可以继续；False=硬性条件不满足，已向用户说明原因。"""
    ui.step(" 检查环境中……")
    if shutil.which("openvpn") is None:
        ui.error(" 没有找到 openvpn 命令。")
        ui.warn(" 请先安装（Debian/Ubuntu: apt install openvpn；"
                "RHEL 系: dnf install openvpn），或重跑一遍 install.sh。")
        return False
    tun_ok, tun_msg = ensure_tun()
    if not tun_ok:
        ui.error(" " + tun_msg)
        ui.warn(" 反复出现请反馈: {}".format(config.FEEDBACK_URL))
        return False
    if tun_msg:
        ui.hint(" " + tun_msg)
    return True


# ============================================================ 断开
def disconnect_quiet():
    """静默断开：结束 openvpn，等它退干净，清掉 pid / iface 状态文件。"""
    if is_connected():
        pid = _openvpn_pid()
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        for _ in range(10):
            if not is_connected():
                break
            time.sleep(0.3)
    for p in (config.PID_FILE, config.CURRENT_IFACE_FILE):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


def disconnect():
    was = current_id()
    disconnect_quiet()
    if was:
        _write(config.LAST_ID_FILE, was)  # 留下"上次节点"记录，gate o 一键接回
    try:
        os.remove(config.CURRENT_ID_FILE)
    except FileNotFoundError:
        pass
    ui.ok(" 已断开{}。".format("与节点 {} 的连接".format(was) if was else "连接"))
    ui.hint(" 想恢复的话执行 gate o（自动接回上次的节点）。")
    return 0


def _kill_orphan():
    """结束已启动但没能建立隧道的 openvpn，不给系统留半成品孤儿进程。"""
    pid = _openvpn_pid()
    if pid is not None:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    try:
        os.remove(config.PID_FILE)
    except FileNotFoundError:
        pass


# ============================================================ 单次连接尝试
def _tail_log(n=15):
    try:
        with open(config.OPENVPN_LOG) as f:
            return "".join(f.readlines()[-n:])
    except OSError:
        return ""


def _attempt(node_id):
    """对单个节点做一次完整的连接尝试：起 openvpn -> 等隧道网卡 -> 真实出网验证。
    成功返回网卡名，失败返回 None（现场已清理）。"""
    cfg_path = os.path.join(config.CONFIGS_DIR, node_id + ".ovpn")
    if not os.path.exists(cfg_path):
        ui.warn("   节点 {} 的配置文件不存在（目录可能过期，可 gate n 刷新），跳过。".format(node_id))
        return None

    disconnect_quiet()
    open(config.OPENVPN_LOG, "w").close()  # 清掉旧日志，失败诊断时不被无关内容干扰

    before = list_tun_ifaces()
    try:
        rc = subprocess.run(
            ["openvpn", "--config", cfg_path, "--daemon", "autogate-openvpn",
             "--route-nopull", "--writepid", config.PID_FILE,
             "--log", config.OPENVPN_LOG]).returncode
    except Exception as e:
        ui.error("   openvpn 启动异常: {}".format(e))
        return None
    if rc != 0:
        ui.error("   openvpn 启动失败（配置/权限/端口问题），日志片段：")
        sys.stderr.write(_tail_log())
        _kill_orphan()
        return None

    # 等隧道网卡出现（最多 20 秒）；openvpn 若中途退出（如握手失败）立即止损
    iface = None
    for _ in range(40):
        time.sleep(0.5)
        appeared = list_tun_ifaces() - before
        if appeared:
            iface = sorted(appeared)[0]
            break
        pid = _openvpn_pid()
        if pid is not None and not pid_alive(pid, "openvpn"):
            break
    if not iface:
        ui.warn("   隧道未能建立（超时或被对端拒绝）。")
        _kill_orphan()
        return None

    print("   隧道 {} 已建立，验证真实出网中……".format(iface))
    if not verify_connectivity(iface, 4):
        ui.warn("   隧道建起来了但实际连不通公网（志愿者节点出口失效很常见），放弃该节点。")
        _kill_orphan()
        return None
    return iface


def _try_candidates(cands, reason=""):
    """依次尝试候选列表，成功返回 0。所有连接路径共用的唯一执行器。"""
    total = len(cands)
    for i, node_id in enumerate(cands, 1):
        cc = catalog.country_of(node_id) or "?"
        print()
        ui.step(" ({}/{}) 连接 {} [{}]{}……".format(i, total, node_id, cc, reason))
        try:
            iface = _attempt(node_id)
        except KeyboardInterrupt:
            # Ctrl+C：先把半成品 openvpn 清干净再走（相当于 bash 的 trap INT）
            print()
            ui.warn(" 收到中断，已清理未完成的连接。")
            _kill_orphan()
            raise
        if iface:
            _on_connected(node_id, iface)
            return 0
    print()
    ui.error(" {} 个候选节点全部连接失败。".format(total))
    ui.warn(" 排查建议：换个国家试试（gate c KR）；节点是志愿者电脑，稍后重试也常见转机；")
    ui.warn(" 如果每个国家都这样，多半是这台服务器出站 UDP/OpenVPN 被限制，需联系服务商。")
    return 1


def _on_connected(node_id, iface):
    """连接成功后的状态落盘 + 结果输出（出口 IP、归属地、使用提醒）。"""
    prev = current_id()
    _write(config.CURRENT_ID_FILE, node_id)
    _write(config.CURRENT_IFACE_FILE, iface)
    if node_id != prev:
        try:
            os.remove(config.DISCONNECTS_FILE)  # 真换了节点，断联计数清零
        except FileNotFoundError:
            pass

    print()
    ui.ok(" 连接成功：{}（网卡 {}，已验证可访问公网）".format(node_id, iface))
    exit_ip = public_ip(iface)
    if exit_ip:
        geo = ip_geo(exit_ip)
        print(" 出口 IP    : {}{}".format(exit_ip, "（{}）".format(geo) if geo else ""))
    host = config.get("SOCKS_LISTEN_HOST", "127.0.0.1")
    port = config.get("SOCKS_PORT", "37829")
    print(" 本地代理   : socks5://{}:{}（账号密码 gate p 查看）".format(host, port))
    ui.hint(" 系统默认路由未被改动（--route-nopull）：只有走上面代理的流量经隧道出站，"
            "SSH 不受影响。")


# ============================================================ 用户动作
def connect(key):
    """连接：key 可以是节点 ID（jp-1）、国家代码（JP）、ALL 或空（全球最优）。"""
    if not preflight():
        return 1
    try:
        cands = catalog.candidates(key or "ALL")
    except catalog.CatalogError as e:
        ui.error(" {}".format(e))
        ui.hint(" 先执行 gate n 抓取一份节点目录。")
        return 1
    if not cands:
        ui.error(" 找不到匹配的节点或国家：{}".format(key or "(全球)"))
        ui.hint(" gate l 看看现在目录里有哪些国家和节点。")
        return 1
    label = "" if len(cands) == 1 else "（{} 个候选依次尝试）".format(len(cands))
    return _try_candidates(cands, reason=label and " " + label)


def change_ip(scope=""):
    """换节点（对应 warp 的"更换 IP"）：
       scope 空   -> 锁定当前节点所在国家，环上取下一个开始的 3 个候选；
       scope=ALL  -> 全球候选；
       scope=XX   -> 换到指定国家。未连接时等价于直接 connect。"""
    if not preflight():
        return 1
    cur = current_id()
    if not cur:
        ui.hint(" 当前未连接，直接为你连接{}。".format(
            "指定国家最优节点" if scope and scope != "ALL" else "全球最优节点"))
        return connect(scope)
    cc = scope or (catalog.country_of(cur) or "ALL")
    try:
        cands = catalog.candidates(cc, after=cur)
    except catalog.CatalogError as e:
        ui.error(" {}".format(e))
        return 1
    if not cands:
        ui.error(" 没有可以换的节点了（范围: {}）。".format(cc))
        ui.hint(" 可以 gate n 刷新目录，或 gate i ALL 全球范围换。")
        return 1
    ui.step(" 更换节点：{} -> 范围 {}".format(cur, "全球" if cc == "ALL" else cc))
    return _try_candidates(cands)


def toggle():
    """开关（对应 warp 的 `warp o`）：脚本自己判断当前状态——
    已连接就断开；未连接就接回上次的节点，没有记录则全球最优。"""
    if is_connected():
        ui.hint(" 当前已连接 {}，为你断开。".format(current_id() or "?"))
        return disconnect()
    last = current_id() or _read(config.LAST_ID_FILE)
    if last and os.path.exists(os.path.join(config.CONFIGS_DIR, last + ".ovpn")):
        ui.hint(" 当前未连接，为你接回上次的节点 {}。".format(last))
        if not preflight():
            return 1
        cands = [last] + [c for c in catalog.candidates(
            catalog.country_of(last) or "ALL", after=last) if c != last][:2]
        return _try_candidates(cands)
    ui.hint(" 当前未连接且没有可用的连接记录，为你连接全球最优节点。")
    return connect("ALL")


def autostart():
    """开机自启恢复（systemd 调用）。"""
    last = current_id()
    if not last:
        print("没有上次连接记录，跳过开机恢复。")
        return 0
    if not os.path.exists(os.path.join(config.CONFIGS_DIR, last + ".ovpn")):
        print("记录的节点 {} 配置已不存在（目录过期），跳过恢复；"
              "请 gate n 刷新后重新连接。".format(last))
        return 0
    print("恢复上次连接: {}".format(last))
    if not preflight():
        return 1
    # 上次的节点优先，失败自动退到同国其他候选，保证开机后尽量有隧道可用
    cands = [last] + [c for c in catalog.candidates(
        catalog.country_of(last) or "ALL", after=last) if c != last][:2]
    return _try_candidates(cands)
