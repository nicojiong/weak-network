# 局域网整机弱网测试环境搭建与操作手册

## 一、 架构原理与网络拓扑

本方案通过在 VMware 虚拟机中搭建一台 **Linux（Ubuntu）弱网网关**，利用 Linux 内核级流量控制工具 `tc` + `netem` 对底层数据包进行精准拦截与模拟（支持 TCP/UDP/ICMP 全协议），再通过闲置物理路由器发射专属 Wi-Fi，供手机、平板、IoT 智能硬件等终端接入测试。

### 完整数据流向图

```text
[互联网] 
   │
   ▼ (无线 Wi-Fi)
[Windows 宿主机]  ──(隔离物理有线网卡，禁止宿主机抢路由)
   │
   ▼ (VMware NAT 模式: ens33)
[Ubuntu 弱网网关虚拟机]  ──(内核 IP 转发 + tc/netem 注入延迟/丢包/限速)
   │
   ▼ (VMware 桥接模式 VMnet0: ens37)
[宿主机物理有线网口] ══(网线直连)══► [TL-XDR3010 路由器 (纯 AP 模式)]
                                            │
                                            ▼ (发射 Wi-Fi: WeakNet_Test)
                                    [待测设备: 手机 / 平板 / 硬件]
```

---

## 二、 物理硬件准备与接线规范

1. **宿主机（Windows 电脑）**：通过 **无线网卡（WLAN）** 连接正常外网 Wi-Fi，确保宿主机本身可正常访问互联网。
2. **物理路由器（TP-LINK TL-XDR3010）**：
   * 拔掉路由器上连接上级光猫/交换机的所有网线。
   * 使用 **1 根网线**，一端插在宿主机的有线网口，另一端插在 TL-XDR3010 的任意网口（该型号支持 WAN/LAN 盲插）。

---

## 三、 详细搭建步骤

### 步骤 1：配置 TL-XDR3010 为纯无线 AP 模式

让路由器仅作为无线发射器，关闭其 DHCP 服务，将 IP 分配权统一交由 Ubuntu 虚拟机管理。

1. 手机连接路由器默认 Wi-Fi，浏览器访问 `tplogin.cn` 进入管理后台。
2. **设置无线网络**：进入 `路由设置 -> 无线设置`，将 Wi-Fi 名称设为 `WeakNet_Test` 并设置密码（建议 2.4G 与 5G 分开命名以便按需测试）。
3. **关闭 DHCP（关键）**：进入 `路由设置 -> DHCP服务器`，点击 **关闭** 并保存。
   > *注：TL-XDR3010 关闭 DHCP 后会自动将所有网口转为 LAN 口，成为纯 AP 模式。*

---

### 步骤 2：宿主机网卡隔离与 VMware 虚拟网络绑定

#### 2.1 隔离 Windows 有线网卡（防止宿主机抢路由导致断网）
1. 按 `Win + R` 输入 `ncpa.cpl` 回车，打开“网络连接”。
2. 找到连接路由器的有线网卡（如 `以太网` / `Realtek PCIe GbE Family Controller`，**切勿操作 `WLAN` 无线网卡**）。
3. 右键 `属性` → **取消勾选** `Internet 协议版本 4 (TCP/IPv4)` 和 `Internet 协议版本 6 (TCP/IPv6)` → 点击 `确定`。

#### 2.2 配置 VMware 虚拟网络编辑器
1. 打开 VMware，点击顶部菜单 `编辑 -> 虚拟网络编辑器` → 点击右下角 **更改设置**（获取管理员权限）。
2. 选中（或通过 `添加网络` 添加）**`VMnet0`**，将其设为 **桥接模式**。
3. 在 **已桥接至** 下拉框中，**手动选择连接路由器的有线网卡**（如 `Realtek PCIe GbE Family Controller`，切勿选“自动”或无线网卡）。
4. 点击 `应用` → `确定` 保存。

#### 2.3 配置 Ubuntu 虚拟机双网卡
右键 Ubuntu 虚拟机 → `设置`，配置两张网络适配器：
* **网络适配器 1（外网口）**：选择 **NAT 模式**。
* **网络适配器 2（弱网内网口）**：点击 `添加 -> 网络适配器`，选择 **桥接模式**（不勾选“复制物理网络连接状态”）。

---

### 步骤 3：Ubuntu 弱网网关一键部署脚本

1. 启动 Ubuntu 虚拟机，打开终端执行 `ip a` 确认双网卡名称：
   * 外网口（已有 `192.168.x.x` IP）：通常为 `ens33`
   * 内网口（无 IP，连接路由器）：通常为 `ens37`（若不同请替换下方脚本中的 `LAN_IF` 变量）
2. 将以下内容保存为 `setup_gateway.sh`：

```bash
#!/bin/bash
# ================= 配置参数 =================
WAN_IF="ens33"           # 外网网卡名 (NAT)
LAN_IF="ens37"           # 内网网卡名 (桥接物理路由器)
GATEWAY_IP="192.168.100.1/24"
# ===========================================

echo ">>> 1. 配置内网网关 IP..."
sudo ip addr flush dev $LAN_IF
sudo ip link set $LAN_IF up
sudo ip addr add $GATEWAY_IP dev $LAN_IF

echo ">>> 2. 开启内核转发与 NAT 伪装..."
sudo sysctl -w net.ipv4.ip_forward=1 > /dev/null
sudo iptables -t nat -F
sudo iptables -F FORWARD
sudo iptables -t nat -A POSTROUTING -o $WAN_IF -j MASQUERADE
sudo iptables -A FORWARD -i $LAN_IF -o $WAN_IF -j ACCEPT
sudo iptables -A FORWARD -i $WAN_IF -o $LAN_IF -m state --state RELATED,ESTABLISHED -j ACCEPT

echo ">>> 3. 检查并启动 DHCP 服务..."
if ! dpkg -l | grep -q isc-dhcp-server; then
    sudo apt update && sudo apt install -y isc-dhcp-server
fi

sudo sed -i "s/^INTERFACESv4=.*/INTERFACESv4="$LAN_IF"/" /etc/default/isc-dhcp-server

cat <<EOF | sudo tee /etc/dhcp/dhcpd.conf > /dev/null
default-lease-time 600;
max-lease-time 7200;
authoritative;

subnet 192.168.100.0 netmask 255.255.255.0 {
  range 192.168.100.10 192.168.100.100;
  option routers 192.168.100.1;
  option domain-name-servers 223.5.5.5, 8.8.8.8;
}
EOF

sudo systemctl restart isc-dhcp-server
echo ">>> 网关部署完成！DHCP 状态："
sudo systemctl isc-dhcp-server status --no-pager | grep "Active:"
```

3. 赋权并运行：
```bash
chmod +x setup_gateway.sh && ./setup_gateway.sh
```

> **重要提示（关机/重启后生效说明）**：
> `setup_gateway.sh` 配置的网关 IP（`192.168.100.1`）、内核 NAT 转发规则以及 `tc` 弱网限速规则均为**内存临时生效**，Ubuntu 虚拟机**关机或重启后会自动失效**。
> * **日常使用方式**：每次启动 Ubuntu 虚拟机准备进行弱网测试时，打开终端直接执行一次 `./setup_gateway.sh`（1 秒即可重新拉起全部网关与 DHCP 服务），然后再启动弱网控制脚本即可。

---

## 四、 数字菜单交互弱网切换脚本（`weaknet_menu.sh`）

为了免去每次手动敲 `tc` 命令的繁琐，将以下脚本保存为 `weaknet_menu.sh`，运行后只需输入对应数字即可一键切换典型弱网场景或恢复正常网络。

### 1. 脚本源码 (`weaknet_menu.sh`)

```bash
#!/bin/bash
# ============================================================
# 局域网弱网场景一键切换脚本 (基于 tc + netem + tbf)
# ============================================================

WAN_IF="ens33"   # 外网网卡 (控制上行)
LAN_IF="ens37"   # 内网网卡 (控制下行)

# 清空所有弱网规则
clear_rules() {
    sudo tc qdisc del dev $LAN_IF root 2>/dev/null
    sudo tc qdisc del dev $WAN_IF root 2>/dev/null
}

# 应用弱网规则: $1=下行限速 $2=上行限速 $3=延迟 $4=抖动 $5=丢包率
apply_weaknet() {
    local down_rate=$1
    local up_rate=$2
    local delay=$3
    local jitter=$4
    local loss=$5

    clear_rules

    # 设置下行规则 (作用于内网口 LAN_IF)
    sudo tc qdisc add dev $LAN_IF root handle 1: tbf rate $down_rate burst 32kbit latency 400ms
    sudo tc qdisc add dev $LAN_IF parent 1:1 handle 10: netem delay $delay $jitter loss $loss limit 1000

    # 设置上行规则 (作用于外网口 WAN_IF)
    sudo tc qdisc add dev $WAN_IF root handle 1: tbf rate $up_rate burst 32kbit latency 400ms
    sudo tc qdisc add dev $WAN_IF parent 1:1 handle 10: netem delay $delay $jitter loss $loss limit 1000
}

# 查看当前生效规则
show_status() {
    echo "------------------------------------------------"
    echo "【下行网卡 ($LAN_IF) 当前规则】"
    sudo tc qdisc show dev $LAN_IF
    echo "【上行网卡 ($WAN_IF) 当前规则】"
    sudo tc qdisc show dev $WAN_IF
    echo "------------------------------------------------"
}

while true; do
    echo ""
    echo "================================================"
    echo "          局域网弱网环境控制台 (WeakNet)          "
    echo "================================================"
    echo "  [1] 2G 极差网络   (下行 100kbps / 上行 50kbps / 延迟 800ms±100ms / 丢包 10%)"
    echo "  [2] 3G 弱网环境   (下行 500kbps / 上行 200kbps / 延迟 300ms±50ms  / 丢包 5%)"
    echo "  [3] 4G 信号不佳   (下行 2Mbps   / 上行 1Mbps   / 延迟 150ms±30ms  / 丢包 2%)"
    echo "  [4] 电梯/地铁抖动 (下行 1Mbps   / 上行 500kbps / 延迟 500ms±200ms / 丢包 20%)"
    echo "  [5] 纯高丢包测试  (不限速 / 延迟 50ms / 丢包 25%)"
    echo "  [6] 自定义参数    (手动输入限速、延迟与丢包率)"
    echo "  [7] 查看当前生效规则"
    echo "  [0] 恢复正常网络  (清空所有弱网限制)"
    echo "  [q] 退出脚本"
    echo "================================================"
    read -p "请输入选项数字并回车: " choice

    case $choice in
        1)
            apply_weaknet "100kbit" "50kbit" "800ms" "100ms" "10%"
            echo ">>> [已开启] 2G 极差网络模式"
            ;;
        2)
            apply_weaknet "500kbit" "200kbit" "300ms" "50ms" "5%"
            echo ">>> [已开启] 3G 弱网环境模式"
            ;;
        3)
            apply_weaknet "2mbit" "1mbit" "150ms" "30ms" "2%"
            echo ">>> [已开启] 4G 信号不佳模式"
            ;;
        4)
            apply_weaknet "1mbit" "500kbit" "500ms" "200ms" "20%"
            echo ">>> [已开启] 电梯/地铁高抖动丢包模式"
            ;;
        5)
            clear_rules
            sudo tc qdisc add dev $LAN_IF root netem delay 50ms loss 25% limit 1000
            sudo tc qdisc add dev $WAN_IF root netem delay 50ms loss 25% limit 1000
            echo ">>> [已开启] 纯高丢包模式 (25% 丢包)"
            ;;
        6)
            read -p "请输入下行带宽 (例如 500kbit 或 2mbit): " c_down
            read -p "请输入上行带宽 (例如 200kbit 或 1mbit): " c_up
            read -p "请输入单向延迟 (例如 200ms): " c_delay
            read -p "请输入延迟抖动 (例如 50ms): " c_jitter
            read -p "请输入丢包率   (例如 10%): " c_loss
            apply_weaknet "$c_down" "$c_up" "$c_delay" "$c_jitter" "$c_loss"
            echo ">>> [已开启] 自定义弱网模式"
            ;;
        7)
            show_status
            ;;
        0)
            clear_rules
            echo ">>> [已恢复] 所有弱网限制已清空，网络恢复正常！"
            ;;
        q|Q)
            echo "退出控制台。"
            exit 0
            ;;
        *)
            echo ">>> 输入无效，请重新输入！"
            ;;
    esac
done
```

### 2. 使用方法
```bash
chmod +x weaknet_menu.sh
./weaknet_menu.sh
```

---

## 五、 常用底层 `tc` 命令速查

如果需要进行更细粒度的单条命令调试，可参考以下指令：

| 测试场景 | 执行命令（以控制下行 `ens37` 为例） | 参数说明 |
| :--- | :--- | :--- |
| **高延迟 + 抖动** | `sudo tc qdisc add dev ens37 root netem delay 300ms 50ms` | 固定延迟 300ms，随机波动 ±50ms |
| **高丢包率** | `sudo tc qdisc add dev ens37 root netem loss 15%` | 随机丢弃 15% 的下行数据包 |
| **乱序与重复包** | `sudo tc qdisc add dev ens37 root netem delay 100ms reorder 25% 50% duplicate 5%` | 模拟极差网络下的包乱序与重传 |
| **弱网带宽限制** | `sudo tc qdisc add dev ens37 root handle 1: tbf rate 500kbit burst 32kbit latency 400ms` | 限制下行最大带宽为 500kbps（约 62KB/s） |
| **查看当前规则** | `sudo tc qdisc show dev ens37` | 查看内网口当前生效的队列规则 |
| **一键恢复正常** | `sudo tc qdisc del dev ens37 root && sudo tc qdisc del dev ens33 root` | 清空所有弱网限制，立刻恢复千兆网络 |

---

## 六、 注意事项与常见排错（FAQ）

1. **宿主机切勿连接测试 Wi-Fi**：
   * 宿主机电脑必须始终连接**外部正常 Wi-Fi**，严禁让宿主机无线网卡去连接 `WeakNet_Test`，否则会形成路由死循环导致电脑断网。
2. **宿主机开启 VPN 时的注意事项**：
   * **普通系统代理模式（如 Clash 系统代理）**：宿主机正常走代理，手机直连外网，互不干扰。
   * **TUN 模式 / 全局企业 VPN**：可能会接管虚拟网卡路由导致手机断网。若发生断网，请在 VPN 客户端中开启 **“允许局域网连接（Allow LAN）”**，或将 `192.168.0.0/16` 加入路由绕过列表。
3. **手机连上 `WeakNet_Test` 后无法上网**：
   * 检查手机 Wi-Fi 详情，确认获取到的 IP 为 `192.168.100.10 ~ 100`，网关为 `192.168.100.1`。
   * 若未获取到 IP，确认开机后是否已执行 `./setup_gateway.sh`，并通过 `sudo systemctl status isc-dhcp-server` 检查 DHCP 服务是否正常运行，同时确认 `VMnet0` 桥接的是有线网卡。

---

## 七、 测试完毕后一键还原环境步骤

当弱网测试结束，需要将电脑、虚拟机和路由器恢复到初始状态时，按以下 4 步执行即可：

### 1. 恢复 Windows 电脑有线网卡设置
1. 按 **`Win + R`** 输入 **`ncpa.cpl`** 回车，打开“网络连接”。
2. 找到之前取消勾选协议的有线网卡（**`以太网`** / `Realtek PCIe GbE Family Controller`），右键点击 **`属性`**。
3. 重新勾选 **`Internet 协议版本 4 (TCP/IPv4)`** 和 **`Internet 协议版本 6 (TCP/IPv6)`**，点击 **`确定`** 保存。
   > *注：如遇复杂网络异常，也可在 `Win + I` → `网络和 Internet` → `高级网络设置` 中点击 `网络重置` 并重启电脑。*

### 2. 还原 VMware 虚拟网络编辑器 & 虚拟机网卡
1. 打开 VMware，点击顶部菜单 **`编辑`** → **`虚拟网络编辑器`** → 点击右下角 **`更改设置`**。
2. 点击左下角的 **`还原默认设置(R)`**，等待还原完成并点击确定。
3. （可选）右键 **Ubuntu 虚拟机** → **`设置`**，选中后来添加的 **`网络适配器 2`**，点击下方 **`移除`**，恢复为单网卡（仅保留默认 NAT 模式）。

### 3. 恢复 TL-XDR3010 路由器
* **方式 A（快速重新开启 DHCP）**：手机连接 `WeakNet_Test`，浏览器访问 `tplogin.cn` 登录后台 → 进入 **`路由设置` → `DHCP服务器`** → 点击 **开启** 并保存即可（如需作为普通路由上网，插回上级交换机/光猫网线即可）。
* **方式 B（彻底恢复出厂）**：用卡针长按路由器背面 **`RESET` 小孔 5–8 秒**，指示灯快闪后松开，等待 1 分钟自动恢复为出厂初始状态。

### 4. （可选）停用 Ubuntu 虚拟机中的 DHCP 服务
若不再使用网关功能，可在 Ubuntu 终端执行以下命令停止 DHCP 开机自启，避免占用系统资源：
```bash
sudo systemctl stop isc-dhcp-server && sudo systemctl disable isc-dhcp-server
```
