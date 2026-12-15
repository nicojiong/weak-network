#!/usr/bin/env bash
# ==============================================================================
# 局域网弱网网关一键部署脚本 (v5)
# 功能：自动探测/配置双网卡、防 NetworkManager 干扰、配置 NAT 转发与按需 DHCP 服务
#       （默认禁用 isc-dhcp-server 开机自启，确保不测试时不驻留后台）
# 用法：
#   ./setup_gateway.sh                       # 仅启动弱网网关
#   ./setup_gateway.sh --web                 # 启动网关并直接拉起轻量 Web 控制台
#   ./setup_gateway.sh --web -p 8080         # 指定 Web 端口启动
#   ./setup_gateway.sh -w ens33 -l ens37     # 手动指定外网/内网网卡
# ==============================================================================

set -euo pipefail

# ================= 默认配置（可通过环境变量或参数覆盖） =================
WAN_IF="${WAN_IF:-}"
LAN_IF="${LAN_IF:-}"
GATEWAY_IP="${GATEWAY_IP:-192.168.100.1}"
PREFIX_LEN="${PREFIX_LEN:-24}"
SUBNET_NET="${SUBNET_NET:-192.168.100.0}"
SUBNET_MASK="${SUBNET_MASK:-255.255.255.0}"
DHCP_RANGE_START="${DHCP_RANGE_START:-192.168.100.10}"
DHCP_RANGE_END="${DHCP_RANGE_END:-192.168.100.100}"
DNS_SERVERS="${DNS_SERVERS:-223.5.5.5, 8.8.8.8}"
START_WEB="${START_WEB:-0}"
WEB_PORT="${WEB_PORT:-8080}"
ENV_STATE_FILE="/run/weaknet_env"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# ========================================================================

usage() {
    cat <<EOF
用法: $0 [-w WAN_IF] [-l LAN_IF] [--web] [-p WEB_PORT] [-h]
  -w WAN_IF     指定外网出口网卡 (NAT 模式，默认自动识别默认路由网卡)
  -l LAN_IF     指定内网弱网网卡 (桥接物理路由器，默认自动探测第二张以太网卡)
  --web / -W    网关部署完成后，直接拉起轻量 Web 控制台 (weaknet_web.py)
  -p WEB_PORT   指定 Web 控制台端口 (配合 --web 使用，默认 8080)
  -h / --help   显示帮助信息
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -w) WAN_IF="${2:?缺少 WAN_IF 参数}"; shift 2 ;;
        -l) LAN_IF="${2:?缺少 LAN_IF 参数}"; shift 2 ;;
        -W|--web) START_WEB="1"; shift ;;
        -p|--port) WEB_PORT="${2:?缺少端口参数}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "[错误] 未知参数: $1"; usage; exit 1 ;;
    esac
done

# 若非 root，自动使用 sudo 重新执行并保留自定义环境变量
if [[ "${EUID}" -ne 0 ]]; then
    exec sudo \
        WAN_IF="$WAN_IF" \
        LAN_IF="$LAN_IF" \
        GATEWAY_IP="$GATEWAY_IP" \
        PREFIX_LEN="$PREFIX_LEN" \
        SUBNET_NET="$SUBNET_NET" \
        SUBNET_MASK="$SUBNET_MASK" \
        DHCP_RANGE_START="$DHCP_RANGE_START" \
        DHCP_RANGE_END="$DHCP_RANGE_END" \
        DNS_SERVERS="$DNS_SERVERS" \
        START_WEB="$START_WEB" \
        WEB_PORT="$WEB_PORT" \
        bash "$0"
fi

# 1. 自动探测外网网卡 (WAN_IF)
if [[ -z "$WAN_IF" ]]; then
    WAN_IF="$(ip route show default 2>/dev/null | awk '/^default/ {for(i=1;i<=NF;i++) if($i=="dev") {print $(i+1); exit}}')"
fi

if [[ -z "$WAN_IF" ]] || [[ ! -d "/sys/class/net/${WAN_IF}" ]]; then
    echo "[错误] 无法自动识别外网网卡 (WAN_IF)，请检查默认路由或手动指定："
    echo "       WAN_IF=<外网口> LAN_IF=<内网口> $0"
    ip -br link show
    exit 1
fi

# 2. 自动探测内网网卡 (LAN_IF)
if [[ -z "$LAN_IF" ]]; then
    candidates=()
    for iface_path in /sys/class/net/*; do
        iface="$(basename "$iface_path")"
        # 排除回环、外网口、常见虚拟/容器/无线接口
        if [[ "$iface" == "lo" || "$iface" == "$WAN_IF" ]]; then
            continue
        fi
        if [[ "$iface" =~ ^(docker|virbr|br-|veth|vmnet|tun|tap|tailscale|wg|wl) ]]; then
            continue
        fi
        # ARPHRD_ETHER = 1
        if [[ -f "${iface_path}/type" && "$(cat "${iface_path}/type")" == "1" ]]; then
            candidates+=("$iface")
        fi
    done

    if [[ "${#candidates[@]}" -eq 1 ]]; then
        LAN_IF="${candidates[0]}"
    else
        echo "[错误] 自动探测内网网卡 (LAN_IF) 失败，找到 ${#candidates[@]} 个候选接口: ${candidates[*]:-无}"
        echo "请查看下方网卡列表，并手动指定网卡运行："
        echo "       WAN_IF=${WAN_IF} LAN_IF=<内网口> $0"
        echo ""
        ip -br addr show
        exit 1
    fi
fi

if [[ ! -d "/sys/class/net/${LAN_IF}" ]]; then
    echo "[错误] 指定的内网网卡 '${LAN_IF}' 不存在。"
    ip -br link show
    exit 1
fi

if [[ "$WAN_IF" == "$LAN_IF" ]]; then
    echo "[错误] 外网网卡 (WAN_IF) 与内网网卡 (LAN_IF) 不能相同: ${WAN_IF}"
    exit 1
fi

GATEWAY_CIDR="${GATEWAY_IP}/${PREFIX_LEN}"

echo "================================================"
echo "  弱网网关部署配置"
echo "  外网口 (WAN_IF) : ${WAN_IF}"
echo "  内网口 (LAN_IF) : ${LAN_IF}"
echo "  网关地址        : ${GATEWAY_CIDR}"
echo "  DHCP 地址池     : ${DHCP_RANGE_START} ~ ${DHCP_RANGE_END}"
echo "  路由器管理预留  : 192.168.100.2 (建议手动配置)"
echo "================================================"

echo ">>> [1/5] 解除 NetworkManager 对内网网卡的接管 (如已启用)..."
if command -v nmcli >/dev/null 2>&1 && systemctl is-active --quiet NetworkManager 2>/dev/null; then
    nmcli dev set "$LAN_IF" managed no 2>/dev/null || true
    echo "    已将 ${LAN_IF} 设为 NetworkManager unmanaged，防止静态 IP 被重置。"
else
    echo "    未检测到活跃的 NetworkManager，跳过。"
fi

echo ">>> [2/5] 配置内网网关 IP (${GATEWAY_CIDR})..."
ip addr flush dev "$LAN_IF"
ip link set "$LAN_IF" up
ip addr add "$GATEWAY_CIDR" dev "$LAN_IF"

echo ">>> [3/5] 开启内核 IP 转发与 NAT 伪装 (幂等规则，兼容 UFW)..."
sysctl -w net.ipv4.ip_forward=1 > /dev/null

# NAT MASQUERADE（幂等添加，不清空其他服务的规则）
if ! iptables -t nat -C POSTROUTING -s "${SUBNET_NET}/${PREFIX_LEN}" -o "$WAN_IF" -j MASQUERADE 2>/dev/null; then
    iptables -t nat -A POSTROUTING -s "${SUBNET_NET}/${PREFIX_LEN}" -o "$WAN_IF" -j MASQUERADE
fi

# FORWARD 放行规则插入链首，避免被 UFW 默认 DROP 策略拦截
if ! iptables -C FORWARD -i "$LAN_IF" -o "$WAN_IF" -j ACCEPT 2>/dev/null; then
    iptables -I FORWARD 1 -i "$LAN_IF" -o "$WAN_IF" -j ACCEPT
fi
if ! iptables -C FORWARD -i "$WAN_IF" -o "$LAN_IF" -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null; then
    iptables -I FORWARD 1 -i "$WAN_IF" -o "$LAN_IF" -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
fi

if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
    echo "    [提示] 检测到 UFW 防火墙处于开启状态，已通过 FORWARD 链首规则优先放行。"
    echo "           若仍遇转发受阻，可执行: sudo ufw route allow in on ${LAN_IF} out on ${WAN_IF}"
fi

echo ">>> [4/5] 检查并配置 isc-dhcp-server..."
if ! dpkg -s isc-dhcp-server >/dev/null 2>&1; then
    echo "    未安装 isc-dhcp-server，正在通过 apt 安装..."
    apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y isc-dhcp-server
fi

# 修复 sed 引号与注释行匹配问题
DHCP_DEFAULT_FILE="/etc/default/isc-dhcp-server"
touch "$DHCP_DEFAULT_FILE"
if grep -qE '^#?INTERFACESv4=' "$DHCP_DEFAULT_FILE"; then
    sed -i "s|^#\?INTERFACESv4=.*|INTERFACESv4=\"${LAN_IF}\"|" "$DHCP_DEFAULT_FILE"
else
    echo "INTERFACESv4=\"${LAN_IF}\"" >> "$DHCP_DEFAULT_FILE"
fi
if grep -qE '^#?INTERFACESv6=' "$DHCP_DEFAULT_FILE"; then
    sed -i 's|^#\?INTERFACESv6=.*|INTERFACESv6=""|' "$DHCP_DEFAULT_FILE"
else
    echo 'INTERFACESv6=""' >> "$DHCP_DEFAULT_FILE"
fi

# 首次运行时备份原 dhcpd.conf
if [[ -f /etc/dhcp/dhcpd.conf && ! -f /etc/dhcp/dhcpd.conf.orig ]]; then
    cp /etc/dhcp/dhcpd.conf /etc/dhcp/dhcpd.conf.orig
fi

cat <<EOF > /etc/dhcp/dhcpd.conf
default-lease-time 600;
max-lease-time 7200;
authoritative;

subnet ${SUBNET_NET} netmask ${SUBNET_MASK} {
  range ${DHCP_RANGE_START} ${DHCP_RANGE_END};
  option routers ${GATEWAY_IP};
  option subnet-mask ${SUBNET_MASK};
  option domain-name-servers ${DNS_SERVERS};
}
EOF

# 校验配置文件语法
dhcpd -t -cf /etc/dhcp/dhcpd.conf

# 取消 DHCP 开机自启（确保非测试期间开机不会自动后台运行），仅按需本次启动
systemctl disable isc-dhcp-server >/dev/null 2>&1 || true
systemctl restart isc-dhcp-server

# 写入运行态环境文件，供 weaknet_menu.sh、weaknet_web.py 与 stop_gateway.sh 自动读取
cat <<EOF > "$ENV_STATE_FILE"
WAN_IF="${WAN_IF}"
LAN_IF="${LAN_IF}"
GATEWAY_IP="${GATEWAY_IP}"
SUBNET_CIDR="${SUBNET_NET}/${PREFIX_LEN}"
EOF
chmod 644 "$ENV_STATE_FILE"

echo ">>> [5/5] 校验 DHCP 服务与网卡状态..."
if systemctl is-active --quiet isc-dhcp-server; then
    systemctl status isc-dhcp-server --no-pager | grep -E "Active:|Loaded:" || true
    echo ""
    echo ">>> 网关部署成功！(DHCP 已设为按需启动，关闭或重启后不会开机自启)"
    echo ">>> 结束测试时，可执行 ./stop_gateway.sh 一键干净关闭全部弱网组件。"
    if [[ "$START_WEB" == "1" ]]; then
        if [[ -f "${SCRIPT_DIR}/weaknet_web.py" ]]; then
            echo ""
            echo ">>> 正在拉起轻量 Web 控制台 (端口 ${WEB_PORT})..."
            exec python3 "${SCRIPT_DIR}/weaknet_web.py" --port "$WEB_PORT"
        else
            echo "[警告] 未找到 ${SCRIPT_DIR}/weaknet_web.py，请手动启动 Web 控制台。"
        fi
    else
        echo ">>> 下一步可执行："
        echo "    sudo python3 ${SCRIPT_DIR}/weaknet_web.py   # 启动手机/网页控制台"
        echo "    或 ./weaknet_menu.sh                        # 启动终端交互菜单"
    fi
else
    echo "[错误] isc-dhcp-server 启动失败，最近日志如下："
    journalctl -u isc-dhcp-server -n 20 --no-pager || true
    exit 1
fi
