# AutoGate

基于筑波大学 [VPN Gate](https://www.vpngate.net/) 的自建 VPN 网关：自动抓取/筛选
志愿者节点，把出站流量绑定到 VPN 隧道网卡，对外提供带认证的本地 SOCKS5 代理，
自带断线看门狗、定时换节点、目录定时刷新与开机自启。

## 安装

本地已 clone 仓库：

```bash
sudo bash install.sh
```

一键远程安装：

```bash
bash <(curl -Ls https://raw.githubusercontent.com/LoveMyReol/autogate/main/install.sh)
```

自动识别 apt / dnf / yum / zypper / pacman / apk，适配 Debian/Ubuntu、
RHEL/CentOS/Rocky/Alma/Fedora、openSUSE、Arch、Alpine。安装过程会预检 TUN 设备
（缺失自动尝试 `modprobe tun`，仍无则提示 LXC/OpenVZ 容器需在服务商面板开启
TUN/TAP）。装完默认启用：SOCKS5 代理、断线看门狗、定时换节点（30 分钟）、
目录定时刷新（30 分钟）、开机自启，全部开箱即用。

装好之后两步走：

```bash
gate n        # 1. 抓取并筛选节点目录
gate c JP     # 2. 连接日本最优节点（或 gate c ALL 连全球最优）
```

## 用法

首次以外再次运行都用 `gate [选项] [参数]`：

| 选项 | 动作说明 |
| ---- | -------- |
| `h` | 帮助 |
| `s` | 查看状态：连接、出口 IP 及归属地、代理/看门狗/定时器、目录新鲜度 |
| `n` | 抓取并刷新节点目录（延迟/评分初筛 → ASN 剔机房 → 真实测活 → 按国分组）|
| `l [国家]` | 不带参数列国家总览；`gate l JP` 列日本节点明细 |
| `c <ID\|国家\|ALL>` | 连接：`gate c JP` 连日本最优；`gate c jp-2` 连指定节点；`gate c ALL` 全球最优；加 `:isp` / `:hosting` 限类型 |
| `o` | 连接开关：脚本自动判断当前状态——已连接则断开，未连接则接回上次节点 |
| `i [国家\|ALL]` | 更换节点（换 IP）：默认同国家内换；`ALL`=全球；指定国家=换过去 |
| `t [分钟]` | 定时换节点：`gate t 30` 每半小时；`0`=关闭；留空=查看当前 |
| `r [分钟]` | 目录自动刷新：`gate r 30` 每半小时一次；`0`=关闭；留空=查看当前 |
| `p` | 代理连接信息（地址/账号密码/SOCKS5 URI/sing-box 模板）；`gate p regen` 重置密码 |
| `w` | 断线看门狗开关（自动判断当前状态开或关）|
| `g` | 查看日志（OpenVPN + 代理 + 看门狗）|
| `v` | 在线升级 AutoGate 到最新版本 |
| `u` | 卸载；`gate u --keep-config` 保留配置与节点目录 |
| 其他或空 | 交互菜单 |

习惯长命令的老用户不受影响：`gate status` / `gate connect JP` / `gate rotate` /
`gate update` 等旧写法仍然可用（内部映射到同一套实现）。

## 交互菜单

不带参数运行 `gate` 进入菜单。菜单是**状态感知**的：

- 顶部先给状态面板：连接状态、SOCKS5 代理、看门狗/定时器、节点目录新鲜度
  （"42 个节点 / 12 个国家（2 小时前更新）"），交互终端里红绿标色；
- 菜单项随状态动态变化：连着时显示"断开连接 / 更换节点"，没连时显示"连接节点"；
  开关类条目直接标注当前状态，如 `断线看门狗 [开] -> 关闭`；
- 每个操作结束后回车返回菜单并清屏，输出不堆叠。

## 连接逻辑：候选列表

任何连接请求都会先被翻译成一份**候选节点列表**，再由同一个执行器依次尝试：

- 明确指定节点 ID（`gate c jp-2`）→ 候选只有它自己，失败如实报错，
  **绝不偷偷换成别的节点**；
- 国家代码（`gate c JP`）→ 该国延迟最低的前 3 个，依次尝试；
- `ALL` / 留空 → 全球延迟最低的前 3 个；
- 换节点（`gate i`）→ 从当前节点在环上的下一个开始取候选，绕圈不重复；
- `gate o` 接回 / 开机自启恢复 → 上次的节点优先，失败自动退到同国其他候选。

手动连接、换节点、看门狗自动切换、开机恢复走的都是这一条路径，行为完全一致。
连接前统一做环境预检（root / TUN 设备 / openvpn 命令，TUN 缺失自动尝试
`modprobe tun`）；隧道建立后必须**通过该网卡真连公网 IP 验证**（1.1.1.1 /
8.8.8.8 / 9.9.9.9:443，固定 IP 不依赖隧道内 DNS），验证不过按失败处理换下一个
候选。连接成功输出出口公网 IP 与归属地（国家 / ISP），一眼确认出口切换到位。

所有候选都失败时会给指向性的排查建议：VPNGate 节点大多走 UDP，如果每个国家都
连不上，多半是服务器出站 UDP 被限制，而不是节点运气差。

## 本地 SOCKS5 代理

安装即运行，默认监听 `0.0.0.0:37829`，随机生成账号密码并**强制 SOCKS5
用户名/密码认证**；配置文件 `/etc/autogate/autogate.conf` 权限 600 仅 root 可读。

- 出站流量强制绑定**当前 VPN 隧道网卡**：换节点不用重启代理，新连接自动走新网卡；
- 隧道断开时代理**拒绝新连接**，绝不悄悄回落到服务器自己的公网 IP；
- 系统默认路由全程不动（OpenVPN `--route-nopull`），SSH 等管理连接不受影响；
- `gate p` 查看连接信息（SOCKS5 URI、sing-box/V2Ray 模板、curl 测试命令），
  `gate p regen` 重置密码（代理直接读配置文件，重启服务即生效，密码不进 unit）。

**重要**：监听 `0.0.0.0` 意味着公网可达，请在防火墙/安全组把端口限制为可信来源
IP；只想本机使用就把 `SOCKS_LISTEN_HOST` 改回 `127.0.0.1` 后 `gate p restart`。

## 断线看门狗

常驻服务，默认每 20 秒检查隧道存活：断了先重连同一节点；同一节点在窗口期
（默认 15 分钟）内断联达到阈值（默认 3 次）判定不稳定，自动换下一个节点。
`gate w` 一键开关。阈值在 `/etc/autogate/autogate.conf`：

```ini
WATCHDOG_INTERVAL_SEC=20
DISCONNECT_THRESHOLD=3
DISCONNECT_WINDOW_MIN=15
AUTO_SWITCH_COUNTRY=      # 空=锁定当前国家；ALL=全球；也可固定国家如 JP
```

看门狗每轮重读配置，改完即生效不用重启。

## 节点抓取与筛选（gate n）

1. 拉取 VPNGate 节点清单（网络请求自动重试，类似 `curl --retry`）；
2. 按延迟 / 评分初筛（`MAX_PING_MS` / `MIN_SCORE`）；
3. ip-api.com 批量查 ASN，给每个节点标记 **ISP（家宽/运营商出口）或机房
   （hosting）** 类型——两类都保留，不再把机房节点直接丢弃（纯 ISP 节点在
   VPNGate 里偏少、连通率低，机房节点数量多且通常更稳）；
4. **强制**连通性测活（不可关闭）：从 `.ovpn` 解析真实 `remote` 与协议，TCP 走三次握手、UDP 发
   探测包看 ICMP port-unreachable，并结合 ICMP ping，**两个信号都通过才保留**；
   候选全部测活失败会明确提示"大概率出站 UDP 被限制"；
5. 按国家分组，ISP 类编号为 `jp-1`、机房类编号为 `jp-h1`（互不冲突、一眼可辨），
   分别限流后原子写入 `nodes.json`。

节点类型由 `NODE_TYPE` 控制：`both`（默认，两类都要）/ `isp`（只家宽）/
`hosting`（只机房）。连接时可用 `:类型` 后缀临时限定，无需改配置：

```bash
gate l JP            # 列表带"类型"列，国家总览也显示 ISP/机房 各多少个
gate c JP            # 日本最优（跨类型取延迟最低的那个）
gate c JP:isp        # 日本只连家宽/运营商出口节点
gate c JP:hosting    # 日本只连机房节点
gate c ALL:hosting   # 全球机房里选最优（连不上纯 ISP 时的兜底）
```

定时刷新由 `gate r <分钟>` 控制（默认每 30 分钟一次）；`ONLY_COUNTRIES` 可白名单限定国家。

## 在线升级（gate v）

从 GitHub 拉取全部程序文件，**全部下载完成且全部通过语法校验后**才替换现有
安装，任何一步失败整体放弃，不会出现"换了一半"。升级后自动重启代理/看门狗，
当前 VPN 连接不受影响。

## 卸载（gate u）

停止全部服务与定时器 → 断开连接 → 移除 systemd 单元与 `gate` 命令 → 删除程序、
日志、运行时目录与 `/etc/autogate`。`gate u --keep-config` 保留配置与节点目录，
重装免重新抓取。openvpn 软件包本身不动，可自行 `apt purge openvpn`。

## 目录结构

```
/etc/autogate/autogate.conf     配置文件（600，含代理密码）
/etc/autogate/nodes.json        节点目录
/etc/autogate/configs/*.ovpn    各节点 OpenVPN 配置
/etc/autogate/current.id        当前连接节点
/etc/autogate/current.iface     当前隧道网卡（代理据此绑定出站）
/etc/autogate/last.id           最近一次连过的节点（gate o 接回用）
/etc/autogate/disconnects.json  断联时间戳（看门狗判定用）
/opt/autogate/gate              gate 命令入口
/opt/autogate/autogate/         Python 包本体
/var/log/autogate/              日志
/var/run/autogate/              运行时（openvpn.pid）
```

包内模块（配置/路径/systemd 定义各只有唯一出处）：

```
config.py    路径 + 默认值 + 配置读写（唯一出处）
netutil.py   SO_BINDTODEVICE 验证 / ping / 端口探测 / PID 校验 / TUN 预检 / IP 归属地
ui.py        终端交互输出（hint/ok/warn/error/reading，非终端自动纯文本）
catalog.py   节点抓取筛选 + 目录查询 + 候选列表生成
vpn.py       连接引擎（候选列表执行器 / 开关 / 换节点 / 开机恢复）
proxy.py     本地 SOCKS5 代理
watchdog.py  断线看门狗
service.py   systemd 服务/定时器定义（唯一出处）
cli.py       命令分发 + 状态感知菜单
```

## 注意事项

- VPN Gate 是公益学术项目，节点由志愿者提供，稳定性与合规性因节点而异，
  请自行评估风险，勿用于违反当地法律或平台条款的用途。
- ip-api.com 免费额度 45 次/分钟，`gate n` 节点多时会慢，属正常现象。
- 问题反馈: https://github.com/LoveMyReol/autogate/issues

---

节点抓取思路部分来源于 `https://github.com/baoweise-bot/aimili-vpngate`；
交互设计（快捷选项 / 状态感知菜单 / 环境预检 / 提示语风格）参考
`https://gitlab.com/fscarmen/warp`。
