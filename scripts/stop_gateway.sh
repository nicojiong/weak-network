#!/usr/bin/env bash
# ==============================================================================
# 局域网弱网网关一键关闭脚本 (v5)
# 功能：测试结束后一键清空弱网规则、停止 Web 控制台与 DHCP、撤回 NAT/转发规则、
#       关闭内核 IP 转发、清理临时 IP 并取消 DHCP 开机自启。
# 用法：
#   ./stop_gateway.sh
# ==============================================================================

set -uo pipefail

ENV_STATE_FILE="/run/weaknet_env"
STATE_JSON_FILE="/run/weaknet_state.json"
WAN_IF="${WAN_IF:-}"
LAN_IF="${LAN_IF:-}"
SUBNET_CIDR="${SUBNET_CIDR:-192.168.100.0/24}"

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    cat <<EOF
用法: $0 [-h]
一键干净关闭本次弱网测试环境：
  1. 停止 weaknet_web.py 轻量 Web 控制台
  2. 清空上下行网卡的 tc 弱网队列规则
  3. 停止并禁用 isc-dhcp-server 开机自启
  4. 撤回本次添加的 iptables NAT / FORWARD 规则并关闭 ip_forward
  5. 清空内网口临时 IP，恢复 NetworkManager 托管并清理运行态文件
EOF
    exit 0
fi

# 若非 root，自动使用 sudo 重新执行
if [[ "${EUID}" -ne 0 ]]; then
    exec sudo \
        WAN_IF="$WAN_IF" \
        LAN_IF="$LAN_IF" \
        SUBNET_CIDR="$SUBNET_CIDR" \
        bash "$0"
fi

# 读取运行态网卡配置
if [[ -f "$ENV_STATE_FILE" ]]; then
    # shellcheck disable=SC1090
    source "$ENV_STATE_FILE"
fi

echo "================================================"
echo "  正在关闭局域网弱网测试环境..."
echo "================================================"

echo ">>> [1/5] 停止轻量 Web 控制台 (如正在运行)..."
if pgrep -f "weaknet_web\.py" >/dev/null 2>&1; then
    pkill -f "weaknet_web\.py" 2>/dev/null || true
    echo "    已停止 weaknet_web.py。"
else
    echo "    Web 控制台未在运行，跳过。"
fi

echo ">>> [2/5] 清空弱网 tc 限速/丢包规则..."
if [[ -n "$LAN_IF" && -d "/sys/class/net/${LAN_IF}" ]]; then
    tc qdisc del dev "$LAN_IF" root 2>/dev/null || true
fi
if [[ -n "$WAN_IF" && -d "/sys/class/net/${WAN_IF}" ]]; then
    tc qdisc del dev "$WAN_IF" root 2>/dev/null || true
fi
echo "    弱网队列规则已清空。"

echo ">>> [3/5] 停止并取消 isc-dhcp-server 开机自启..."
if systemctl list-unit-files 2>/dev/null | grep -q "^isc-dhcp-server\.service"; then
    systemctl stop isc-dhcp-server 2>/dev/null || true
    systemctl disable isc-dhcp-server >/dev/null 2>&1 || true
    echo "    isc-dhcp-server 已停止且已禁用开机自启。"
else
    echo "    未安装 isc-dhcp-server，跳过。"
fi

echo ">>> [4/5] 撤回 NAT / FORWARD 规则并关闭内核 IP 转发..."
if [[ -n "$WAN_IF" ]]; then
    iptables -t nat -D POSTROUTING -s "$SUBNET_CIDR" -o "$WAN_IF" -j MASQUERADE 2>/dev/null || true
fi
if [[ -n "$LAN_IF" && -n "$WAN_IF" ]]; then
    iptables -D FORWARD -i "$LAN_IF" -o "$WAN_IF" -j ACCEPT 2>/dev/null || true
    iptables -D FORWARD -i "$WAN_IF" -o "$LAN_IF" -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || true
fi
sysctl -w net.ipv4.ip_forward=0 > /dev/null 2>&1 || true
echo "    转发规则已撤回，net.ipv4.ip_forward=0。"

echo ">>> [5/5] 清理内网口临时 IP 与运行态文件..."
if [[ -n "$LAN_IF" && -d "/sys/class/net/${LAN_IF}" ]]; then
    ip addr flush dev "$LAN_IF" 2>/dev/null || true
    if command -v nmcli >/dev/null 2>&1 && systemctl is-active --quiet NetworkManager 2>/dev/null; then
        nmcli dev set "$LAN_IF" managed yes 2>/dev/null || true
        echo "    已清空 ${LAN_IF} 临时 IP 并恢复 NetworkManager 托管。"
    else
        echo "    已清空 ${LAN_IF} 临时 IP。"
    fi
fi
rm -f "$ENV_STATE_FILE" "$STATE_JSON_FILE"

echo ""
echo ">>> 弱网测试环境已彻底关闭！下次需要测试时直接运行 ./setup_gateway.sh --web 即可重新拉起。"
