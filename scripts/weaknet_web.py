#!/usr/bin/env python3
"""
WeakNet 轻量 Web 控制台 (v5) — 零第三方依赖单文件版
仅使用 Python 3 标准库，Ubuntu 开箱即用，断网环境亦可直接启停。

用法示例:
  sudo python3 scripts/weaknet_web.py
  sudo python3 scripts/weaknet_web.py --port 8080
  sudo python3 scripts/weaknet_web.py --port 8080 --token 123456
  python3 scripts/weaknet_web.py --mock --port 8080   # 本地无 Linux tc 时预览/联调
"""

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
MENU_SCRIPT = SCRIPT_DIR / "weaknet_menu.sh"
ENV_STATE_FILE = Path("/run/weaknet_env")
STATE_JSON_FILE = Path("/run/weaknet_state.json")
DHCP_LEASES_FILES = [
    Path("/var/lib/dhcp/dhcpd.leases"),
    Path("/var/lib/dhcpd/dhcpd.leases"),
]

RATE_RE = re.compile(r"^(none|0|[0-9]+(?:\.[0-9]+)?(?:bit|kbit|mbit|gbit|bps|kbps|mbps))$", re.IGNORECASE)

PRESETS: List[Dict[str, Any]] = [
    {
        "id": 1,
        "mode": "preset_1",
        "name": "2G 极差网络",
        "tag": "极慢",
        "severity": "danger",
        "desc": "偏远地区/超低速链路，适合测弱网加载、超时与降级策略",
        "down_rate": "100kbit",
        "up_rate": "50kbit",
        "rtt_delay_ms": 800,
        "rtt_jitter_ms": 100,
        "down_loss_pct": 5,
        "up_loss_pct": 5,
        "reorder_pct": 0,
        "duplicate_pct": 0,
    },
    {
        "id": 2,
        "mode": "preset_2",
        "name": "3G 弱网环境",
        "tag": "常用",
        "severity": "warn",
        "desc": "常规弱网基准测试，下载约 62.5 KB/s，每 20 次请求约丢 1 次",
        "down_rate": "500kbit",
        "up_rate": "200kbit",
        "rtt_delay_ms": 300,
        "rtt_jitter_ms": 50,
        "down_loss_pct": 2.5,
        "up_loss_pct": 2.5,
        "reorder_pct": 0,
        "duplicate_pct": 0,
    },
    {
        "id": 3,
        "mode": "preset_3",
        "name": "4G 信号不佳",
        "tag": "轻度",
        "severity": "info",
        "desc": "室内边缘信号，下载约 256 KB/s，轻微延迟与偶发丢包",
        "down_rate": "2mbit",
        "up_rate": "1mbit",
        "rtt_delay_ms": 150,
        "rtt_jitter_ms": 30,
        "down_loss_pct": 1,
        "up_loss_pct": 1,
        "reorder_pct": 0,
        "duplicate_pct": 0,
    },
    {
        "id": 4,
        "mode": "preset_4",
        "name": "电梯/地铁剧烈抖动",
        "tag": "高抖动",
        "severity": "danger",
        "desc": "信号剧烈起伏、高延迟抖动与高丢包，适合测断线重连",
        "down_rate": "1mbit",
        "up_rate": "500kbit",
        "rtt_delay_ms": 500,
        "rtt_jitter_ms": 200,
        "down_loss_pct": 10,
        "up_loss_pct": 10,
        "reorder_pct": 0,
        "duplicate_pct": 0,
    },
    {
        "id": 5,
        "mode": "preset_5",
        "name": "纯高丢包测试",
        "tag": "高丢包",
        "severity": "warn",
        "desc": "不限制带宽，仅施加高比例随机丢包，验证重传与抗丢包能力",
        "down_rate": "none",
        "up_rate": "none",
        "rtt_delay_ms": 50,
        "rtt_jitter_ms": 0,
        "down_loss_pct": 15,
        "up_loss_pct": 15,
        "reorder_pct": 0,
        "duplicate_pct": 0,
    },
    {
        "id": 6,
        "mode": "preset_6",
        "name": "乱序与重复包",
        "tag": "音视频",
        "severity": "warn",
        "desc": "25% 乱序 + 5% 重复包，专测实时音视频、UDP 与弱网协议栈",
        "down_rate": "2mbit",
        "up_rate": "1mbit",
        "rtt_delay_ms": 200,
        "rtt_jitter_ms": 40,
        "down_loss_pct": 2,
        "up_loss_pct": 2,
        "reorder_pct": 25,
        "duplicate_pct": 5,
    },
    {
        "id": 7,
        "mode": "preset_7",
        "name": "有信号无网假死",
        "tag": "断网",
        "severity": "critical",
        "desc": "100% 业务丢包且保持 Wi-Fi 不断开（本控制台直通不受影响）",
        "down_rate": "none",
        "up_rate": "none",
        "rtt_delay_ms": 0,
        "rtt_jitter_ms": 0,
        "down_loss_pct": 100,
        "up_loss_pct": 100,
        "reorder_pct": 0,
        "duplicate_pct": 0,
    },
]

PRESET_BY_ID = {p["id"]: p for p in PRESETS}


class WeakNetController:
    """封装弱网状态读写、脚本调用与设备探测，线程安全。"""

    def __init__(self, mock: bool = False):
        self.mock = mock
        self._lock = threading.Lock()
        self._mock_state: Dict[str, Any] = self._default_normal_state("ens33", "ens37", "192.168.100.1")
        self._last_state: Optional[Dict[str, Any]] = None

    def _persist_state(self, state: Dict[str, Any]) -> None:
        """同步保存状态到内存与 /run/weaknet_state.json，避免旧版脚本或权限问题导致状态丢失。"""
        self._last_state = dict(state)
        if self.mock:
            return
        try:
            STATE_JSON_FILE.write_text(
                json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.chmod(STATE_JSON_FILE, 0o644)
        except OSError:
            pass

    @staticmethod
    def _parse_time_ms(val_str: str, unit: str) -> float:
        v = float(val_str)
        u = unit.lower()
        if u == "s":
            return v * 1000.0
        if u == "us":
            return v / 1000.0
        return v

    @staticmethod
    def _normalize_tc_rate(rate_str: str) -> str:
        """将 tc 输出的速率规范为小写，并将 1Gbit / 1000Mbit（HTB 无限制占位）映射为 none。"""
        m = re.match(r"^([0-9]+(?:\.[0-9]+)?)(bit|kbit|mbit|gbit)$", rate_str.strip(), re.I)
        if not m:
            return rate_str.strip().lower()
        val = float(m.group(1))
        unit = m.group(2).lower()
        if (unit == "gbit" and val >= 1.0) or (unit == "mbit" and val >= 1000.0):
            return "none"
        num_txt = str(int(val)) if abs(val - int(val)) < 1e-9 else f"{val:g}"
        return f"{num_txt}{unit}"

    @classmethod
    def _parse_tc_single(cls, text: str) -> Dict[str, Any]:
        """从单张网卡的 tc qdisc/class 输出中提取真实带宽、延迟、抖动、丢包、乱序与重复包。"""
        result: Dict[str, Any] = {
            "rate": "none",
            "delay_ms": 0.0,
            "jitter_ms": 0.0,
            "loss_pct": 0.0,
            "reorder_pct": 0.0,
            "duplicate_pct": 0.0,
        }
        if not text:
            return result

        # 优先读取业务队列 class htb 1:10 的限速，其次兼容 tbf 限速
        m_htb = re.search(r"class\s+htb\s+1:10\b[^\n]*?\brate\s+([0-9.]+[A-Za-z]+)", text)
        if m_htb:
            result["rate"] = cls._normalize_tc_rate(m_htb.group(1))
        else:
            m_tbf = re.search(r"qdisc\s+tbf\b[^\n]*?\brate\s+([0-9.]+[A-Za-z]+)", text)
            if m_tbf:
                result["rate"] = cls._normalize_tc_rate(m_tbf.group(1))

        # 解析 netem 延迟与抖动（如 delay 150.0ms  25.0ms 或 delay 1.0s）
        m_delay = re.search(
            r"\bdelay\s+([0-9.]+)(s|ms|us)(?:\s+([0-9.]+)(s|ms|us))?",
            text,
            re.I,
        )
        if m_delay:
            result["delay_ms"] = cls._parse_time_ms(m_delay.group(1), m_delay.group(2))
            if m_delay.group(3) and m_delay.group(4):
                result["jitter_ms"] = cls._parse_time_ms(m_delay.group(3), m_delay.group(4))

        m_loss = re.search(r"\bloss\s+(?:random\s+)?([0-9.]+)%", text, re.I)
        if m_loss:
            result["loss_pct"] = float(m_loss.group(1))

        m_reorder = re.search(r"\breorder\s+([0-9.]+)%", text, re.I)
        if m_reorder:
            result["reorder_pct"] = float(m_reorder.group(1))

        m_dup = re.search(r"\bduplicate\s+([0-9.]+)%", text, re.I)
        if m_dup:
            result["duplicate_pct"] = float(m_dup.group(1))

        return result

    @classmethod
    def _parse_tc_metrics(cls, tc_raw: Dict[str, str]) -> Dict[str, Any]:
        lan = cls._parse_tc_single(tc_raw.get("lan", ""))
        wan = cls._parse_tc_single(tc_raw.get("wan", ""))
        return {
            "down_rate": lan["rate"],
            "up_rate": wan["rate"],
            "rtt_delay_ms": round(lan["delay_ms"] + wan["delay_ms"], 2),
            "rtt_jitter_ms": round(lan["jitter_ms"] + wan["jitter_ms"], 2),
            "down_loss_pct": round(lan["loss_pct"], 2),
            "up_loss_pct": round(wan["loss_pct"], 2),
            "reorder_pct": round(max(lan["reorder_pct"], wan["reorder_pct"]), 2),
            "duplicate_pct": round(max(lan["duplicate_pct"], wan["duplicate_pct"]), 2),
        }

    @staticmethod
    def _now_str() -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S")

    @classmethod
    def _default_normal_state(cls, wan_if: str, lan_if: str, gateway_ip: str) -> Dict[str, Any]:
        return {
            "mode": "normal",
            "label": "正常网络",
            "down_rate": "none",
            "up_rate": "none",
            "rtt_delay_ms": 0,
            "rtt_jitter_ms": 0,
            "down_loss_pct": 0,
            "up_loss_pct": 0,
            "reorder_pct": 0,
            "duplicate_pct": 0,
            "wan_if": wan_if,
            "lan_if": lan_if,
            "gateway_ip": gateway_ip,
            "updated_at": cls._now_str(),
        }

    def read_interfaces(self) -> Dict[str, str]:
        if self.mock:
            return {"wan_if": "ens33", "lan_if": "ens37", "gateway_ip": "192.168.100.1"}

        info = {"wan_if": "", "lan_if": "", "gateway_ip": "192.168.100.1"}
        if ENV_STATE_FILE.is_file():
            try:
                for line in ENV_STATE_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    v = v.strip().strip('"').strip("'")
                    if k == "WAN_IF":
                        info["wan_if"] = v
                    elif k == "LAN_IF":
                        info["lan_if"] = v
                    elif k == "GATEWAY_IP":
                        info["gateway_ip"] = v
            except OSError:
                pass

        # 若环境文件缺失则尝试从系统路由探测
        if not info["wan_if"]:
            out = self._run_cmd_text(["ip", "route", "show", "default"])
            m = re.search(r"\bdev\s+(\S+)", out)
            if m:
                info["wan_if"] = m.group(1)

        if not info["lan_if"] and Path("/sys/class/net").is_dir():
            candidates = []
            for p in sorted(Path("/sys/class/net").iterdir()):
                name = p.name
                if name in ("lo", info["wan_if"]):
                    continue
                if re.match(r"^(docker|virbr|br-|veth|vmnet|tun|tap|tailscale|wg|wl)", name):
                    continue
                type_file = p / "type"
                try:
                    if type_file.is_file() and type_file.read_text().strip() == "1":
                        candidates.append(name)
                except OSError:
                    continue
            if len(candidates) == 1:
                info["lan_if"] = candidates[0]

        return info

    @staticmethod
    def _run_cmd_text(cmd: List[str], timeout: int = 8) -> str:
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return (res.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    def read_tc_raw(self, ifaces: Dict[str, str]) -> Dict[str, str]:
        if self.mock:
            st = self._mock_state
            if st["mode"] == "normal":
                return {
                    "lan": "qdisc fq_codel 0: root refcnt 2 (模拟环境：正常网络)",
                    "wan": "qdisc fq_codel 0: root refcnt 2 (模拟环境：正常网络)",
                }
            ow_d = st["rtt_delay_ms"] / 2.0
            ow_j = st["rtt_jitter_ms"] / 2.0
            lan_rate = "1000mbit" if st["down_rate"] == "none" else st["down_rate"]
            wan_rate = "1000mbit" if st["up_rate"] == "none" else st["up_rate"]
            return {
                "lan": (
                    f"qdisc htb 1: root default 0x10\n"
                    f"class htb 1:20 root rate 1000Mbit ceil 1000Mbit  # 网关管理直通({st['gateway_ip']})\n"
                    f"class htb 1:10 root rate {lan_rate} ceil {lan_rate}\n"
                    f"qdisc netem 10: parent 1:10 limit 1000 delay {ow_d:g}ms {ow_j:g}ms loss {st['down_loss_pct']}%"
                ),
                "wan": (
                    f"qdisc htb 1: root default 0x10 (rate {wan_rate})\n"
                    f"qdisc netem 10: parent 1:10 limit 1000 delay {ow_d:g}ms {ow_j:g}ms loss {st['up_loss_pct']}%"
                ),
            }

        lan_if = ifaces.get("lan_if", "")
        wan_if = ifaces.get("wan_if", "")
        lan_out = ""
        wan_out = ""
        if lan_if:
            q = self._run_cmd_text(["tc", "qdisc", "show", "dev", lan_if])
            c = self._run_cmd_text(["tc", "class", "show", "dev", lan_if])
            lan_out = "\n".join(x for x in (q, c) if x)
        if wan_if:
            q = self._run_cmd_text(["tc", "qdisc", "show", "dev", wan_if])
            c = self._run_cmd_text(["tc", "class", "show", "dev", wan_if])
            wan_out = "\n".join(x for x in (q, c) if x)
        return {"lan": lan_out or "(未检测到内网口)", "wan": wan_out or "(未检测到外网口)"}

    @staticmethod
    def _parse_dhcp_leases() -> Dict[str, Dict[str, str]]:
        """解析 isc-dhcp-server 租约文件，返回 {ip: {hostname, mac}}。"""
        leases: Dict[str, Dict[str, str]] = {}
        for path in DHCP_LEASES_FILES:
            if not path.is_file():
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for block in re.finditer(r"lease\s+([0-9.]+)\s*\{([^}]*)\}", content, re.S):
                ip = block.group(1)
                body = block.group(2)
                mac_m = re.search(r"hardware\s+ethernet\s+([0-9a-fA-F:]+);", body)
                host_m = re.search(r'client-hostname\s+"([^"]+)";', body)
                state_m = re.search(r"binding\s+state\s+(\w+);", body)
                if state_m and state_m.group(1).lower() == "free":
                    continue
                leases[ip] = {
                    "mac": mac_m.group(1).lower() if mac_m else "",
                    "hostname": host_m.group(1).strip() if host_m else "",
                }
            if leases:
                break
        return leases

    def read_devices(self, ifaces: Dict[str, str], client_ip: str = "") -> List[Dict[str, Any]]:
        if self.mock:
            return [
                {
                    "ip": "192.168.100.12",
                    "mac": "a4:83:e7:11:22:33",
                    "hostname": "iPhone-15-Pro",
                    "state": "REACHABLE",
                    "is_self": client_ip in ("127.0.0.1", "192.168.100.12"),
                },
                {
                    "ip": "192.168.100.18",
                    "mac": "64:cc:2e:44:55:66",
                    "hostname": "Xiaomi-14",
                    "state": "STALE",
                    "is_self": client_ip == "192.168.100.18",
                },
                {
                    "ip": "192.168.100.2",
                    "mac": "bc:46:99:77:88:99",
                    "hostname": "TL-XDR3010 (AP 管理口)",
                    "state": "REACHABLE",
                    "is_self": False,
                },
            ]

        lan_if = ifaces.get("lan_if", "")
        if not lan_if:
            return []

        leases = self._parse_dhcp_leases()
        out = self._run_cmd_text(["ip", "neigh", "show", "dev", lan_if])
        devices_by_ip: Dict[str, Dict[str, Any]] = {}

        for line in out.splitlines():
            parts = line.split()
            if not parts:
                continue
            ip = parts[0]
            if ":" in ip:
                # 忽略 IPv6 链路本地地址，聚焦 IPv4 测试终端
                continue
            state = parts[-1] if parts else "UNKNOWN"
            if state == "FAILED":
                continue
            mac = ""
            if "lladdr" in parts:
                idx = parts.index("lladdr")
                if idx + 1 < len(parts):
                    mac = parts[idx + 1].lower()
            lease = leases.get(ip, {})
            hostname = lease.get("hostname", "")
            devices_by_ip[ip] = {
                "ip": ip,
                "mac": mac or lease.get("mac", ""),
                "hostname": hostname or "未知设备",
                "state": state,
                "is_self": ip == client_ip,
            }

        # 补充租约中存在但 ARP 暂未刷新的设备
        for ip, lease in leases.items():
            if ip not in devices_by_ip:
                devices_by_ip[ip] = {
                    "ip": ip,
                    "mac": lease.get("mac", ""),
                    "hostname": lease.get("hostname") or "未知设备",
                    "state": "DHCP",
                    "is_self": ip == client_ip,
                }

        def ip_sort_key(item: Dict[str, Any]) -> Tuple[int, ...]:
            try:
                return tuple(int(x) for x in item["ip"].split("."))
            except ValueError:
                return (999, 999, 999, 999)

        return sorted(devices_by_ip.values(), key=ip_sort_key)

    def read_state(self, ifaces: Dict[str, str], tc_raw: Dict[str, str]) -> Dict[str, Any]:
        if self.mock:
            return dict(self._mock_state)

        wan_if = ifaces.get("wan_if", "")
        lan_if = ifaces.get("lan_if", "")
        gateway_ip = ifaces.get("gateway_ip", "192.168.100.1")

        # 检查底层是否实际存在 netem / htb / tbf 规则
        tc_combined = f"{tc_raw.get('lan', '')}\n{tc_raw.get('wan', '')}"
        tc_has_weaknet = (
            ("qdisc netem" in tc_combined)
            or ("qdisc htb" in tc_combined)
            or ("qdisc tbf" in tc_combined)
        )

        # 1. 优先读取共享状态文件 /run/weaknet_state.json
        if STATE_JSON_FILE.is_file():
            try:
                data = json.loads(STATE_JSON_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    if not tc_has_weaknet and data.get("mode") != "normal":
                        return self._default_normal_state(wan_if, lan_if, gateway_ip)
                    data.setdefault("wan_if", wan_if)
                    data.setdefault("lan_if", lan_if)
                    data.setdefault("gateway_ip", gateway_ip)
                    return data
            except (OSError, ValueError):
                pass

        # 2. 其次回退到本进程最近一次写入的内存状态
        if self._last_state is not None:
            if not tc_has_weaknet and self._last_state.get("mode") != "normal":
                return self._default_normal_state(wan_if, lan_if, gateway_ip)
            data = dict(self._last_state)
            data.setdefault("wan_if", wan_if)
            data.setdefault("lan_if", lan_if)
            data.setdefault("gateway_ip", gateway_ip)
            return data

        # 3. 若存在外部/旧脚本设置的 tc 规则，直接从 tc 原始输出中解析真实指标展示
        if tc_has_weaknet:
            parsed = self._parse_tc_metrics(tc_raw)
            return {
                "mode": "external",
                "label": "外部 tc 规则生效中",
                "down_rate": parsed["down_rate"],
                "up_rate": parsed["up_rate"],
                "rtt_delay_ms": parsed["rtt_delay_ms"],
                "rtt_jitter_ms": parsed["rtt_jitter_ms"],
                "down_loss_pct": parsed["down_loss_pct"],
                "up_loss_pct": parsed["up_loss_pct"],
                "reorder_pct": parsed["reorder_pct"],
                "duplicate_pct": parsed["duplicate_pct"],
                "wan_if": wan_if,
                "lan_if": lan_if,
                "gateway_ip": gateway_ip,
                "updated_at": self._now_str(),
            }

        return self._default_normal_state(wan_if, lan_if, gateway_ip)

    def get_full_status(self, client_ip: str = "") -> Dict[str, Any]:
        ifaces = self.read_interfaces()
        tc_raw = self.read_tc_raw(ifaces)
        state = self.read_state(ifaces, tc_raw)
        devices = self.read_devices(ifaces, client_ip=client_ip)
        return {
            "ok": True,
            "mock": self.mock,
            "state": state,
            "interfaces": ifaces,
            "devices": devices,
            "tc_raw": tc_raw,
            "presets": PRESETS,
        }

    def _run_menu_script(self, args: List[str]) -> Tuple[bool, str]:
        if not MENU_SCRIPT.is_file():
            return False, f"未找到底层脚本: {MENU_SCRIPT}"
        cmd = ["bash", str(MENU_SCRIPT)] + args
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            output = "\n".join(x for x in (res.stdout.strip(), res.stderr.strip()) if x)
            if res.returncode != 0:
                return False, output or f"脚本退出码 {res.returncode}"
            return True, output or "执行成功"
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"执行底层脚本异常: {exc}"

    def apply_preset(self, preset_id: int) -> Tuple[bool, str]:
        if preset_id not in PRESET_BY_ID:
            return False, f"无效预设编号: {preset_id}（有效范围 1-7）"
        p = PRESET_BY_ID[preset_id]
        with self._lock:
            ifaces = self.read_interfaces()
            new_state = {
                "mode": p["mode"],
                "label": p["name"],
                "down_rate": p["down_rate"],
                "up_rate": p["up_rate"],
                "rtt_delay_ms": p["rtt_delay_ms"],
                "rtt_jitter_ms": p["rtt_jitter_ms"],
                "down_loss_pct": p["down_loss_pct"],
                "up_loss_pct": p["up_loss_pct"],
                "reorder_pct": p["reorder_pct"],
                "duplicate_pct": p["duplicate_pct"],
                "wan_if": ifaces.get("wan_if", ""),
                "lan_if": ifaces.get("lan_if", ""),
                "gateway_ip": ifaces.get("gateway_ip", "192.168.100.1"),
                "updated_at": self._now_str(),
            }
            if self.mock:
                self._mock_state = new_state
                return True, f"[模拟] 已切换至 {p['name']}"
            ok, msg = self._run_menu_script(["--preset", str(preset_id)])
            if ok:
                self._persist_state(new_state)
            return ok, msg

    @staticmethod
    def _validate_num(val: Any, name: str, min_v: float, max_v: float) -> Tuple[bool, float, str]:
        try:
            num = float(val)
        except (TypeError, ValueError):
            return False, 0.0, f"{name} 必须为数字"
        if num < min_v or num > max_v:
            return False, 0.0, f"{name} 超出允许范围 ({min_v} ~ {max_v})"
        return True, num, ""

    @staticmethod
    def _fmt_num(num: float) -> str:
        if abs(num - int(num)) < 1e-9:
            return str(int(num))
        return f"{num:.2f}".rstrip("0").rstrip(".")

    def apply_custom(self, payload: Dict[str, Any]) -> Tuple[bool, str]:
        down_rate = str(payload.get("down_rate", "none")).strip().lower() or "none"
        up_rate = str(payload.get("up_rate", "none")).strip().lower() or "none"
        if down_rate == "0":
            down_rate = "none"
        if up_rate == "0":
            up_rate = "none"

        if not RATE_RE.match(down_rate):
            return False, f"下行带宽格式无效: {down_rate}（示例: 500kbit, 2mbit, none）"
        if not RATE_RE.match(up_rate):
            return False, f"上行带宽格式无效: {up_rate}（示例: 200kbit, 1mbit, none）"

        checks = [
            ("rtt_delay_ms", "目标总 RTT 延迟", 0, 10000),
            ("rtt_jitter_ms", "目标总 RTT 抖动", 0, 5000),
            ("down_loss_pct", "下行丢包率", 0, 100),
            ("up_loss_pct", "上行丢包率", 0, 100),
            ("reorder_pct", "乱序比例", 0, 100),
            ("duplicate_pct", "重复包比例", 0, 100),
        ]
        parsed: Dict[str, float] = {}
        for key, label, lo, hi in checks:
            ok, num, err = self._validate_num(payload.get(key, 0), label, lo, hi)
            if not ok:
                return False, err
            parsed[key] = num

        if parsed["reorder_pct"] > 0 and parsed["rtt_delay_ms"] <= 0:
            return False, "开启乱序 (reorder) 时，目标总 RTT 延迟必须大于 0 ms"

        with self._lock:
            ifaces = self.read_interfaces()
            new_state = {
                "mode": "custom",
                "label": "自定义弱网",
                "down_rate": down_rate,
                "up_rate": up_rate,
                "rtt_delay_ms": parsed["rtt_delay_ms"],
                "rtt_jitter_ms": parsed["rtt_jitter_ms"],
                "down_loss_pct": parsed["down_loss_pct"],
                "up_loss_pct": parsed["up_loss_pct"],
                "reorder_pct": parsed["reorder_pct"],
                "duplicate_pct": parsed["duplicate_pct"],
                "wan_if": ifaces.get("wan_if", ""),
                "lan_if": ifaces.get("lan_if", ""),
                "gateway_ip": ifaces.get("gateway_ip", "192.168.100.1"),
                "updated_at": self._now_str(),
            }
            if self.mock:
                self._mock_state = new_state
                return True, "[模拟] 已应用自定义弱网参数"

            args = [
                "--custom",
                down_rate,
                up_rate,
                self._fmt_num(parsed["rtt_delay_ms"]),
                self._fmt_num(parsed["rtt_jitter_ms"]),
                self._fmt_num(parsed["down_loss_pct"]),
                self._fmt_num(parsed["up_loss_pct"]),
                self._fmt_num(parsed["reorder_pct"]),
                self._fmt_num(parsed["duplicate_pct"]),
            ]
            ok, msg = self._run_menu_script(args)
            if ok:
                self._persist_state(new_state)
            return ok, msg

    def reset_network(self) -> Tuple[bool, str]:
        with self._lock:
            ifaces = self.read_interfaces()
            normal_state = self._default_normal_state(
                ifaces.get("wan_if", ""),
                ifaces.get("lan_if", ""),
                ifaces.get("gateway_ip", "192.168.100.1"),
            )
            if self.mock:
                self._mock_state = normal_state
                return True, "[模拟] 已清空所有弱网限制，网络恢复正常"
            ok, msg = self._run_menu_script(["--reset"])
            if ok:
                self._persist_state(normal_state)
            return ok, msg


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <title>WeakNet 弱网控制台</title>
  <style>
    :root {
      --bg: #0f172a;
      --surface: #1e293b;
      --surface-2: #273549;
      --border: #334155;
      --text: #f8fafc;
      --muted: #94a3b8;
      --primary: #3b82f6;
      --primary-hover: #2563eb;
      --green: #22c55e;
      --green-bg: rgba(34, 197, 94, 0.14);
      --amber: #f59e0b;
      --amber-bg: rgba(245, 158, 11, 0.14);
      --red: #ef4444;
      --red-bg: rgba(239, 68, 68, 0.16);
      --radius: 14px;
    }
    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
      padding-bottom: 36px;
    }
    .container {
      max-width: 860px;
      margin: 0 auto;
      padding: 14px 14px 28px;
    }
    .header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 14px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .brand-icon {
      width: 36px;
      height: 36px;
      border-radius: 10px;
      background: linear-gradient(135deg, #3b82f6, #06b6d4);
      display: grid;
      place-items: center;
      font-weight: 800;
      font-size: 16px;
      color: #fff;
      flex-shrink: 0;
    }
    .brand h1 {
      margin: 0;
      font-size: 18px;
      font-weight: 700;
      letter-spacing: 0.2px;
    }
    .brand .sub {
      font-size: 12px;
      color: var(--muted);
    }
    .mock-badge {
      display: none;
      font-size: 11px;
      padding: 3px 8px;
      border-radius: 999px;
      background: var(--amber-bg);
      color: var(--amber);
      border: 1px solid rgba(245, 158, 11, 0.35);
      font-weight: 600;
    }
    .status-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 16px;
      margin-bottom: 14px;
      transition: border-color 0.2s ease;
    }
    .status-card.state-normal { border-color: rgba(34, 197, 94, 0.55); }
    .status-card.state-weak { border-color: rgba(245, 158, 11, 0.65); }
    .status-card.state-critical { border-color: rgba(239, 68, 68, 0.75); }
    .status-top {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .status-indicator {
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .dot {
      width: 12px;
      height: 12px;
      border-radius: 50%;
      flex-shrink: 0;
    }
    .state-normal .dot { background: var(--green); box-shadow: 0 0 10px var(--green); }
    .state-weak .dot { background: var(--amber); box-shadow: 0 0 10px var(--amber); }
    .state-critical .dot { background: var(--red); box-shadow: 0 0 10px var(--red); }
    .status-title {
      font-size: 18px;
      font-weight: 700;
    }
    .status-meta {
      font-size: 12px;
      color: var(--muted);
      margin-top: 2px;
    }
    .btn {
      border: none;
      border-radius: 10px;
      font-size: 14px;
      font-weight: 600;
      padding: 10px 16px;
      cursor: pointer;
      min-height: 44px;
      transition: transform 0.08s ease, opacity 0.15s ease, background 0.15s ease;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
    }
    .btn:active { transform: scale(0.98); }
    .btn:disabled { opacity: 0.55; cursor: not-allowed; }
    .btn-reset {
      background: var(--green);
      color: #052e16;
      font-weight: 700;
      padding: 10px 18px;
    }
    .btn-primary {
      background: var(--primary);
      color: #fff;
      width: 100%;
    }
    .btn-primary:hover { background: var(--primary-hover); }
    .btn-ghost {
      background: var(--surface-2);
      color: var(--text);
      border: 1px solid var(--border);
      padding: 8px 12px;
      min-height: 36px;
      font-size: 13px;
    }
    .metrics-bar {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 8px;
      margin-top: 14px;
      padding-top: 12px;
      border-top: 1px solid var(--border);
    }
    @media (max-width: 600px) {
      .metrics-bar { grid-template-columns: repeat(2, 1fr); }
    }
    .metric-box {
      background: rgba(15, 23, 42, 0.55);
      border-radius: 10px;
      padding: 8px 10px;
    }
    .metric-label { font-size: 11px; color: var(--muted); }
    .metric-val { font-size: 14px; font-weight: 700; margin-top: 2px; }
    .metric-sub { font-size: 11px; color: var(--muted); }

    .tabs {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 6px;
      background: var(--surface);
      padding: 5px;
      border-radius: 12px;
      border: 1px solid var(--border);
      margin-bottom: 14px;
    }
    .tab-btn {
      background: transparent;
      color: var(--muted);
      border: none;
      border-radius: 9px;
      padding: 10px 8px;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
      min-height: 42px;
    }
    .tab-btn.active {
      background: var(--primary);
      color: #fff;
    }
    .panel { display: none; }
    .panel.active { display: block; }

    .preset-grid {
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 10px;
    }
    @media (max-width: 580px) {
      .preset-grid { grid-template-columns: 1fr; }
    }
    .preset-card {
      text-align: left;
      background: var(--surface);
      border: 1.5px solid var(--border);
      border-radius: var(--radius);
      padding: 14px;
      color: var(--text);
      cursor: pointer;
      transition: border-color 0.15s ease, background 0.15s ease, transform 0.08s ease;
      position: relative;
    }
    .preset-card:active { transform: scale(0.99); }
    .preset-card:hover { border-color: #64748b; background: var(--surface-2); }
    .preset-card.active {
      border-color: var(--primary);
      background: rgba(59, 130, 246, 0.14);
      box-shadow: 0 0 0 1px rgba(59, 130, 246, 0.35);
    }
    .preset-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 6px;
    }
    .preset-name {
      font-size: 15px;
      font-weight: 700;
    }
    .pill {
      font-size: 11px;
      font-weight: 700;
      padding: 2px 8px;
      border-radius: 999px;
      white-space: nowrap;
    }
    .pill-info { background: rgba(59, 130, 246, 0.18); color: #93c5fd; }
    .pill-warn { background: var(--amber-bg); color: #fcd34d; }
    .pill-danger { background: var(--red-bg); color: #fca5a5; }
    .pill-critical { background: #dc2626; color: #fff; }
    .preset-desc {
      font-size: 12px;
      color: var(--muted);
      margin-bottom: 10px;
    }
    .preset-specs {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }
    .spec-chip {
      font-size: 11px;
      padding: 3px 7px;
      border-radius: 6px;
      background: rgba(15, 23, 42, 0.65);
      color: #cbd5e1;
      border: 1px solid rgba(51, 65, 85, 0.8);
    }

    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 16px;
      margin-bottom: 12px;
    }
    .card-title {
      font-size: 15px;
      font-weight: 700;
      margin: 0 0 12px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .form-grid {
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 12px;
    }
    @media (max-width: 580px) {
      .form-grid { grid-template-columns: 1fr; }
    }
    .field label {
      display: block;
      font-size: 12px;
      color: var(--muted);
      margin-bottom: 5px;
      font-weight: 600;
    }
    .input-row {
      display: flex;
      gap: 6px;
    }
    input[type="number"], input[type="password"], select {
      width: 100%;
      background: #0f172a;
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 9px;
      padding: 10px 12px;
      font-size: 15px;
      min-height: 44px;
      outline: none;
    }
    input:focus, select:focus { border-color: var(--primary); }
    .unit-select { width: 112px; flex-shrink: 0; }
    .live-preview {
      margin-top: 14px;
      margin-bottom: 14px;
      padding: 12px;
      border-radius: 10px;
      background: rgba(15, 23, 42, 0.65);
      border: 1px dashed var(--border);
      font-size: 13px;
      color: #cbd5e1;
    }
    .live-preview strong { color: #fff; }
    .device-list {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .device-item {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 10px 12px;
      border-radius: 10px;
      background: rgba(15, 23, 42, 0.55);
      border: 1px solid rgba(51, 65, 85, 0.7);
    }
    .device-host { font-weight: 700; font-size: 14px; }
    .device-sub { font-size: 12px; color: var(--muted); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    .self-tag {
      font-size: 11px;
      padding: 2px 7px;
      border-radius: 999px;
      background: var(--green-bg);
      color: var(--green);
      font-weight: 700;
      margin-left: 6px;
    }
    pre.raw-box {
      margin: 0;
      padding: 12px;
      border-radius: 10px;
      background: #0b1120;
      color: #93c5fd;
      font-size: 12px;
      overflow-x: auto;
      white-space: pre-wrap;
      word-break: break-all;
      border: 1px solid #1e293b;
    }
    .tips {
      font-size: 12px;
      color: var(--muted);
      margin-top: 10px;
      line-height: 1.6;
    }
    .toast {
      position: fixed;
      left: 50%;
      bottom: 22px;
      transform: translateX(-50%) translateY(20px);
      background: #1e293b;
      color: #fff;
      border: 1px solid var(--border);
      padding: 10px 18px;
      border-radius: 999px;
      font-size: 13px;
      font-weight: 600;
      box-shadow: 0 10px 30px rgba(0, 0, 0, 0.45);
      opacity: 0;
      pointer-events: none;
      transition: all 0.2s ease;
      z-index: 999;
      max-width: 92vw;
      text-align: center;
    }
    .toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
    .toast.err { border-color: var(--red); background: #450a0a; color: #fecaca; }
    .toast.ok { border-color: var(--green); background: #052e16; color: #bbf7d0; }

    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(2, 6, 23, 0.78);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 16px;
      z-index: 1000;
    }
    .modal-backdrop.open { display: flex; }
    .modal {
      width: 100%;
      max-width: 360px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 18px;
    }
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <div class="brand">
        <div class="brand-icon">WN</div>
        <div>
          <h1>WeakNet 弱网控制台</h1>
          <div class="sub" id="ifaceSubtitle">正在读取网关网卡状态...</div>
        </div>
      </div>
      <span class="mock-badge" id="mockBadge">MOCK 演示模式</span>
    </div>

    <!-- 顶部状态卡 -->
    <div class="status-card state-normal" id="statusCard">
      <div class="status-top">
        <div class="status-indicator">
          <div class="dot"></div>
          <div>
            <div class="status-title" id="statusLabel">正常网络</div>
            <div class="status-meta" id="statusTime">等待同步...</div>
          </div>
        </div>
        <button class="btn btn-reset" id="btnReset" onclick="resetNetwork()">一键恢复正常</button>
      </div>
      <div class="metrics-bar">
        <div class="metric-box">
          <div class="metric-label">下行带宽</div>
          <div class="metric-val" id="mDown">不限速</div>
          <div class="metric-sub" id="mDownKB">全速直通</div>
        </div>
        <div class="metric-box">
          <div class="metric-label">上行带宽</div>
          <div class="metric-val" id="mUp">不限速</div>
          <div class="metric-sub" id="mUpKB">全速直通</div>
        </div>
        <div class="metric-box">
          <div class="metric-label">目标总 RTT</div>
          <div class="metric-val" id="mRtt">0 ms</div>
          <div class="metric-sub" id="mRttOneWay">单向 0 ms</div>
        </div>
        <div class="metric-box">
          <div class="metric-label">单向 / 往返丢包</div>
          <div class="metric-val" id="mLoss">0%</div>
          <div class="metric-sub" id="mLossRtt">往返 0%</div>
        </div>
      </div>
    </div>

    <!-- 导航栏 -->
    <div class="tabs">
      <button class="tab-btn active" data-tab="presets" onclick="switchTab('presets')">快捷场景</button>
      <button class="tab-btn" data-tab="custom" onclick="switchTab('custom')">自定义参数</button>
      <button class="tab-btn" data-tab="devices" onclick="switchTab('devices')">设备与诊断</button>
    </div>

    <!-- Tab 1: 快捷预设 -->
    <section class="panel active" id="panel-presets">
      <div class="preset-grid" id="presetGrid"></div>
      <div class="tips">
        提示：网关已自动为管理通道（192.168.100.1）开辟 HTB 直通白名单，即使切到「有信号无网假死（100% 丢包）」或 2G 极慢网络，本网页仍可秒开并一键恢复。
      </div>
    </section>

    <!-- Tab 2: 自定义参数 -->
    <section class="panel" id="panel-custom">
      <div class="card">
        <div class="card-title">
          <span>自定义弱网参数</span>
          <button class="btn btn-ghost" type="button" onclick="fillFromCurrent()">填入当前值</button>
        </div>
        <form id="customForm" onsubmit="submitCustom(event)">
          <div class="form-grid">
            <div class="field">
              <label>下行带宽（外网 → 手机）</label>
              <div class="input-row">
                <input type="number" id="cDownVal" min="0" step="any" value="500" oninput="updateCustomPreview()" />
                <select class="unit-select" id="cDownUnit" onchange="updateCustomPreview()">
                  <option value="kbit" selected>kbit</option>
                  <option value="mbit">mbit</option>
                  <option value="none">不限速</option>
                </select>
              </div>
            </div>
            <div class="field">
              <label>上行带宽（手机 → 外网）</label>
              <div class="input-row">
                <input type="number" id="cUpVal" min="0" step="any" value="200" oninput="updateCustomPreview()" />
                <select class="unit-select" id="cUpUnit" onchange="updateCustomPreview()">
                  <option value="kbit" selected>kbit</option>
                  <option value="mbit">mbit</option>
                  <option value="none">不限速</option>
                </select>
              </div>
            </div>
            <div class="field">
              <label>目标总 RTT 往返延迟（ms）</label>
              <input type="number" id="cRtt" min="0" max="10000" step="any" value="200" oninput="updateCustomPreview()" />
            </div>
            <div class="field">
              <label>目标总 RTT 抖动 ±（ms）</label>
              <input type="number" id="cJitter" min="0" max="5000" step="any" value="40" oninput="updateCustomPreview()" />
            </div>
            <div class="field">
              <label>下行单向丢包率（%）</label>
              <input type="number" id="cDownLoss" min="0" max="100" step="any" value="5" oninput="updateCustomPreview()" />
            </div>
            <div class="field">
              <label>上行单向丢包率（%）</label>
              <input type="number" id="cUpLoss" min="0" max="100" step="any" value="5" oninput="updateCustomPreview()" />
            </div>
            <div class="field">
              <label>包乱序比例（%，需延迟 &gt; 0）</label>
              <input type="number" id="cReorder" min="0" max="100" step="any" value="0" oninput="updateCustomPreview()" />
            </div>
            <div class="field">
              <label>重复包比例（%）</label>
              <input type="number" id="cDup" min="0" max="100" step="any" value="0" oninput="updateCustomPreview()" />
            </div>
          </div>

          <div class="live-preview" id="customPreview">正在计算等效指标...</div>
          <button class="btn btn-primary" type="submit" id="btnApplyCustom">应用自定义弱网</button>
        </form>
      </div>
    </section>

    <!-- Tab 3: 在线设备 & tc 诊断 -->
    <section class="panel" id="panel-devices">
      <div class="card">
        <div class="card-title">
          <span>已接入测试 Wi-Fi 设备 (<span id="devCount">0</span>)</span>
          <button class="btn btn-ghost" type="button" onclick="fetchStatus(true)">刷新</button>
        </div>
        <div class="device-list" id="deviceList">
          <div class="device-sub">加载中...</div>
        </div>
      </div>

      <div class="card">
        <div class="card-title">
          <span>底层 tc 生效规则（实时排查）</span>
        </div>
        <div style="margin-bottom: 8px; font-size: 12px; color: var(--muted);">下行内网口 (<span id="rawLanName">-</span>)：</div>
        <pre class="raw-box" id="rawLan">-</pre>
        <div style="margin: 12px 0 8px; font-size: 12px; color: var(--muted);">上行外网口 (<span id="rawWanName">-</span>)：</div>
        <pre class="raw-box" id="rawWan">-</pre>
      </div>
    </section>
  </div>

  <!-- 可选 Token 鉴权弹窗 -->
  <div class="modal-backdrop" id="tokenModal">
    <div class="modal">
      <div class="card-title" style="margin-bottom: 8px;">需要访问口令</div>
      <div class="sub" style="margin-bottom: 12px; color: var(--muted); font-size: 13px;">
        管理员已启用口令保护，请输入启动参数中的 <code>--token</code>：
      </div>
      <input type="password" id="tokenInput" placeholder="输入访问口令" style="margin-bottom: 12px;" />
      <button class="btn btn-primary" onclick="saveToken()">确认并继续</button>
    </div>
  </div>

  <div class="toast" id="toast"></div>

  <script>
    let latestData = null;
    let busy = false;
    let toastTimer = null;

    function getToken() {
      return localStorage.getItem('weaknet_token') || '';
    }

    function saveToken() {
      const val = document.getElementById('tokenInput').value.trim();
      localStorage.setItem('weaknet_token', val);
      document.getElementById('tokenModal').classList.remove('open');
      fetchStatus(true);
    }

    function showToast(msg, type = 'ok') {
      const el = document.getElementById('toast');
      el.textContent = msg;
      el.className = 'toast show ' + type;
      clearTimeout(toastTimer);
      toastTimer = setTimeout(() => { el.className = 'toast'; }, 2800);
    }

    function rateToKBps(rateStr) {
      if (!rateStr || rateStr === 'none' || rateStr === '0') return '全速直通';
      const m = String(rateStr).match(/^([0-9.]+)\s*(kbit|mbit|gbit|bit)$/i);
      if (!m) return rateStr;
      const val = parseFloat(m[1]);
      const unit = m[2].toLowerCase();
      let kbps = 0;
      if (unit === 'bit') kbps = val / 8000;
      else if (unit === 'kbit') kbps = val / 8;
      else if (unit === 'mbit') kbps = (val * 1000) / 8;
      else if (unit === 'gbit') kbps = (val * 1000000) / 8;
      if (kbps >= 1000) return `≈ ${(kbps / 1000).toFixed(2)} MB/s`;
      return `≈ ${kbps.toFixed(1).replace(/\.0$/, '')} KB/s`;
    }

    function calcRttLoss(dLoss, uLoss) {
      const d = Math.min(100, Math.max(0, Number(dLoss) || 0)) / 100;
      const u = Math.min(100, Math.max(0, Number(uLoss) || 0)) / 100;
      return ((1 - (1 - d) * (1 - u)) * 100);
    }

    function fmtNum(v) {
      const n = Number(v) || 0;
      return Number.isInteger(n) ? String(n) : n.toFixed(1).replace(/\.0$/, '');
    }

    function switchTab(name) {
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
      document.querySelectorAll('.panel').forEach(p => p.classList.toggle('active', p.id === 'panel-' + name));
      if (name === 'devices') fetchStatus(false);
    }

    async function apiCall(path, method = 'GET', body = null) {
      const headers = { 'Accept': 'application/json' };
      const token = getToken();
      if (token) headers['X-WeakNet-Token'] = token;
      const opts = { method, headers };
      if (body !== null) {
        headers['Content-Type'] = 'application/json';
        opts.body = JSON.stringify(body);
      }
      const res = await fetch(path, opts);
      if (res.status === 401) {
        document.getElementById('tokenModal').classList.add('open');
        throw new Error('需要访问口令');
      }
      const data = await res.json();
      if (!res.ok || !data.ok) {
        throw new Error(data.error || `请求失败 (${res.status})`);
      }
      return data;
    }

    function render(data) {
      latestData = data;
      const st = data.state;
      const ifaces = data.interfaces || {};

      document.getElementById('mockBadge').style.display = data.mock ? 'inline-block' : 'none';
      document.getElementById('ifaceSubtitle').textContent =
        `下行 ${ifaces.lan_if || '-'} · 上行 ${ifaces.wan_if || '-'} · 网关 ${ifaces.gateway_ip || '-'}`;

      const card = document.getElementById('statusCard');
      card.classList.remove('state-normal', 'state-weak', 'state-critical');
      if (st.mode === 'normal') {
        card.classList.add('state-normal');
      } else if (Number(st.down_loss_pct) >= 100 || Number(st.up_loss_pct) >= 100) {
        card.classList.add('state-critical');
      } else {
        card.classList.add('state-weak');
      }

      document.getElementById('statusLabel').textContent = st.label || st.mode;
      document.getElementById('statusTime').textContent = `最近更新：${st.updated_at || '-'}`;

      const isNormal = st.mode === 'normal';
      document.getElementById('mDown').textContent = (!st.down_rate || st.down_rate === 'none') ? '不限速' : st.down_rate;
      document.getElementById('mDownKB').textContent = rateToKBps(st.down_rate);
      document.getElementById('mUp').textContent = (!st.up_rate || st.up_rate === 'none') ? '不限速' : st.up_rate;
      document.getElementById('mUpKB').textContent = rateToKBps(st.up_rate);

      const rtt = Number(st.rtt_delay_ms) || 0;
      const jit = Number(st.rtt_jitter_ms) || 0;
      document.getElementById('mRtt').textContent = jit > 0 ? `${fmtNum(rtt)} ± ${fmtNum(jit)} ms` : `${fmtNum(rtt)} ms`;
      document.getElementById('mRttOneWay').textContent = jit > 0
        ? `单向 ${fmtNum(rtt / 2)} ± ${fmtNum(jit / 2)} ms`
        : `单向 ${fmtNum(rtt / 2)} ms`;

      const dl = Number(st.down_loss_pct) || 0;
      const ul = Number(st.up_loss_pct) || 0;
      const rttLoss = calcRttLoss(dl, ul);
      document.getElementById('mLoss').textContent = dl === ul ? `${fmtNum(dl)}%` : `下${fmtNum(dl)}% / 上${fmtNum(ul)}%`;
      document.getElementById('mLossRtt').textContent = `往返约 ${fmtNum(rttLoss)}%`;

      document.getElementById('btnReset').disabled = busy || isNormal;

      // 渲染预设卡片
      const grid = document.getElementById('presetGrid');
      grid.innerHTML = (data.presets || []).map(p => {
        const active = st.mode === p.mode ? 'active' : '';
        const eqLoss = fmtNum(calcRttLoss(p.down_loss_pct, p.up_loss_pct));
        const bwText = p.down_rate === 'none'
          ? '不限速'
          : `下 ${p.down_rate} (${rateToKBps(p.down_rate)}) / 上 ${p.up_rate}`;
        const rttText = p.rtt_jitter_ms > 0
          ? `RTT ${p.rtt_delay_ms}±${p.rtt_jitter_ms}ms`
          : `RTT ${p.rtt_delay_ms}ms`;
        const extra = p.reorder_pct > 0 ? `<span class="spec-chip">乱序 ${p.reorder_pct}% / 重复 ${p.duplicate_pct}%</span>` : '';
        return `
          <button class="preset-card ${active}" onclick="applyPreset(${p.id})" ${busy ? 'disabled' : ''}>
            <div class="preset-head">
              <span class="preset-name">[${p.id}] ${p.name}</span>
              <span class="pill pill-${p.severity}">${active ? '生效中' : p.tag}</span>
            </div>
            <div class="preset-desc">${p.desc}</div>
            <div class="preset-specs">
              <span class="spec-chip">${bwText}</span>
              <span class="spec-chip">${rttText}</span>
              <span class="spec-chip">单向丢包 ${p.down_loss_pct}% (往返 ${eqLoss}%)</span>
              ${extra}
            </div>
          </button>`;
      }).join('');

      // 渲染在线设备
      const devices = data.devices || [];
      document.getElementById('devCount').textContent = devices.length;
      const devList = document.getElementById('deviceList');
      if (devices.length === 0) {
        devList.innerHTML = '<div class="device-sub">当前暂无接入设备（请确认手机已连接 WeakNet_Test）</div>';
      } else {
        devList.innerHTML = devices.map(d => `
          <div class="device-item">
            <div>
              <div class="device-host">${escapeHtml(d.hostname)}${d.is_self ? '<span class="self-tag">当前手机</span>' : ''}</div>
              <div class="device-sub">${escapeHtml(d.ip)} · ${escapeHtml(d.mac || 'MAC 未知')}</div>
            </div>
            <span class="spec-chip">${escapeHtml(d.state)}</span>
          </div>
        `).join('');
      }

      document.getElementById('rawLanName').textContent = ifaces.lan_if || '-';
      document.getElementById('rawWanName').textContent = ifaces.wan_if || '-';
      document.getElementById('rawLan').textContent = (data.tc_raw && data.tc_raw.lan) || '-';
      document.getElementById('rawWan').textContent = (data.tc_raw && data.tc_raw.wan) || '-';
    }

    function escapeHtml(s) {
      return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    }

    function buildRate(valId, unitId) {
      const unit = document.getElementById(unitId).value;
      const valEl = document.getElementById(valId);
      valEl.disabled = (unit === 'none');
      if (unit === 'none') return 'none';
      const v = parseFloat(valEl.value);
      if (isNaN(v) || v <= 0) return 'none';
      return `${v}${unit}`;
    }

    function updateCustomPreview() {
      const down = buildRate('cDownVal', 'cDownUnit');
      const up = buildRate('cUpVal', 'cUpUnit');
      const rtt = Math.max(0, parseFloat(document.getElementById('cRtt').value) || 0);
      const jit = Math.max(0, parseFloat(document.getElementById('cJitter').value) || 0);
      const dl = Math.min(100, Math.max(0, parseFloat(document.getElementById('cDownLoss').value) || 0));
      const ul = Math.min(100, Math.max(0, parseFloat(document.getElementById('cUpLoss').value) || 0));
      const eqLoss = fmtNum(calcRttLoss(dl, ul));
      document.getElementById('customPreview').innerHTML =
        `<div>实测下载上限：<strong>${down === 'none' ? '不限速' : down + ' (' + rateToKBps(down) + ')'}</strong> ｜ 上传上限：<strong>${up === 'none' ? '不限速' : up + ' (' + rateToKBps(up) + ')'}</strong></div>` +
        `<div>单向实际写入延迟：<strong>${fmtNum(rtt / 2)}ms ± ${fmtNum(jit / 2)}ms</strong>（往返 RTT = ${fmtNum(rtt)}ms）</div>` +
        `<div>等效往返综合丢包率：<strong>约 ${eqLoss}%</strong></div>`;
    }

    function parseRateToInputs(rateStr, valId, unitId) {
      const unitEl = document.getElementById(unitId);
      const valEl = document.getElementById(valId);
      if (!rateStr || rateStr === 'none' || rateStr === '0') {
        unitEl.value = 'none';
        valEl.value = '0';
      } else {
        const m = String(rateStr).match(/^([0-9.]+)(kbit|mbit)$/i);
        if (m) {
          valEl.value = m[1];
          unitEl.value = m[2].toLowerCase();
        }
      }
    }

    function fillFromCurrent() {
      if (!latestData || !latestData.state) return;
      const st = latestData.state;
      parseRateToInputs(st.down_rate, 'cDownVal', 'cDownUnit');
      parseRateToInputs(st.up_rate, 'cUpVal', 'cUpUnit');
      document.getElementById('cRtt').value = st.rtt_delay_ms || 0;
      document.getElementById('cJitter').value = st.rtt_jitter_ms || 0;
      document.getElementById('cDownLoss').value = st.down_loss_pct || 0;
      document.getElementById('cUpLoss').value = st.up_loss_pct || 0;
      document.getElementById('cReorder').value = st.reorder_pct || 0;
      document.getElementById('cDup').value = st.duplicate_pct || 0;
      updateCustomPreview();
      showToast('已载入当前生效参数');
    }

    async function fetchStatus(showFeedback = false) {
      try {
        const data = await apiCall('/api/status');
        render(data);
        if (showFeedback) showToast('状态已刷新');
      } catch (err) {
        if (showFeedback) showToast(err.message, 'err');
      }
    }

    async function applyPreset(id) {
      if (busy) return;
      busy = true;
      try {
        const data = await apiCall('/api/preset', 'POST', { preset: id });
        render(data);
        showToast(`已切换：${data.state.label}`);
      } catch (err) {
        showToast(err.message, 'err');
      } finally {
        busy = false;
        if (latestData) render(latestData);
      }
    }

    async function submitCustom(e) {
      e.preventDefault();
      if (busy) return;
      busy = true;
      document.getElementById('btnApplyCustom').disabled = true;
      try {
        const payload = {
          down_rate: buildRate('cDownVal', 'cDownUnit'),
          up_rate: buildRate('cUpVal', 'cUpUnit'),
          rtt_delay_ms: parseFloat(document.getElementById('cRtt').value) || 0,
          rtt_jitter_ms: parseFloat(document.getElementById('cJitter').value) || 0,
          down_loss_pct: parseFloat(document.getElementById('cDownLoss').value) || 0,
          up_loss_pct: parseFloat(document.getElementById('cUpLoss').value) || 0,
          reorder_pct: parseFloat(document.getElementById('cReorder').value) || 0,
          duplicate_pct: parseFloat(document.getElementById('cDup').value) || 0,
        };
        const data = await apiCall('/api/custom', 'POST', payload);
        render(data);
        showToast('已应用自定义弱网规则');
      } catch (err) {
        showToast(err.message, 'err');
      } finally {
        busy = false;
        document.getElementById('btnApplyCustom').disabled = false;
        if (latestData) render(latestData);
      }
    }

    async function resetNetwork() {
      if (busy) return;
      busy = true;
      try {
        const data = await apiCall('/api/reset', 'POST', {});
        render(data);
        showToast('已恢复正常网络');
      } catch (err) {
        showToast(err.message, 'err');
      } finally {
        busy = false;
        if (latestData) render(latestData);
      }
    }

    updateCustomPreview();
    fetchStatus(false);
    setInterval(() => {
      if (!document.hidden && !busy) fetchStatus(false);
    }, 8000);
  </script>
</body>
</html>
"""


def make_handler(controller: WeakNetController, token: str):
    class WeakNetHTTPHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            ts = time.strftime("%H:%M:%S")
            sys.stdout.write(f"[{ts}] {self.client_address[0]} - {format % args}\n")
            sys.stdout.flush()

        def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, html: str) -> None:
            raw = html.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            if not token:
                return True
            req_token = self.headers.get("X-WeakNet-Token", "")
            if req_token != token:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "口令错误或未提供"})
                return False
            return True

        def _read_json_body(self) -> Tuple[bool, Dict[str, Any]]:
            length_hdr = self.headers.get("Content-Length", "0")
            try:
                length = int(length_hdr)
            except ValueError:
                return False, {}
            if length <= 0:
                return True, {}
            if length > 64 * 1024:
                return False, {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
                return isinstance(parsed, dict), parsed if isinstance(parsed, dict) else {}
            except ValueError:
                return False, {}

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send_html(HTML_PAGE)
                return
            if path == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
                return
            if path == "/api/status":
                if not self._check_auth():
                    return
                data = controller.get_full_status(client_ip=self.client_address[0])
                self._send_json(HTTPStatus.OK, data)
                return
            if path == "/health":
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not Found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if not self._check_auth():
                return

            ok_body, body = self._read_json_body()
            if not ok_body:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "无效的 JSON 请求体"})
                return

            if path == "/api/preset":
                try:
                    preset_id = int(body.get("preset", 0))
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "preset 必须为整数"})
                    return
                ok, msg = controller.apply_preset(preset_id)
                if not ok:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": msg})
                    return
                data = controller.get_full_status(client_ip=self.client_address[0])
                data["message"] = msg
                self._send_json(HTTPStatus.OK, data)
                return

            if path == "/api/custom":
                ok, msg = controller.apply_custom(body)
                if not ok:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": msg})
                    return
                data = controller.get_full_status(client_ip=self.client_address[0])
                data["message"] = msg
                self._send_json(HTTPStatus.OK, data)
                return

            if path == "/api/reset":
                ok, msg = controller.reset_network()
                if not ok:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": msg})
                    return
                data = controller.get_full_status(client_ip=self.client_address[0])
                data["message"] = msg
                self._send_json(HTTPStatus.OK, data)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not Found"})

    return WeakNetHTTPHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="WeakNet 零依赖单文件轻量 Web 控制台")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=8080, help="监听端口（默认 8080）")
    parser.add_argument("--token", default="", help="可选访问口令（留空则局域网内免密访问）")
    parser.add_argument("--mock", action="store_true", help="模拟演示模式（不调用系统 tc，便于开发/预览）")
    parser.add_argument("--no-sudo", action="store_true", help="跳过自动 sudo 提权检查")
    args = parser.parse_args()

    # Linux 真机模式下若非 root，自动通过 sudo 重新拉起，避免后台调用 tc 阻塞等待密码
    if not args.mock and not args.no_sudo and hasattr(os, "geteuid") and os.geteuid() != 0:
        print("[提示] 修改 tc 弱网规则需要 root 权限，正在通过 sudo 重新启动...")
        os.execvp("sudo", ["sudo", sys.executable] + sys.argv)

    controller = WeakNetController(mock=args.mock)
    handler_cls = make_handler(controller, token=args.token)

    class ReusableThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True

    server = ReusableThreadingHTTPServer((args.host, args.port), handler_cls)
    ifaces = controller.read_interfaces()
    gw_ip = ifaces.get("gateway_ip") or "192.168.100.1"

    print("=" * 56)
    print("  WeakNet 轻量 Web 控制台已启动 (Python 3 零依赖版)")
    print(f"  模式      : {'MOCK 模拟模式' if args.mock else '真机网关模式'}")
    print(f"  手机访问  : http://{gw_ip}:{args.port}  (连接 WeakNet_Test 后打开)")
    print(f"  本机访问  : http://127.0.0.1:{args.port}")
    print(f"  访问口令  : {'已开启 (--token)' if args.token else '未开启 (局域网直连)'}")
    print("  按 Ctrl+C 停止服务")
    print("=" * 56)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n>>> Web 控制台已停止（当前生效的弱网规则保持不变）。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
