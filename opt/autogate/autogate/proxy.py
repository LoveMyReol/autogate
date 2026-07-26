#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoGate 本地 SOCKS5 代理网关。

监听本地端口（默认 37829），把每一条出站连接强制 SO_BINDTODEVICE 绑定到当前
VPN 隧道网卡（tun*）。好处：
  - 上游代理（Xray/3x-ui 等）落地出站指向这个 SOCKS5，就总是从 VPNGate 节点出网；
  - 一旦隧道断开/正在切换，代理直接拒绝新连接，绝不"悄悄"掉回服务器本身公网 IP；
  - 换节点（gate rotate/connect）不用重启本进程，它每条新连接都重新读一次当前网卡名。

与旧版的区别：账号密码/监听地址端口改为直接从 autogate.conf 读（环境变量可覆盖），
因此 gate proxy regen-creds 改密后只需重启本服务，不必再去改 systemd unit 里的明文。
当前网卡名从 /etc/autogate/current.iface 读取，由连接成功后写入。
"""

import asyncio
import os
import socket
import struct
import sys

from . import config
from .netutil import bind_to_device


def _setting(env_key, conf_key, default):
    v = os.environ.get(env_key)
    if v is not None and v != "":
        return v
    return config.get(conf_key, default)


def current_iface():
    try:
        with open(config.CURRENT_IFACE_FILE) as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None


async def _relay(reader, writer):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        writer.close()


class Socks5Handler:
    def __init__(self, user, passwd):
        self.user = user
        self.passwd = passwd

    async def _negotiate_auth(self, reader, writer):
        """SOCKS5 握手 + 认证。返回 True 表示通过，False 表示已拒绝并关闭。"""
        hello = await reader.readexactly(2)
        ver, nmethods = hello
        methods = await reader.readexactly(nmethods)
        if ver != 5:
            writer.close()
            return False

        if self.user and self.passwd:
            # 配了账号密码：强制用户名/密码认证（RFC 1929），不允许降级成无认证
            if 0x02 not in methods:
                writer.write(b"\x05\xff")
                await writer.drain()
                writer.close()
                return False
            writer.write(b"\x05\x02")
            await writer.drain()

            await reader.readexactly(1)  # auth ver
            ulen = (await reader.readexactly(1))[0]
            uname = (await reader.readexactly(ulen)).decode("utf-8", errors="ignore")
            plen = (await reader.readexactly(1))[0]
            passwd = (await reader.readexactly(plen)).decode("utf-8", errors="ignore")
            if uname == self.user and passwd == self.passwd:
                writer.write(b"\x01\x00")
                await writer.drain()
                return True
            writer.write(b"\x01\x01")
            await writer.drain()
            writer.close()
            return False
        else:
            # 没配账号密码：退回无认证（监听 0.0.0.0 时不建议这样用）
            if 0x00 not in methods:
                writer.write(b"\x05\xff")
                await writer.drain()
                writer.close()
                return False
            writer.write(b"\x05\x00")
            await writer.drain()
            return True

    async def _read_request(self, reader, writer):
        """读取 CONNECT 请求，返回 (addr, port)；不支持的命令/地址类型返回 None 并已拒绝。"""
        ver, cmd, _rsv, atyp = await reader.readexactly(4)
        if cmd != 1:  # 只支持 CONNECT
            writer.write(b"\x05\x07\x00\x01" + b"\x00" * 6)
            await writer.drain()
            writer.close()
            return None
        if atyp == 1:
            addr = socket.inet_ntoa(await reader.readexactly(4))
        elif atyp == 3:
            length = (await reader.readexactly(1))[0]
            addr = (await reader.readexactly(length)).decode()
        elif atyp == 4:
            addr = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
        else:
            writer.close()
            return None
        port = struct.unpack("!H", await reader.readexactly(2))[0]
        return addr, port

    async def handle(self, reader, writer):
        try:
            if not await self._negotiate_auth(reader, writer):
                return
            target = await self._read_request(reader, writer)
            if target is None:
                return
            addr, port = target

            iface = current_iface()
            if not iface:
                # 没有活动隧道，直接拒绝，绝不回落到本机物理网卡
                writer.write(b"\x05\x01\x00\x01" + b"\x00" * 6)
                await writer.drain()
                writer.close()
                return

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                bind_to_device(sock, iface)
            except (PermissionError, OSError):
                writer.write(b"\x05\x01\x00\x01" + b"\x00" * 6)
                await writer.drain()
                writer.close()
                sock.close()
                return
            sock.setblocking(False)

            loop = asyncio.get_event_loop()
            try:
                await asyncio.wait_for(loop.sock_connect(sock, (addr, port)), timeout=10)
            except Exception:
                writer.write(b"\x05\x04\x00\x01" + b"\x00" * 6)
                await writer.drain()
                writer.close()
                sock.close()
                return

            writer.write(b"\x05\x00\x00\x01" + b"\x00\x00\x00\x00" + b"\x00\x00")
            await writer.drain()

            remote_reader, remote_writer = await asyncio.open_connection(sock=sock)
            await asyncio.gather(
                _relay(reader, remote_writer),
                _relay(remote_reader, writer),
            )
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        finally:
            writer.close()


async def _serve():
    host = _setting("AUTOGATE_PROXY_HOST", "SOCKS_LISTEN_HOST", "127.0.0.1")
    port = int(_setting("AUTOGATE_PROXY_PORT", "SOCKS_PORT", "37829"))
    user = _setting("AUTOGATE_PROXY_USER", "SOCKS_USER", "")
    passwd = _setting("AUTOGATE_PROXY_PASS", "SOCKS_PASS", "")

    handler = Socks5Handler(user, passwd)
    server = await asyncio.start_server(handler.handle, host, port)
    auth_desc = "用户名/密码认证已开启" if (user and passwd) else "未配置账号密码，无认证模式"
    print("AutoGate SOCKS5 代理监听于 {}:{}（{}；出站绑定当前 VPN 网卡，无隧道时拒绝连接）".format(
        host, port, auth_desc))
    if host not in ("127.0.0.1", "localhost") and not (user and passwd):
        print("[警告] 代理监听在非本地地址但没有配置账号密码认证，任何能访问到这个端口的人"
              "都能直接用你的出口带宽，强烈建议执行 gate proxy regen-creds 生成账号密码。",
              file=sys.stderr)
    async with server:
        await server.serve_forever()


def run():
    """供 systemd/CLI 调用的阻塞入口，返回退出码。"""
    try:
        asyncio.run(_serve())
    except OSError as e:
        port = _setting("AUTOGATE_PROXY_PORT", "SOCKS_PORT", "37829")
        print("[error] 代理服务启动失败: {}".format(e), file=sys.stderr)
        print("        很可能是端口 {} 被别的程序占用，可改 autogate.conf 的 SOCKS_PORT，"
              "或排查占用者：lsof -i :{} / ss -ltnp | grep {}".format(port, port, port),
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0
