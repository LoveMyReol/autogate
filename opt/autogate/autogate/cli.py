#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoGate 命令行（v3 重写版，交互范式模仿 fscarmen/warp）：

  - 单字母快捷选项为主：gate o 开关、gate i 换节点、gate v 升级、gate u 卸载
    （o / i / v / u 与 warp 脚本同字母同语义，用过 warp 的人零学习成本）；
  - 交互菜单是"状态感知"的：顶部先给状态面板，菜单项随当前状态动态变化
    （连着显示"断开/换节点"，没连显示"连接"，开关类条目直接标注当前状态）；
  - 提示语全部重写：动手前有进度（检查环境中……），出错给指向性的排查建议，
    致命错误附问题反馈地址。
"""

import json
import os
import re
import sys
import time

from . import __version__, catalog, config, proxy, service, ui, vpn, watchdog

YES_RE = re.compile(r"^[Yy]$")


def _need_root(what):
    if os.geteuid() != 0:
        ui.error(" [{}] 必须以 root 身份执行。".format(what))
        ui.warn(" 可以输入 sudo -i 切换到 root 后再运行，或直接在命令前加 sudo。")
        sys.exit(1)


def _is_active(unit):
    rc, _o, _e = service.systemctl("is-active", "--quiet", unit)
    return rc == 0


# ============================================================ 状态面板
def _ago(iso_ts):
    """把目录更新时间转成 "x 分钟/小时/天前" 的相对表述。"""
    try:
        sec = time.time() - time.mktime(time.strptime(iso_ts[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return iso_ts
    if sec < 90:
        return "刚刚"
    if sec < 3600:
        return "{} 分钟前".format(int(sec // 60))
    if sec < 86400:
        return "{} 小时前".format(int(sec // 3600))
    return "{} 天前".format(int(sec // 86400))


def status_panel(with_ip=False):
    """状态面板：菜单顶部和 gate s 共用。with_ip=True 时额外查询出口 IP 归属地。"""
    print(ui.bold(" AutoGate v{}".format(__version__)))
    ui.line()
    if vpn.is_connected():
        nid, iface = vpn.current_id() or "?", vpn.current_iface() or "?"
        cc = catalog.country_of(nid) or "?"
        typ = ""
        try:
            info = catalog.info(nid)
            typ = "机房" if info and info.get("nodeType") == "hosting" else "ISP"
        except catalog.CatalogError:
            pass
        label = "已连接 {} [{}{}]（网卡 {}）".format(nid, cc, "/" + typ if typ else "", iface)
        print(" 节点连接   : {}".format(ui.green(label)))
        if with_ip:
            from .netutil import ip_geo, public_ip
            exit_ip = public_ip(iface)
            geo = ip_geo(exit_ip) if exit_ip else ""
            print(" 出口 IP    : {}".format(
                "{}{}".format(exit_ip, "（{}）".format(geo) if geo else "") if exit_ip
                else ui.yellow("查询失败")))
    else:
        print(" 节点连接   : {}".format(ui.yellow("未连接")))

    host = config.get("SOCKS_LISTEN_HOST", "127.0.0.1")
    port = config.get("SOCKS_PORT", "37829")
    prx = ui.green("running") if _is_active("autogate-proxy") else ui.red("stopped")
    print(" SOCKS5 代理: {}  {}:{}（凭证 gate p 查看）".format(prx, host, port))

    wd = ui.green("running") if _is_active("autogate-watchdog") else ui.red("stopped")
    rot_min = config.get_int("AUTO_ROTATE_INTERVAL_MIN") if _is_active("autogate-rotate.timer") else 0
    upd_min = config.get_int("UPDATE_INTERVAL_MIN") if _is_active("autogate-update.timer") else 0
    print(" 断线看门狗 : {}    定时换节点: {}    目录自动刷新: {}".format(
        wd,
        "每 {} 分钟".format(rot_min) if rot_min else "关",
        "每 {} 分钟".format(upd_min) if upd_min else "关"))

    if os.path.exists(config.NODES_FILE):
        try:
            cat = catalog.load()
            print(" 节点目录   : {} 个节点 / {} 个国家（{}更新）".format(
                cat.get("totalNodes", "?"), len(cat.get("countries", {})),
                _ago(cat.get("updatedAt", ""))))
        except catalog.CatalogError:
            print(" 节点目录   : {}".format(ui.red("已损坏，请 gate n 重新抓取")))
    else:
        print(" 节点目录   : {}".format(ui.yellow("还没抓取过（先执行 gate n）")))
    ui.line()


def cmd_status(_args):
    status_panel(with_ip=True)
    if os.path.exists(config.DISCONNECTS_FILE):
        try:
            with open(config.DISCONNECTS_FILE) as f:
                n = len(json.load(f))
            if n:
                ui.hint(" 当前统计窗口内断联 {} 次（达到阈值看门狗会自动换节点）。".format(n))
        except Exception:
            pass
    return 0


# ============================================================ 节点目录
def cmd_nodes_update(_args):
    ui.step(" 开始抓取并筛选 VPNGate 节点……")
    return catalog.refresh_cli()


def cmd_list(args):
    try:
        cat = catalog.load()
    except catalog.CatalogError as e:
        ui.error(" {}".format(e))
        ui.hint(" 先执行 gate n 抓取节点目录。")
        return 1
    if not args:
        # 不带参数：国家总览（含 ISP / 机房分布）
        print(" {:<6}{:<8}{:<8}{:<8}{}".format("国家", "节点数", "ISP", "机房", "最低延迟(ms)"))
        for cc, nodes in sorted(cat["countries"].items()):
            n_isp = sum(1 for n in nodes if n.get("nodeType", "isp") == "isp")
            n_host = len(nodes) - n_isp
            print(" {:<6}{:<8}{:<8}{:<8}{}".format(
                cc, len(nodes), n_isp, n_host, min(n["pingMs"] for n in nodes)))
        ui.hint(" 看某国节点明细: gate l JP    连接: gate c JP（也可 gate c JP:isp / JP:hosting）")
        return 0
    cc = args[0].upper()
    nodes = catalog.flat(cat, cc)
    if not nodes:
        ui.error(" 目录里没有 {} 的节点。".format(cc))
        return 1
    print(" {:<10}{:<8}{:<10}{:<12}{:<26}{}".format(
        "ID", "类型", "延迟(ms)", "速度(Mbps)", "ISP", "ASN"))
    for n in nodes:
        typ = "机房" if n.get("nodeType") == "hosting" else "ISP"
        print(" {:<10}{:<8}{:<10}{:<12}{:<26}{}".format(
            n["id"], typ, n["pingMs"], n.get("speedMbps", ""),
            (n.get("isp", "") or "")[:24], n.get("asn", "")))
    return 0


# ============================================================ 定时器设置
def cmd_rotate_timer(args):
    if not args:
        cur = config.get_int("AUTO_ROTATE_INTERVAL_MIN")
        on = _is_active("autogate-rotate.timer")
        if on and cur:
            desc = "每 {} 分钟自动换一次（默认锁定当前节点所在国家）".format(cur)
        elif cur:
            desc = "已配置每 {} 分钟，但定时器未在运行（无 systemd 或被手动停用）".format(cur)
        else:
            desc = "已关闭"
        print(" 定时换节点：{}".format(desc))
        ui.hint(" 修改: gate t <分钟数>    关闭: gate t 0")
        return 0
    if not args[0].isdigit():
        ui.error(" 用法: gate t <分钟数，0=关闭>")
        return 1
    m = int(args[0])
    config.set("AUTO_ROTATE_INTERVAL_MIN", str(m))
    service.set_rotate(m)
    if m:
        ui.ok(" 已设置：每 {} 分钟自动换一次节点（锁定当前节点所在国家）。".format(m))
    else:
        ui.ok(" 已关闭定时换节点。")
    return 0


def cmd_refresh_timer(args):
    if not args:
        cur = config.get_int("UPDATE_INTERVAL_MIN")
        on = _is_active("autogate-update.timer")
        if on and cur:
            desc = "每 {} 分钟刷新一次".format(cur)
        elif cur:
            desc = "已配置每 {} 分钟，但定时器未在运行（无 systemd 或被手动停用）".format(cur)
        else:
            desc = "已关闭"
        print(" 节点目录自动刷新：{}".format(desc))
        ui.hint(" 修改: gate r <分钟数>    关闭: gate r 0")
        return 0
    if not args[0].isdigit():
        ui.error(" 用法: gate r <分钟数，0=关闭>")
        return 1
    m = int(args[0])
    config.set("UPDATE_INTERVAL_MIN", str(m))
    service.set_update(m)
    ui.ok(" 已设置：每 {} 分钟自动刷新节点目录（含强制测活）。".format(m) if m
          else " 已关闭目录自动刷新。")
    return 0


# ============================================================ 代理
def cmd_proxy_creds(_args=None):
    host = config.get("SOCKS_LISTEN_HOST", "127.0.0.1")
    port = config.get("SOCKS_PORT", "37829")
    user = config.get("SOCKS_USER", "")
    passwd = config.get("SOCKS_PASS", "")
    show_host = host
    if host == "0.0.0.0":
        from .netutil import public_ip
        show_host = public_ip() or "<服务器IP>"

    print(ui.bold(" SOCKS5 代理连接信息"))
    ui.line()
    print(" 地址   : {}".format(show_host))
    print(" 端口   : {}".format(port))
    print(" 用户名 : {}".format(user or ui.yellow("(未设置，无认证)")))
    print(" 密码   : {}".format(passwd or ui.yellow("(未设置)")))
    if user and passwd:
        uri = "socks5://{}:{}@{}:{}".format(user, passwd, show_host, port)
        print()
        ui.hint(" SOCKS5 URI（多数客户端可直接导入）")
        print(" {}".format(uri))
        ui.hint(" sing-box / V2Ray 风格出站模板")
        print(json.dumps({
            "type": "socks", "tag": "autogate-out", "server": show_host,
            "server_port": int(port), "version": "5",
            "username": user, "password": passwd,
        }, indent=2, ensure_ascii=False))
        ui.hint(" 测试命令")
        print(" curl -x {} https://ifconfig.me".format(uri))
    if host == "0.0.0.0":
        ui.warn(" 代理监听在 0.0.0.0，请务必在防火墙/安全组里限制来源 IP，"
                "账号密码只是第二层防护。")
    return 0


def cmd_proxy_regen(_args=None):
    user, passwd = config.gen_credentials()
    config.set("SOCKS_USER", user)
    config.set("SOCKS_PASS", passwd)
    service.restart_proxy()
    ui.ok(" 已生成新的代理账号密码，旧凭证立即失效，代理服务已重启。")
    print(" 新用户名: {}".format(user))
    print(" 新密码  : {}".format(passwd))
    return 0


def cmd_proxy(args):
    action = args[0] if args else "creds"
    if action in ("start", "stop", "restart"):
        service.systemctl(action, "autogate-proxy")
        ui.ok(" 代理服务 {} 完成。".format(action))
        return 0
    if action == "creds":
        return cmd_proxy_creds()
    if action == "regen":
        return cmd_proxy_regen()
    ui.error(" 用法: gate p [start|stop|restart|creds|regen]")
    return 1


# ============================================================ 看门狗
def cmd_watchdog_toggle(_args=None):
    """开关式（模仿 warp o 的状态自判断）：开着就关，关着就开。"""
    if _is_active("autogate-watchdog"):
        service.systemctl("disable", "--now", "autogate-watchdog")
        ui.ok(" 断线看门狗已关闭（断线后不再自动重连/换节点）。")
    else:
        service.systemctl("enable", "--now", "autogate-watchdog")
        ui.ok(" 断线看门狗已开启：断线自动重连；同一节点在 {} 分钟内断联满 {} 次"
              "自动换节点。".format(config.get_int("DISCONNECT_WINDOW_MIN"),
                                    config.get_int("DISCONNECT_THRESHOLD")))
    return 0


# ============================================================ 日志
def cmd_logs(_args):
    import subprocess
    print(ui.bold(" OpenVPN 日志（末尾 30 行）"))
    ui.line()
    try:
        with open(config.OPENVPN_LOG) as f:
            tail = f.readlines()[-30:]
        print("".join(tail) if tail else " (暂无)")
    except OSError:
        print(" (暂无)")
    print()
    print(ui.bold(" 代理 / 看门狗服务日志（journalctl 末尾 20 行）"))
    ui.line()
    for unit in ("autogate-proxy", "autogate-watchdog"):
        try:
            out = subprocess.run(
                ["journalctl", "-u", unit, "--no-pager", "-n", "20"],
                capture_output=True, text=True).stdout.strip()
            if out:
                print(out)
        except Exception:
            pass
    return 0


# ============================================================ 在线升级
def _download_to(url, dst, timeout=30):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "AutoGate-SelfUpdate"})
    with urllib.request.urlopen(req, timeout=timeout) as r, open(dst, "wb") as f:
        f.write(r.read())


def cmd_self_update(_args):
    """在线升级（对应 warp 的 `warp v`）：全部下载 + 全部语法校验通过后才替换，
    任何一步失败整体放弃，绝不出现"换了一半"的状态。"""
    import py_compile
    import shutil
    import tempfile

    pkg_dir = os.path.join(config.APP_DIR, "autogate")
    ui.step(" 在线升级中……（当前 v{}，来源 {}）".format(__version__, config.RAW_BASE))
    tmpdir = tempfile.mkdtemp(prefix="autogate-upgrade-")
    try:
        for name in config.PKG_FILES:
            print("   下载 {} ……".format(name))
            _download_to("{}/opt/autogate/autogate/{}".format(config.RAW_BASE, name),
                         os.path.join(tmpdir, name))
        _download_to("{}/opt/autogate/gate".format(config.RAW_BASE),
                     os.path.join(tmpdir, "gate"))
        for name in config.PKG_FILES:
            py_compile.compile(os.path.join(tmpdir, name), doraise=True)

        with open(os.path.join(tmpdir, "__init__.py")) as f:
            m = re.search(r"__version__\s*=\s*[\"']([^\"']+)", f.read())
        new_ver = m.group(1) if m else "?"

        for name in config.PKG_FILES:
            shutil.copyfile(os.path.join(tmpdir, name), os.path.join(pkg_dir, name))
        shutil.copyfile(os.path.join(tmpdir, "gate"), os.path.join(config.APP_DIR, "gate"))
        os.chmod(os.path.join(config.APP_DIR, "gate"), 0o755)
        shutil.rmtree(os.path.join(pkg_dir, "__pycache__"), ignore_errors=True)

        ui.ok(" 升级完成：v{} -> v{}".format(__version__, new_ver))
        if service.has_systemd():
            service.systemctl("restart", "autogate-proxy")
            if _is_active("autogate-watchdog"):
                service.systemctl("restart", "autogate-watchdog")
            print(" 代理 / 看门狗服务已重启，新版本即刻生效；当前 VPN 连接不受影响。")
        else:
            ui.hint(" 当前系统没有 systemd，如有手动运行的代理/看门狗请自行重启。")
        return 0
    except Exception as e:
        ui.error(" 升级失败：{}".format(e))
        ui.warn(" 现有安装未被改动，可稍后重试；反复失败请反馈: {}".format(config.FEEDBACK_URL))
        return 1
    finally:
        import shutil as _sh
        _sh.rmtree(tmpdir, ignore_errors=True)


# ============================================================ 卸载
def cmd_uninstall(args):
    keep_conf = bool(args) and args[0] == "--keep-config"
    ans = ui.reading("确定卸载 AutoGate 吗？将停止全部服务并删除程序文件 [y/N]: ")
    if not YES_RE.match(ans):
        print(" 已取消。")
        return 0

    ui.step(" 卸载中……")
    if service.has_systemd():
        print("   停止并移除 systemd 服务/定时器")
        service.remove_all()
    vpn.disconnect_quiet()

    for p in (config.GATE_BIN,):
        try:
            os.remove(p)
        except OSError:
            pass
    import shutil
    shutil.rmtree(config.APP_DIR, ignore_errors=True)
    shutil.rmtree(config.LOG_DIR, ignore_errors=True)
    shutil.rmtree(config.RUN_DIR, ignore_errors=True)
    if keep_conf:
        ui.ok(" 卸载完成。已保留 /etc/autogate（配置与节点目录），重装可直接续用。")
    else:
        shutil.rmtree(config.CONF_DIR, ignore_errors=True)
        ui.ok(" 卸载完成，相关文件已全部清除。")
    ui.hint(" openvpn 软件包本身未卸载，不再需要可自行移除（如 apt purge openvpn）。")
    return 0


# ============================================================ 帮助
HELP_ROWS = [
    ("h", "本帮助"),
    ("s", "查看状态（含出口 IP 及归属地）"),
    ("n", "抓取 / 刷新节点目录"),
    ("l [国家]", "列出国家总览；带国家代码列出节点明细，如 gate l JP"),
    ("c <ID|国家|ALL>", "连接节点：gate c JP 连日本最优；gate c jp-2 连指定节点；"
                        "加 :isp / :hosting 限类型，如 gate c JP:hosting"),
    ("o", "连接开关：已连接则断开，未连接则接回上次节点（自动判断）"),
    ("i [国家|ALL]", "更换节点(换IP)：默认同国内换；ALL=全球；指定国家=换过去"),
    ("t [分钟]", "定时换节点：gate t 30 每半小时换一次；0=关；留空=查看"),
    ("r [分钟]", "目录自动刷新：gate r 30 每半小时一次；0=关；留空=查看"),
    ("p", "代理连接信息（地址/账号密码/导入模板）；gate p regen 重置密码"),
    ("w", "断线看门狗开关（自动判断当前状态开或关）"),
    ("g", "查看日志（OpenVPN + 代理 + 看门狗）"),
    ("v", "在线升级 AutoGate 到最新版本"),
    ("u", "卸载（gate u --keep-config 保留配置）"),
    ("(空)", "进入交互菜单"),
]


def cmd_help(_args=None):
    print(ui.bold(" AutoGate v{} 用法: gate [选项] [参数]".format(__version__)))
    ui.line()
    for opt, desc in HELP_ROWS:
        print(" {:<16}{}".format(opt, desc))
    ui.line()
    ui.hint(" 快捷字母与 fscarmen/warp 脚本对齐：o=开关  i=换IP  v=升级  u=卸载")
    return 0


# ============================================================ 交互菜单（状态感知，动态生成）
def _menu_build():
    """按当前状态动态生成菜单项列表 [(标签, 处理函数)]。"""
    items = []
    connected = vpn.is_connected()
    if connected:
        items.append(("断开连接", lambda: (_need_root("断开"), vpn.disconnect())[1]))
        items.append(("更换节点（换 IP）", _menu_change_ip))
    else:
        items.append(("连接节点", _menu_connect))
    items.append(("刷新节点目录", lambda: (_need_root("刷新目录"), cmd_nodes_update([]))[1]))
    items.append(("查看节点列表", _menu_list))
    items.append(("查看状态详情", lambda: cmd_status([])))
    items.append(("代理连接信息", lambda: (_need_root("代理"), cmd_proxy_creds())[1]))
    items.append(("重置代理密码", _menu_regen))
    wd_on = _is_active("autogate-watchdog")
    items.append(("断线看门狗 [{}] -> {}".format(
        ui.green("开") if wd_on else ui.red("关"), "关闭" if wd_on else "开启"),
        lambda: (_need_root("看门狗"), cmd_watchdog_toggle())[1]))
    items.append(("定时换节点设置", _menu_rotate_timer))
    items.append(("目录自动刷新设置", _menu_refresh_timer))
    items.append(("查看日志", lambda: cmd_logs([])))
    items.append(("在线升级", _menu_self_update))
    items.append(("卸载", lambda: (_need_root("卸载"), cmd_uninstall([]))[1]))
    return items


def _menu_connect():
    _need_root("连接")
    k = ui.reading("要连哪里？（国家代码如 JP / 节点ID如 jp-2 / 回车=全球最优）: ")
    return vpn.connect(k or "ALL")


def _menu_change_ip():
    _need_root("换节点")
    k = ui.reading("换到哪？（回车=同国家换一个 / ALL=全球 / 国家代码=换过去）: ")
    return vpn.change_ip(k)


def _menu_list():
    cc = ui.reading("看哪个国家的明细？（回车=国家总览）: ")
    return cmd_list([cc] if cc else [])


def _menu_regen():
    _need_root("重置密码")
    ans = ui.reading("确定生成新密码吗？旧密码立即失效 [y/N]: ")
    if YES_RE.match(ans):
        return cmd_proxy_regen()
    print(" 已取消。")
    return 0


def _menu_rotate_timer():
    _need_root("定时换节点")
    m = ui.reading("间隔分钟数（0=关闭，回车=查看当前）: ")
    return cmd_rotate_timer([m] if m else [])


def _menu_refresh_timer():
    _need_root("目录刷新")
    h = ui.reading("间隔分钟数（0=关闭，回车=查看当前）: ")
    return cmd_refresh_timer([h] if h else [])


def _menu_self_update():
    _need_root("升级")
    ans = ui.reading("从 GitHub 拉取最新版本并升级？[y/N]: ")
    if YES_RE.match(ans):
        return cmd_self_update([])
    print(" 已取消。")
    return 0


def cmd_menu(_args):
    ui.clear()
    while True:
        status_panel()
        items = _menu_build()
        for idx, (label, _fn) in enumerate(items, 1):
            print(" {:>2}. {}".format(idx, label))
        print("  0. 退出")
        choice = ui.reading("请选择: ")
        print()
        if choice == "0":
            return 0
        if choice.isdigit() and 1 <= int(choice) <= len(items):
            try:
                items[int(choice) - 1][1]()
            except SystemExit:
                # 菜单里权限不足不整个退出，回菜单
                pass
        else:
            ui.warn(" 无效选择。")
        print()
        ui.reading("回车返回菜单……")
        ui.clear()


# ============================================================ 分发
def _bootstrap():
    if service.has_systemd():
        service.install_all()
    return 0


ROOT_CMDS = {"n", "c", "o", "i", "t", "r", "p", "w", "v", "u",
             "_serve-proxy", "_run-watchdog", "_bootstrap", "_autostart"}

DISPATCH = {
    "h": cmd_help,
    "s": cmd_status,
    "n": cmd_nodes_update,
    "l": cmd_list,
    "c": lambda a: vpn.connect(a[0] if a else "ALL"),
    "o": lambda a: vpn.toggle(),
    "i": lambda a: vpn.change_ip(a[0] if a else ""),
    "t": cmd_rotate_timer,
    "r": cmd_refresh_timer,
    "p": cmd_proxy,
    "w": lambda a: cmd_watchdog_toggle(),
    "g": cmd_logs,
    "v": cmd_self_update,
    "u": cmd_uninstall,
    # 内部命令（systemd / 安装脚本 / 看门狗调用）
    "_serve-proxy": lambda _a: proxy.run(),
    "_run-watchdog": lambda _a: (watchdog.run(), 0)[1],
    "_bootstrap": lambda _a: _bootstrap(),
    "_autostart": lambda _a: vpn.autostart(),
}

# 兼容别名：老用户手熟的长命令仍然可用（不在帮助里展示）
ALIASES = {
    "help": "h", "status": "s", "update": "n", "list": "l", "countries": "l",
    "connect": "c", "disconnect": "o", "rotate": "i", "proxy": "p",
    "logs": "g", "self-update": "v", "uninstall": "u", "watchdog": "w",
}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if not argv:
            return cmd_menu([])
        sub, rest = argv[0], argv[1:]
        sub = ALIASES.get(sub, sub)
        if sub == "o" and argv[0] == "disconnect":
            # 长别名 disconnect 保持"就是断开"的语义，不做开关反转
            return vpn.disconnect() if vpn.is_connected() else (print(" 当前本来就没连接。"), 0)[1]
        if sub not in DISPATCH:
            cmd_help()
            return 1
        if sub in ROOT_CMDS:
            _need_root(argv[0])
        return DISPATCH[sub](rest) or 0
    except KeyboardInterrupt:
        print()
        ui.warn(" 已中断。")
        return 130
    except BrokenPipeError:
        # `gate l | head` 之类下游提前关闭属正常，静默退出
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        return 0
