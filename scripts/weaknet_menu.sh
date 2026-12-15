#!/usr/bin/env bash
# ==============================================================================
# 局域网弱网场景控制台脚本 (v5) - 基于 tc + htb + netem
# 特性：
#   1. 自动读取 /run/weaknet_env 或自动探测 WAN_IF / LAN_IF
#   2. 使用 HTB + Netem 替代固定 burst 的 TBF，避免高带宽下限速不准
#   3. 严格按“总往返 RTT 折半分配到上下行”建模，避免双向叠加导致延迟翻倍
#   4. LAN_IF 自动为网关本机 IP (默认 192.168.100.1) 开辟 HTB 直通管理通道，
#      即使在 100% 丢包或 2G 极差弱网下，Web 控制台与 DHCP 依然毫秒级可达
#   5. 同时支持交互式菜单与非交互 CLI 参数（便于自动化脚本与 Web 控制台调用）
#
# CLI 用法示例：
#   ./weaknet_menu.sh                        # 启动交互菜单
#   ./weaknet_menu.sh --preset 2             # 一键切换至预设 2 (3G 弱网)
#   ./weaknet_menu.sh --reset                # 清空弱网规则恢复正常
#   ./weaknet_menu.sh --status               # 查看当前生效规则与接入设备
#   ./weaknet_menu.sh --custom 1mbit 500kbit 200 40 5 5
# ==============================================================================

set -uo pipefail

ENV_STATE_FILE="/run/weaknet_env"
STATE_JSON_FILE="/run/weaknet_state.json"
WAN_IF="${WAN_IF:-}"
LAN_IF="${LAN_IF:-}"
GATEWAY_IP="${GATEWAY_IP:-192.168.100.1}"

# 优先读取 setup_gateway.sh 留存的网卡状态
if [[ -f "$ENV_STATE_FILE" ]]; then
    # shellcheck disable=SC1090
    source "$ENV_STATE_FILE"
fi

# 若仍未指定则自动探测
detect_interfaces() {
    if [[ -z "$WAN_IF" ]]; then
        WAN_IF="$(ip route show default 2>/dev/null | awk '/^default/ {for(i=1;i<=NF;i++) if($i=="dev") {print $(i+1); exit}}')"
    fi
    if [[ -z "$LAN_IF" ]]; then
        local candidates=()
        local iface_path iface
        for iface_path in /sys/class/net/*; do
            iface="$(basename "$iface_path")"
            if [[ "$iface" == "lo" || "$iface" == "$WAN_IF" ]]; then
                continue
            fi
            if [[ "$iface" =~ ^(docker|virbr|br-|veth|vmnet|tun|tap|tailscale|wg|wl) ]]; then
                continue
            fi
            if [[ -f "${iface_path}/type" && "$(cat "${iface_path}/type")" == "1" ]]; then
                candidates+=("$iface")
            fi
        done
        if [[ "${#candidates[@]}" -eq 1 ]]; then
            LAN_IF="${candidates[0]}"
        fi
    fi

    if [[ -z "$WAN_IF" || -z "$LAN_IF" ]]; then
        echo "[错误] 无法识别双网卡 (WAN_IF='${WAN_IF}', LAN_IF='${LAN_IF}')。"
        echo "请先执行 ./setup_gateway.sh，或手动指定："
        echo "  WAN_IF=ens33 LAN_IF=ens37 $0"
        exit 1
    fi
}

# 提权封装（便于普通用户直接运行）
run_tc() {
    if [[ "${EUID}" -eq 0 ]]; then
        tc "$@"
    else
        sudo tc "$@"
    fi
}

# 写入当前弱网状态 JSON（供 Web 控制台与命令行保持状态同步）
write_state_json() {
    local mode="$1"
    local label="$2"
    local down_rate="$3"
    local up_rate="$4"
    local rtt_delay="$5"
    local rtt_jitter="$6"
    local down_loss="$7"
    local up_loss="$8"
    local reorder="${9:-0}"
    local duplicate="${10:-0}"
    local ts
    ts="$(date '+%Y-%m-%d %H:%M:%S')"
    local payload
    payload="$(cat <<EOF
{
  "mode": "${mode}",
  "label": "${label}",
  "down_rate": "${down_rate}",
  "up_rate": "${up_rate}",
  "rtt_delay_ms": ${rtt_delay:-0},
  "rtt_jitter_ms": ${rtt_jitter:-0},
  "down_loss_pct": ${down_loss:-0},
  "up_loss_pct": ${up_loss:-0},
  "reorder_pct": ${reorder:-0},
  "duplicate_pct": ${duplicate:-0},
  "wan_if": "${WAN_IF}",
  "lan_if": "${LAN_IF}",
  "gateway_ip": "${GATEWAY_IP}",
  "updated_at": "${ts}"
}
EOF
)"
    if [[ "${EUID}" -eq 0 ]]; then
        printf '%s\n' "$payload" > "$STATE_JSON_FILE" 2>/dev/null || true
        chmod 644 "$STATE_JSON_FILE" 2>/dev/null || true
    else
        printf '%s\n' "$payload" | sudo tee "$STATE_JSON_FILE" >/dev/null 2>&1 || true
        sudo chmod 644 "$STATE_JSON_FILE" 2>/dev/null || true
    fi
}

# 清空所有弱网规则
clear_rules() {
    run_tc qdisc del dev "$LAN_IF" root 2>/dev/null || true
    run_tc qdisc del dev "$WAN_IF" root 2>/dev/null || true
}

# 检查内核 netem 模块是否可用
check_tc_support() {
    if ! command -v tc >/dev/null 2>&1; then
        echo "[错误] 未找到 tc 命令，请安装 iproute2：sudo apt install -y iproute2"
        exit 1
    fi
}

# 计算单向值（将总 RTT 或总抖动折半，保留 1 位小数，纯 awk 零依赖）
half_ms() {
    local val="$1"
    val="${val%ms}"
    awk -v v="$val" 'BEGIN {
        h = v / 2.0;
        if (h == int(h)) printf "%dms", h;
        else printf "%.1fms", h;
    }'
}

# 给单张网卡挂载 HTB 限速 + Netem 延迟/丢包/乱序/重复
# 参数：$1=dev  $2=rate(可为0/none表示不限速)  $3=delay_ms(单向)  $4=jitter_ms(单向)
#       $5=loss_pct(单向%)  $6=reorder_pct(可选)  $7=duplicate_pct(可选)  $8=exempt_src_ip(可选，管理通道豁免IP)
apply_interface_rule() {
    local dev="$1"
    local rate="$2"
    local delay_val="$3"
    local jitter_val="$4"
    local loss_val="$5"
    local reorder_val="${6:-0}"
    local dup_val="${7:-0}"
    local exempt_ip="${8:-}"

    local delay_num="${delay_val%ms}"
    local jitter_num="${jitter_val%ms}"
    local loss_num="${loss_val%\%}"
    local reorder_num="${reorder_val%\%}"
    local dup_num="${dup_val%\%}"

    local netem_args=()

    if awk -v d="$delay_num" 'BEGIN { exit !(d > 0) }'; then
        if awk -v j="$jitter_num" 'BEGIN { exit !(j > 0) }'; then
            netem_args+=(delay "${delay_num}ms" "${jitter_num}ms")
            if [[ -f /usr/lib/tc/normal.dist ]]; then
                netem_args+=(distribution normal)
            fi
        else
            netem_args+=(delay "${delay_num}ms")
        fi
    fi

    if awk -v l="$loss_num" 'BEGIN { exit !(l > 0) }'; then
        netem_args+=(loss "${loss_num}%")
    fi

    # reorder 在 netem 中必须配合非零 delay 使用
    if awk -v r="$reorder_num" -v d="$delay_num" 'BEGIN { exit !(r > 0 && d > 0) }'; then
        netem_args+=(reorder "${reorder_num}%" 50%)
    fi

    if awk -v du="$dup_num" 'BEGIN { exit !(du > 0) }'; then
        netem_args+=(duplicate "${dup_num}%")
    fi

    netem_args+=(limit 1000)

    local use_rate=1
    if [[ -z "$rate" || "$rate" == "0" || "$rate" == "none" || "$rate" == "unlimited" ]]; then
        use_rate=0
    fi

    local has_netem=0
    if [[ "${#netem_args[@]}" -gt 2 ]]; then
        has_netem=1
    fi

    # 若既不限速也无任何 netem 规则，直接返回
    if [[ "$use_rate" -eq 0 && "$has_netem" -eq 0 ]]; then
        return 0
    fi

    # 当指定了管理通道豁免 IP (LAN_IF) 时，始终用 HTB 顶层分类器分离 1:20 (管理直通) 与 1:10 (业务弱网)
    if [[ -n "$exempt_ip" ]]; then
        local effective_rate="1000mbit"
        if [[ "$use_rate" -eq 1 ]]; then
            effective_rate="$rate"
        fi
        run_tc qdisc add dev "$dev" root handle 1: htb default 10
        run_tc class add dev "$dev" parent 1: classid 1:20 htb rate 1000mbit ceil 1000mbit
        run_tc class add dev "$dev" parent 1: classid 1:10 htb rate "$effective_rate" ceil "$effective_rate"
        if [[ "$has_netem" -eq 1 ]]; then
            run_tc qdisc add dev "$dev" parent 1:10 handle 10: netem "${netem_args[@]}"
        fi
        # 放行网关本机 IP 发往终端的响应（Web 控制台、DHCP、SSH 等不受弱网/100%丢包影响）
        if ! run_tc filter add dev "$dev" protocol ip parent 1:0 prio 1 u32 match ip src "${exempt_ip}/32" flowid 1:20 2>/dev/null; then
            echo "[警告] 内核未启用 cls_u32 过滤器，管理通道直通豁免未生效（弱网主规则仍正常生效）。" >&2
        fi
        return 0
    fi

    if [[ "$use_rate" -eq 1 ]]; then
        run_tc qdisc add dev "$dev" root handle 1: htb default 10
        run_tc class add dev "$dev" parent 1: classid 1:10 htb rate "$rate" ceil "$rate"
        if [[ "$has_netem" -eq 1 ]]; then
            run_tc qdisc add dev "$dev" parent 1:10 handle 10: netem "${netem_args[@]}"
        fi
    else
        run_tc qdisc add dev "$dev" root handle 10: netem "${netem_args[@]}"
    fi
}

# 应用完整双向弱网规则（传入“总往返 RTT 延迟/抖动”，内部自动折半分配到上下行）
# $1=下行限速 $2=上行限速 $3=总RTT延迟(ms) $4=总RTT抖动(ms) $5=下行丢包(%) $6=上行丢包(%) [$7=乱序%] [$8=重复%]
apply_weaknet_rtt() {
    local down_rate="$1"
    local up_rate="$2"
    local rtt_delay="$3"
    local rtt_jitter="$4"
    local down_loss="$5"
    local up_loss="$6"
    local reorder="${7:-0}"
    local duplicate="${8:-0}"

    local ow_delay ow_jitter
    ow_delay="$(half_ms "$rtt_delay")"
    ow_jitter="$(half_ms "$rtt_jitter")"

    clear_rules

    if ! apply_interface_rule "$LAN_IF" "$down_rate" "$ow_delay" "$ow_jitter" "$down_loss" "$reorder" "$duplicate" "$GATEWAY_IP"; then
        echo "[错误] 下行网卡 (${LAN_IF}) 规则加载失败！若提示缺少 netem/htb 模块，请执行："
        echo "       sudo apt install -y linux-modules-extra-\$(uname -r)"
        clear_rules
        return 1
    fi

    if ! apply_interface_rule "$WAN_IF" "$up_rate" "$ow_delay" "$ow_jitter" "$up_loss" "$reorder" "$duplicate" ""; then
        echo "[错误] 上行网卡 (${WAN_IF}) 规则加载失败！"
        clear_rules
        return 1
    fi
}

# 查看当前生效规则与接入终端
show_status() {
    echo "================================================"
    echo "  当前生效规则 (下行=${LAN_IF} / 上行=${WAN_IF})"
    echo "------------------------------------------------"
    echo "【下行网卡 (${LAN_IF}) qdisc】"
    run_tc qdisc show dev "$LAN_IF"
    run_tc class show dev "$LAN_IF" 2>/dev/null || true
    echo ""
    echo "【上行网卡 (${WAN_IF}) qdisc】"
    run_tc qdisc show dev "$WAN_IF"
    run_tc class show dev "$WAN_IF" 2>/dev/null || true
    echo "------------------------------------------------"
    echo "【当前在线/已分配设备 (ARP 邻居表)】"
    ip neigh show dev "$LAN_IF" 2>/dev/null | grep -v FAILED || echo "  暂无已连接设备"
    echo "================================================"
}

# 预设分发函数
apply_preset() {
    local preset="$1"
    case "$preset" in
        1)
            # 2G 极差网络：总 RTT 800ms±100ms（单向 400ms±50ms），单向丢包 5%（往返约 9.8%）
            apply_weaknet_rtt "100kbit" "50kbit" "800" "100" "5" "5" || return 1
            write_state_json "preset_1" "2G 极差网络" "100kbit" "50kbit" "800" "100" "5" "5" "0" "0"
            echo ">>> [已开启] 1 - 2G 极差网络 (下行 100kbit / 上行 50kbit / RTT 800ms±100ms / 单向丢包 5% ≈ 往返 9.8%)"
            ;;
        2)
            # 3G 弱网环境：总 RTT 300ms±50ms（单向 150ms±25ms），单向丢包 2.5%（往返约 4.9%）
            apply_weaknet_rtt "500kbit" "200kbit" "300" "50" "2.5" "2.5" || return 1
            write_state_json "preset_2" "3G 弱网环境" "500kbit" "200kbit" "300" "50" "2.5" "2.5" "0" "0"
            echo ">>> [已开启] 2 - 3G 弱网环境 (下行 500kbit / 上行 200kbit / RTT 300ms±50ms / 单向丢包 2.5% ≈ 往返 4.9%)"
            ;;
        3)
            # 4G 信号不佳：总 RTT 150ms±30ms（单向 75ms±15ms），单向丢包 1%（往返约 2.0%）
            apply_weaknet_rtt "2mbit" "1mbit" "150" "30" "1" "1" || return 1
            write_state_json "preset_3" "4G 信号不佳" "2mbit" "1mbit" "150" "30" "1" "1" "0" "0"
            echo ">>> [已开启] 3 - 4G 信号不佳 (下行 2mbit / 上行 1mbit / RTT 150ms±30ms / 单向丢包 1% ≈ 往返 2.0%)"
            ;;
        4)
            # 电梯/地铁抖动：总 RTT 500ms±200ms（单向 250ms±100ms），单向丢包 10%（往返约 19%）
            apply_weaknet_rtt "1mbit" "500kbit" "500" "200" "10" "10" || return 1
            write_state_json "preset_4" "电梯/地铁抖动" "1mbit" "500kbit" "500" "200" "10" "10" "0" "0"
            echo ">>> [已开启] 4 - 电梯/地铁剧烈抖动 (下行 1mbit / 上行 500kbit / RTT 500ms±200ms / 单向丢包 10% ≈ 往返 19%)"
            ;;
        5)
            # 纯高丢包测试：不限速，总 RTT 50ms，单向丢包 15%（往返约 27.8%）
            apply_weaknet_rtt "none" "none" "50" "0" "15" "15" || return 1
            write_state_json "preset_5" "纯高丢包测试" "none" "none" "50" "0" "15" "15" "0" "0"
            echo ">>> [已开启] 5 - 纯高丢包模式 (不限速 / RTT 50ms / 单向丢包 15% ≈ 往返 27.8%)"
            ;;
        6)
            # 乱序与重复包（音视频/弱网协议专项）
            apply_weaknet_rtt "2mbit" "1mbit" "200" "40" "2" "2" "25" "5" || return 1
            write_state_json "preset_6" "乱序与重复包" "2mbit" "1mbit" "200" "40" "2" "2" "25" "5"
            echo ">>> [已开启] 6 - 乱序与重复包模式 (2mbit/1mbit / RTT 200ms±40ms / 乱序 25% / 重复 5% / 单向丢包 2%)"
            ;;
        7)
            # 有 Wi-Fi 信号但完全断网（100% 丢包，假死网络模拟）
            apply_weaknet_rtt "none" "none" "0" "0" "100" "100" || return 1
            write_state_json "preset_7" "有信号无网假死" "none" "none" "0" "0" "100" "100" "0" "0"
            echo ">>> [已开启] 7 - 有信号无网模式 (100% 丢包，Wi-Fi 不断开，管理通道保持畅通)"
            ;;
        *)
            echo "[错误] 未知预设编号: ${preset}（有效范围 1-7）"
            return 1
            ;;
    esac
}

validate_rate() {
    local r="$1"
    [[ "$r" == "none" || "$r" == "0" || "$r" =~ ^[0-9]+(\.[0-9]+)?(bit|kbit|mbit|gbit|bps|kbps|mbps)$ ]]
}

validate_number() {
    local n="$1"
    [[ "$n" =~ ^[0-9]+(\.[0-9]+)?$ ]]
}

interactive_custom() {
    echo "--- 自定义弱网参数 (带宽填 0 或 none 表示不限速) ---"
    read -r -p "请输入下行带宽 (例如 500kbit / 2mbit / none): " c_down
    read -r -p "请输入上行带宽 (例如 200kbit / 1mbit / none): " c_up
    read -r -p "请输入总往返 RTT 延迟，单位 ms (纯数字，如 200): " c_rtt
    read -r -p "请输入总往返 RTT 抖动，单位 ms (纯数字，如 40): " c_jitter
    read -r -p "请输入下行单向丢包率 % (纯数字 0-100，如 5): " c_dloss
    read -r -p "请输入上行单向丢包率 % (纯数字 0-100，如 5): " c_uloss

    c_rtt="${c_rtt%ms}"
    c_jitter="${c_jitter%ms}"
    c_dloss="${c_dloss%\%}"
    c_uloss="${c_uloss%\%}"

    if ! validate_rate "$c_down" || ! validate_rate "$c_up"; then
        echo "[错误] 带宽格式无效，请使用如 500kbit、2mbit 或 none。"
        return 1
    fi
    if ! validate_number "$c_rtt" || ! validate_number "$c_jitter" || ! validate_number "$c_dloss" || ! validate_number "$c_uloss"; then
        echo "[错误] 延迟、抖动和丢包率必须为非负数字。"
        return 1
    fi

    apply_weaknet_rtt "$c_down" "$c_up" "$c_rtt" "$c_jitter" "$c_dloss" "$c_uloss" || return 1
    write_state_json "custom" "自定义弱网" "$c_down" "$c_up" "$c_rtt" "$c_jitter" "$c_dloss" "$c_uloss" "0" "0"
    echo ">>> [已开启] 自定义模式 (下行=${c_down}, 上行=${c_up}, RTT=${c_rtt}ms±${c_jitter}ms, 丢包 下行${c_dloss}%/上行${c_uloss}%)"
}

# ================= 主流程 =================
if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
    sed -n '2,18p' "$0"
    exit 0
fi

check_tc_support
detect_interfaces

# 非交互 CLI 模式支持
if [[ $# -gt 0 ]]; then
    case "$1" in
        --preset|-p)
            [[ $# -ge 2 ]] || { echo "用法: $0 --preset <1-7>"; exit 1; }
            apply_preset "$2"
            ;;
        --reset|-r)
            clear_rules
            write_state_json "normal" "正常网络" "none" "none" "0" "0" "0" "0" "0" "0"
            echo ">>> [已恢复] 所有弱网限制已清空，网络恢复正常！"
            ;;
        --status|-s)
            show_status
            ;;
        --custom|-c)
            if [[ $# -lt 7 ]]; then
                echo "用法: $0 --custom <下行带宽> <上行带宽> <总RTT_ms> <总抖动_ms> <下行丢包%> <上行丢包%> [乱序%] [重复%]"
                exit 1
            fi
            apply_weaknet_rtt "$2" "$3" "$4" "$5" "$6" "$7" "${8:-0}" "${9:-0}" || exit 1
            write_state_json "custom" "自定义弱网" "$2" "$3" "$4" "$5" "$6" "$7" "${8:-0}" "${9:-0}"
            echo ">>> [已开启] 自定义弱网模式"
            ;;
        *)
            echo "未知参数: $1（使用 --help 查看帮助）"
            exit 1
            ;;
    esac
    exit 0
fi

# 交互式数字菜单
while true; do
    echo ""
    echo "================================================================"
    echo "         局域网弱网环境控制台 v5 (HTB + Netem / RTT精准模式)      "
    echo "         外网口(上行): ${WAN_IF}  |  内网口(下行): ${LAN_IF}      "
    echo "================================================================"
    echo "  [1] 2G 极差网络     下行 100kbit / 上行 50kbit  / RTT 800ms±100ms / 单向丢包 5%  (往返约 9.8%)"
    echo "  [2] 3G 弱网环境     下行 500kbit / 上行 200kbit / RTT 300ms±50ms  / 单向丢包 2.5%(往返约 4.9%)"
    echo "  [3] 4G 信号不佳     下行 2mbit   / 上行 1mbit   / RTT 150ms±30ms  / 单向丢包 1%  (往返约 2.0%)"
    echo "  [4] 电梯/地铁抖动   下行 1mbit   / 上行 500kbit / RTT 500ms±200ms / 单向丢包 10% (往返约 19%)"
    echo "  [5] 纯高丢包测试    不限速                      / RTT 50ms        / 单向丢包 15% (往返约 27.8%)"
    echo "  [6] 乱序与重复包    下行 2mbit   / 上行 1mbit   / RTT 200ms±40ms  / 乱序 25% + 重复 5%"
    echo "  [7] 有信号无网假死  不限速                      / 100% 丢包 (保持 Wi-Fi 不断开)"
    echo "  [8] 自定义参数      手动输入上下行限速、总 RTT 延迟/抖动与上下行丢包率"
    echo "  [9] 查看当前状态    查看生效规则与当前接入设备列表"
    echo "  [0] 恢复正常网络    清空所有弱网限制"
    echo "  [q] 退出脚本"
    echo "================================================================"
    read -r -p "请输入选项并回车: " choice

    case "$choice" in
        1|2|3|4|5|6|7) apply_preset "$choice" ;;
        8) interactive_custom ;;
        9) show_status ;;
        0)
            clear_rules
            write_state_json "normal" "正常网络" "none" "none" "0" "0" "0" "0" "0" "0"
            echo ">>> [已恢复] 所有弱网限制已清空，网络恢复正常！"
            ;;
        q|Q)
            echo "退出控制台（当前已生效的弱网规则保持不变）。"
            exit 0
            ;;
        *)
            echo ">>> 输入无效，请重新输入！"
            ;;
    esac
done
