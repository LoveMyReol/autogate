#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoGate 节点目录：抓取、筛选、写盘，以及给 CLI 用的查询接口。

合并了旧版的 fetch_filter.py（抓取+筛选流水线）和 nodes_query.py（查询助手），
因为它们本就围绕同一份 nodes.json 工作，拆成两个文件只是历史原因。

抓取筛选流水线：
  拉取 VPNGate CSV -> ping/score 初筛
  -> ip-api.com 批量查 ASN，剔除机房(hosting) IP，只留 ISP/住宅出口
  -> 可用性测试（TCP端口探测 + ICMP ping，两者都通过才算可用）
  -> 按国家分组，组内按 ping 升序取前 TOP_N
输出:
  /etc/autogate/nodes.json         按国家分组的节点目录
  /etc/autogate/configs/<id>.ovpn  每个节点的 OpenVPN 配置
"""

import base64
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import config
from .netutil import ping_ok, probe_port

VPNGATE_API = "http://www.vpngate.net/api/iphone/"
IPAPI_BATCH = "http://ip-api.com/batch"

REMOTE_RE = re.compile(r"^\s*remote\s+(\S+)\s+(\d+)", re.MULTILINE)
PROTO_RE = re.compile(r"^\s*proto\s+(\S+)", re.MULTILINE)


# ============================================================ 抓取 + 筛选

def _safe_int(value, default=0):
    """VPNGate CSV 里某些字段偶尔是 '-' 之类占位符，直接 int() 会崩，容错退默认。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _open_with_retry(req, timeout, retries=2):
    """带自动重试的 urlopen（类似 curl --retry 的行为，参考 fscarmen/warp 的用法）。
    只对网络类错误（超时/连接失败/5xx/429）重试；404 之类明确的客户端错误立即抛出。"""
    last = None
    for attempt in range(retries + 1):
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429:
                raise  # 明确的请求错误，重试也没意义
            last = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        if attempt < retries:
            time.sleep(2 * (attempt + 1))
    raise last


def _http_get(url, timeout=20):
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (compatible; AutoGateBot/1.0)"})
    with _open_with_retry(req, timeout) as r:
        return r.read()


def _http_post_json(url, payload, timeout=20):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with _open_with_retry(req, timeout) as r:
        return json.loads(r.read())


def parse_remote(raw_config, fallback_ip):
    """从 .ovpn 里解析 remote host/port 与 proto，解析不到就退回 CSV 里的 IP + 默认端口。"""
    m = REMOTE_RE.search(raw_config or "")
    proto_m = PROTO_RE.search(raw_config or "")
    proto = (proto_m.group(1) if proto_m else "udp").lower()
    if m:
        return m.group(1), _safe_int(m.group(2), 1194), proto
    return fallback_ip, 1194, proto


def parse_vpngate_csv(text):
    nodes = []
    for line in text.splitlines():
        if not line or line.startswith("*") or line.startswith("#"):
            continue
        parts = line.split(",")
        if len(parts) < 15:
            continue
        (hostname, ip, score, ping, speed, country_long, country_short,
         num_sessions, uptime, _t, _tr, _lt, operator, message) = parts[:14]
        config_b64 = ",".join(parts[14:]).strip()
        if not config_b64:
            continue
        try:
            raw_config = base64.b64decode(config_b64).decode("utf-8", errors="ignore")
        except Exception:
            continue
        nodes.append({
            "hostName": hostname, "ip": ip,
            "score": _safe_int(score), "ping": _safe_int(ping), "speed": _safe_int(speed),
            "countryName": country_long, "countryCode": (country_short or "XX").upper(),
            "sessions": _safe_int(num_sessions), "uptime": _safe_int(uptime),
            "rawConfig": raw_config,
        })
    return nodes


def enrich_with_asn(nodes, chunk_size=100):
    """用 ip-api.com 批量查 ASN/ISP/hosting 标记。"""
    result = []
    for i in range(0, len(nodes), chunk_size):
        chunk = nodes[i:i + chunk_size]
        payload = [{"query": n["ip"],
                    "fields": "status,message,countryCode,isp,org,as,hosting,query"}
                   for n in chunk]
        try:
            infos = _http_post_json(IPAPI_BATCH, payload)
        except Exception as e:
            print("  [warn] ip-api batch 请求失败，跳过这一批 ({})".format(e), file=sys.stderr)
            continue
        for n, info in zip(chunk, infos):
            if not info or info.get("status") != "success":
                continue
            n = dict(n)
            n["isp"] = info.get("isp") or info.get("org") or ""
            n["asn"] = info.get("as") or ""
            n["isHosting"] = bool(info.get("hosting"))
            n["nodeType"] = "hosting" if n["isHosting"] else "isp"
            if n["countryCode"] in ("", "XX") and info.get("countryCode"):
                n["countryCode"] = info["countryCode"]
            result.append(n)
        if i + chunk_size < len(nodes):
            time.sleep(1.5)  # 避免触发 ip-api 免费额度 45次/分钟
    return result


def _test_one(node, timeout_sec):
    host, port, proto = parse_remote(node.get("rawConfig", ""), node["ip"])
    # ICMP ping 与端口探测两个信号都要通过才算可用（宁可错杀，不留测不准的节点）
    ok = ping_ok(host, timeout_sec) and probe_port(host, port, proto, timeout_sec)
    return node, ok


def filter_by_availability(nodes, cfg):
    """强制测活：每个候选都做 TCP 端口探测 + ICMP ping，两者都过才保留。
    这一步不可关闭——目录里出现连不上的节点没有意义。"""
    if not nodes:
        return nodes
    print("      正在并发测活 {} 个节点（TCP端口探测 + ICMP ping，超时 {}s）...".format(
        len(nodes), cfg["availability_timeout"]))
    alive = []
    with ThreadPoolExecutor(max_workers=cfg["availability_workers"]) as pool:
        futures = [pool.submit(_test_one, n, cfg["availability_timeout"]) for n in nodes]
        for fut in as_completed(futures):
            node, ok = fut.result()
            if ok:
                alive.append(node)
    print("      测活通过: {} / {}".format(len(alive), len(nodes)))
    return alive


def _load_filter_conf():
    node_type = (config.get("NODE_TYPE", "both") or "both").lower()
    if node_type not in ("both", "isp", "hosting"):
        node_type = "both"
    return {
        "top_n": config.get_int("TOP_N_PER_COUNTRY"),
        "top_n_hosting": config.get_int("TOP_N_HOSTING"),
        "node_type": node_type,
        "max_ping": config.get_int("MAX_PING_MS"),
        "min_score": config.get_int("MIN_SCORE"),
        "only_countries": config.get_list("ONLY_COUNTRIES"),
        "availability_timeout": config.get_float("AVAILABILITY_TIMEOUT_SEC"),
        "availability_workers": config.get_int("AVAILABILITY_WORKERS"),
    }


def _group_and_trim(nodes, cfg):
    os.makedirs(config.CONFIGS_DIR, exist_ok=True)
    by_country = {}
    for n in nodes:
        cc = n["countryCode"] or "XX"
        if cfg["only_countries"] and cc not in cfg["only_countries"]:
            continue
        by_country.setdefault(cc, []).append(n)

    want = cfg["node_type"]  # both / isp / hosting

    def _emit(cc, node, node_id):
        with open(os.path.join(config.CONFIGS_DIR, node_id + ".ovpn"), "w") as f:
            f.write(node["rawConfig"])
        return {
            "id": node_id, "hostName": node["hostName"], "ip": node["ip"],
            "countryCode": cc, "countryName": node["countryName"],
            "nodeType": node.get("nodeType", "isp"),
            "pingMs": node["ping"], "speedMbps": round(node["speed"] / 1_000_000, 1),
            "score": node["score"], "isp": node.get("isp", ""), "asn": node.get("asn", ""),
        }

    final, total = {}, 0
    for cc, group in by_country.items():
        isp_nodes = sorted((n for n in group if n.get("nodeType") == "isp"),
                           key=lambda n: n["ping"])
        host_nodes = sorted((n for n in group if n.get("nodeType") == "hosting"),
                            key=lambda n: n["ping"])
        out_list = []
        # ISP 类：id 形如 jp-1
        if want in ("both", "isp"):
            for idx, n in enumerate(isp_nodes[: cfg["top_n"]], 1):
                out_list.append(_emit(cc, n, "{}-{}".format(cc.lower(), idx)))
        # 机房类：id 形如 jp-h1，与 ISP 类编号互不冲突，一眼可辨
        if want in ("both", "hosting"):
            limit = cfg["top_n"] if want == "hosting" else cfg["top_n_hosting"]
            for idx, n in enumerate(host_nodes[:limit], 1):
                out_list.append(_emit(cc, n, "{}-h{}".format(cc.lower(), idx)))
        if out_list:
            # 同一国家内整体按延迟排序，连接时"最优"跨类型取最低延迟的那个
            out_list.sort(key=lambda x: x["pingMs"])
            final[cc] = out_list
            total += len(out_list)
    return final, total


def refresh():
    """完整的抓取 + 筛选 + 写盘流水线（旧版 fetch_filter.py 的 main）。"""
    cfg = _load_filter_conf()
    os.makedirs(config.CONFIGS_DIR, exist_ok=True)
    # 清空旧配置文件，避免残留失效节点
    for f in os.listdir(config.CONFIGS_DIR):
        os.remove(os.path.join(config.CONFIGS_DIR, f))

    from . import ui
    ui.step(" [1/5] 拉取 VPNGate 节点清单中……")
    raw_nodes = parse_vpngate_csv(_http_get(VPNGATE_API).decode("utf-8", errors="ignore"))
    print("       拿到原始节点 {} 个".format(len(raw_nodes)))

    ui.step(" [2/5] 按延迟 / 评分初筛中……")
    prelim = [n for n in raw_nodes
              if n["rawConfig"] and 0 < n["ping"] <= cfg["max_ping"]
              and n["score"] >= cfg["min_score"]]
    print("       通过初筛 {} 个（MAX_PING_MS={}, MIN_SCORE={}）".format(
        len(prelim), cfg["max_ping"], cfg["min_score"]))

    ui.step(" [3/5] 查询 ASN 归属、区分 ISP / 机房节点中……（ip-api 免费额度有限流，节点多时会慢，请耐心）")
    enriched = enrich_with_asn(prelim)
    isp_nodes = [n for n in enriched if n.get("nodeType") == "isp"]
    host_nodes = [n for n in enriched if n.get("nodeType") == "hosting"]
    want = cfg["node_type"]
    if want == "isp":
        kept = isp_nodes
    elif want == "hosting":
        kept = host_nodes
    else:
        kept = isp_nodes + host_nodes
    print("       家宽/运营商出口(ISP) {} 个，机房(hosting) {} 个（NODE_TYPE={}，本次保留 {} 个）".format(
        len(isp_nodes), len(host_nodes), want, len(kept)))
    if want != "hosting" and not isp_nodes and host_nodes:
        ui.hint("       提示：本轮没筛到 ISP 节点。纯 ISP 连通率偏低，"
                "保持默认 NODE_TYPE=both 会把机房节点一并纳入，可选节点更多。")

    ui.step(" [4/5] 强制连通性测活中……（每个节点都实测，剔除连不上的；这一步不可关闭）")
    alive = filter_by_availability(kept, cfg)
    alive_isp = sum(1 for n in alive if n.get("nodeType") == "isp")
    alive_host = len(alive) - alive_isp
    print("       测活存活：ISP {} 个 + 机房 {} 个 = {} 个".format(
        alive_isp, alive_host, len(alive)))
    if kept and not alive:
        # VPNGate 节点绝大多数走 UDP，全军覆没最常见的原因是本机出站 UDP 被限制
        ui.warn("       候选节点全部测活失败。VPNGate 节点大多使用 UDP，"
                "大概率是这台服务器的出站 UDP 被限制了，")
        ui.warn("       可联系服务商确认是否放行 UDP；也可以放宽 MAX_PING_MS / MIN_SCORE 后重试。")

    ui.step(" [5/5] 按国家分组、落盘节点目录中……")
    countries, total = _group_and_trim(alive, cfg)

    catalog = {
        "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "totalNodes": total,
        "countries": countries,
    }
    tmp = config.NODES_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)
    os.replace(tmp, config.NODES_FILE)  # 原子替换，避免写一半被杀导致文件损坏

    print()
    if total:
        n_isp = sum(1 for nodes in countries.values() for n in nodes
                    if n.get("nodeType") == "isp")
        n_host = total - n_isp
        ui.ok(" 节点目录刷新完成：{} 个节点（ISP {} + 机房 {}），覆盖 {} 个国家。".format(
            total, n_isp, n_host, len(countries)))
        ui.hint(" 下一步：gate l 看国家列表；gate c JP 连日本最优；"
                "只要某类可用 gate c JP:isp / JP:hosting。")
    else:
        ui.error(" 一个节点都没筛出来（可能全部没通过强制测活）。")
        ui.warn(" 可能原因：本机访问 vpngate.net / ip-api.com 不稳定，或出站 UDP 被限，或筛选太严。")
        ui.warn(" 可适当放宽 /etc/autogate/autogate.conf 的 MAX_PING_MS / MIN_SCORE 后重试。")


def refresh_cli():
    """带统一错误处理的 refresh 包装，供 `gate n` 调用，返回退出码。"""
    from . import ui
    try:
        refresh()
        return 0
    except urllib.error.HTTPError as e:
        ui.error(" 刷新失败：HTTP {} {}（{}）".format(e.code, e.reason, e.url))
        ui.warn(" 可能是目标服务临时限流或封锁了这台机器的出口 IP，稍等片刻再试。")
    except urllib.error.URLError as e:
        ui.error(" 刷新失败：网络请求出错（{}）".format(e.reason))
        ui.warn(" 请确认这台服务器能正常访问 vpngate.net 和 ip-api.com。")
    except Exception as e:
        ui.error(" 刷新节点目录失败：{}".format(e))
        ui.warn(" 反复出现请反馈: {}".format(config.FEEDBACK_URL))
    return 1


# ============================================================ 查询接口

class CatalogError(Exception):
    pass


def load():
    """读取 nodes.json，损坏/格式不对时抛 CatalogError。"""
    if not os.path.exists(config.NODES_FILE):
        raise CatalogError("节点目录不存在，先执行 gate update")
    try:
        with open(config.NODES_FILE) as f:
            data = json.load(f)
    except json.JSONDecodeError:
        raise CatalogError("{} 内容已损坏（不是合法 JSON），请重新执行 gate update".format(
            config.NODES_FILE))
    if not isinstance(data, dict) or "countries" not in data:
        raise CatalogError("{} 格式不对（缺少 countries 字段），请重新执行 gate update".format(
            config.NODES_FILE))
    return data


def flat(catalog, cc=None, node_type=None):
    """展开为节点列表，按延迟升序。cc 过滤国家，node_type 过滤 isp/hosting。"""
    out = []
    for c, nodes in catalog["countries"].items():
        if cc and c != cc:
            continue
        for n in nodes:
            if node_type and n.get("nodeType", "isp") != node_type:
                continue
            out.append(n)
    return sorted(out, key=lambda n: n["pingMs"])


def resolve(key):
    """把 '节点ID' 或 '国家代码' 解析成一个具体节点 ID；找不到返回 None。"""
    catalog = load()
    for n in flat(catalog):
        if n["id"] == key:
            return n["id"]
    matches = flat(catalog, key.upper())
    return matches[0]["id"] if matches else None


def candidates(key="", limit=3, after=None):
    """按请求生成"候选节点列表"（连接逻辑的统一入口）：

      key 为节点 ID       -> 只有这一个候选（明确指定，绝不偷偷换成别的节点）；
      key 为国家代码      -> 该国按延迟升序取前 limit 个；
      key 为 ALL/空       -> 全球按延迟升序取前 limit 个；
      key 支持 ":类型" 后缀限定 isp / hosting，例如：
          JP:isp      日本只要家宽/运营商出口节点
          JP:hosting  日本只要机房节点
          ALL:hosting 全球只要机房节点（机房连通率通常更高）

    after 给出时，从环上 after 的下一个开始取（用于"换节点"：跳过当前节点，
    绕一圈依次尝试后续候选）。返回节点 ID 列表，可能为空。"""
    node_type = None
    if isinstance(key, str) and ":" in key:
        key, _, suffix = key.partition(":")
        suffix = suffix.strip().lower()
        if suffix in ("isp", "hosting"):
            node_type = suffix

    cat = load()
    by_id = {n["id"]: n for n in flat(cat)}
    if key and key not in ("ALL",) and by_id.get(key):
        return [key]

    cc = None if (not key or key == "ALL") else key.upper()
    pool = flat(cat, cc, node_type)
    if not pool:
        return []
    ids = [n["id"] for n in pool]  # flat 已按延迟升序

    if after and after in ids:
        i = ids.index(after)
        ring = ids[i + 1:] + ids[:i]      # 环形：当前之后的所有节点，不含自己
        return ring[:limit]
    return ids[:limit]


def next_id(current_id, cc=None):
    """在（可选限定国家的）节点列表里，返回 current_id 的下一个；current 不在列表则返回第一个。"""
    catalog = load()
    nodes = flat(catalog, cc.upper() if cc else None)
    if not nodes:
        return None
    ids = [n["id"] for n in nodes]
    if current_id in ids:
        return ids[(ids.index(current_id) + 1) % len(ids)]
    return ids[0]


def info(node_id):
    for n in flat(load()):
        if n["id"] == node_id:
            return n
    return None


def country_of(node_id):
    n = info(node_id)
    return n["countryCode"] if n else None
