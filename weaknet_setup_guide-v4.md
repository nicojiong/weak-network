# 局域网整机弱网测试环境搭建与操作手册（v4）

> **v4 版本更新说明（对比 v3）**：
> 1. **修复关键脚本 Bug**：修正 `systemctl status isc-dhcp-server` 参数顺序错误；修正 `sed` 写入 `/etc/default/isc-dhcp-server` 时引号未转义及无法匹配注释行 `#INTERFACESv4=` 的问题。
> 2. **脚本独立化与自动探测**：将网关部署脚本 [setup_gateway.sh](./scripts/setup_gateway.sh) 与弱网控制脚本 [weaknet_menu.sh](./scripts/weaknet_menu.sh) 抽离为独立可执行文件，支持自动识别外网/内网双网卡，不再需要每次手动修改网卡名。
> 3. **解决双向叠加导致 RTT 翻倍问题**：弱网脚本改为按 **目标往返延迟（RTT）** 建模并自动折半分配到上行/下行，同时标明单向丢包与等效往返丢包率，确保实测 `ping` 指标与预设一致。
> 4. **限速队列升级为 `HTB + Netem`**：替代固定 `burst 32kbit` 的 `tbf`，避免高带宽场景下吞吐不达标，同时新增 **乱序/重复包**、**有信号无网（100% 丢包假死）**、**在线设备查看** 以及 **非交互 CLI 参数模式**（便于自动化测试及后续接入 Web 控制台）。
> 5. **加固实操易踩坑点**：增加 `NetworkManager` 防重置保护、兼容 `UFW` 的幂等 `iptables` 转发规则、配置路由器管理 IP 为 `192.168.100.2`（解决关闭 DHCP 后无法访问后台还原的问题），并补充 `VMware Bridge Protocol` 检查项。

---

## 项目文件结构

```text
weak network/
├── weaknet_setup_guide-v4.md   # 本手册（最新 v4 版）
├── weaknet_setup_guide-v3.md   # 历史版本存档
└── scripts/
    ├── setup_gateway.sh        # Ubuntu 弱网网关一键部署脚本（自动识别网卡 + 防 NM 干扰 + DHCP/NAT）
    └── weaknet_menu.sh         # 弱网场景交互控制台 & CLI 脚本（HTB + Netem + RTT 精准换算）
```

---

## 一、 架构原理与网络拓扑

本方案通过在 VMware 虚拟机中搭建一台 **Linux（Ubuntu）弱网网关**，利用 Linux 内核级流量控制工具 `tc`（`HTB` + `Netem`）对底层数据包进行精准拦截与模拟（支持 TCP/UDP/ICMP 全协议），再通过闲置物理路由器发射专属 Wi-Fi，供手机、平板、IoT 智能硬件等终端接入测试。

### 完整数据流向图

```text
[互联网]
   │
   ▼ (无线 Wi-Fi)
[Windows 宿主机]  ──(隔离物理有线网卡 IPv4/IPv6，保留 VMware Bridge Protocol)
   │
   ▼ (VMware NAT 模式: 外网口 WAN_IF，如 ens33)
[Ubuntu 弱网网关虚拟机]  ──(内核 IP 转发 + DHCP + HTB/Netem 注入延迟/抖动/丢包/限速)
   │                        网段: 192.168.100.0/24，网关: 192.168.100.1
   ▼ (VMware 桥接模式 VMnet0: 内网口 LAN_IF，如 ens37)
[宿主机物理有线网口] ══(网线直连)══► [TL-XDR3010 路由器 (纯 AP 模式，管理 IP: 192.168.100.2)]
                                            │
                                            ▼ (发射 Wi-Fi: WeakNet_Test)
                                    [待测设备: 手机 / 平板 / 硬件 (IP: 192.168.100.10~100)]
```

---

## 二、 物理硬件准备与接线规范

1. **宿主机（Windows 电脑）**：通过 **无线网卡（WLAN）** 连接正常外网 Wi-Fi，确保宿主机本身可正常访问互联网。
2. **物理路由器（TP-LINK TL-XDR3010）**：
   * 拔掉路由器上连接上级光猫/交换机的所有网线。
   * 使用 **1 根网线**，一端插在宿主机的有线网口，另一端插在 TL-XDR3010 的任意网口（该型号支持 WAN/LAN 盲插）。

---

## 三、 详细搭建步骤

### 步骤 1：配置 TL-XDR3010 为纯无线 AP 模式（含固定管理 IP）

让路由器仅作为无线发射器，并将 IP 分配权统一交由 Ubuntu 虚拟机管理。

1. 手机连接路由器默认 Wi-Fi，浏览器访问 `tplogin.cn` 进入管理后台。
2. **设置无线网络**：进入 `路由设置 -> 无线设置`，将 Wi-Fi 名称设为 `WeakNet_Test` 并设置密码（建议 2.4G 与 5G 分开命名以便按需测试）。
3. **修改路由器 LAN 口管理 IP（重要新增）**：
   * 进入 `路由设置 -> LAN口设置`，将 LAN 口 IP 模式改为 **手动**，IP 地址改为 **`192.168.100.2`**，子网掩码 `255.255.255.0`，保存并等待重启生效。
   * *原因*：网关使用 `.1`，DHCP 地址池使用 `.10~.100`，预留 `.2` 给路由器后，即便关闭 DHCP，后续连接 `WeakNet_Test` 时仍可直接通过 `http://192.168.100.2` 打开后台，避免“关掉 DHCP 后进不去后台还原”的问题。
4. **关闭 DHCP（关键）**：
   * 重新连上 `WeakNet_Test` 后访问 `http://192.168.100.2`，进入 `路由设置 -> DHCP服务器`，点击 **关闭** 并保存。
   * *注：TL-XDR3010 关闭 DHCP 后会自动将所有网口转为 LAN 口，成为纯 AP 模式。*

---

### 步骤 2：宿主机网卡隔离与 VMware 虚拟网络绑定

#### 2.1 隔离 Windows 有线网卡（防止宿主机抢路由导致断网）
1. 按 `Win + R` 输入 `ncpa.cpl` 回车，打开“网络连接”。
2. 找到连接路由器的有线网卡（如 `以太网` / `Realtek PCIe GbE Family Controller`，**切勿操作 `WLAN` 无线网卡**）。
3. 右键 `属性`：
   * **取消勾选** `Internet 协议版本 4 (TCP/IPv4)` 和 `Internet 协议版本 6 (TCP/IPv6)`；
   * **确认保持勾选** **`VMware Bridge Protocol`**（若未勾选，桥接数据包无法转发到物理网口）；
   * 点击 `确定` 保存。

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

### 步骤 3：部署 Ubuntu 弱网网关（使用独立脚本 `setup_gateway.sh`）

本仓库已提供可直接部署的独立脚本 [scripts/setup_gateway.sh](./scripts/setup_gateway.sh) 与 [scripts/weaknet_menu.sh](./scripts/weaknet_menu.sh)（均已采用 Linux `LF` 换行格式）。

1. 将 `scripts/` 目录复制到 Ubuntu 虚拟机（如通过 `scp`、VMware 共享文件夹或拖拽至 `~/weaknet/`）：
   ```bash
   chmod +x ~/weaknet/setup_gateway.sh ~/weaknet/weaknet_menu.sh
   ```
   > *若曾经过 Windows 记事本等工具重新保存，建议先执行 `sed -i 's/\r$//' ~/weaknet/*.sh` 去除潜在的 `\r` 换行符。*

2. 一键执行网关部署脚本（默认自动探测双网卡并自动提权）：
   ```bash
   cd ~/weaknet
   ./setup_gateway.sh
   ```
   * 若你的虚拟机存在多张额外网卡导致自动识别提示歧义，可手动指定网卡名：
     ```bash
     ./setup_gateway.sh -w ens33 -l ens37
     # 或通过环境变量：
     WAN_IF=ens33 LAN_IF=ens37 ./setup_gateway.sh
     ```

3. **脚本自动完成的工作**：
   * 自动识别外网 NAT 网卡（`WAN_IF`）和内网桥接网卡（`LAN_IF`）；
   * 自动将 `LAN_IF` 设为 `NetworkManager unmanaged`（若启用了 NM），防止桌面版 Ubuntu 定时重置静态 IP；
   * 配置内网网关 IP 为 `192.168.100.1/24`；
   * 开启内核 `ip_forward=1`，以**幂等方式**在 `FORWARD` 链首放行转发（兼容已开启的 `UFW` 防火墙，且不会清空 Docker 等其他服务规则）；
   * 自动安装并校验配置 `isc-dhcp-server`，分配 `192.168.100.10 ~ 192.168.100.100` 地址池；
   * 将当前网卡映射写入 `/run/weaknet_env`，供 `weaknet_menu.sh` 与后续 Web 控制台自动读取。

> **重启后生效说明**：
> 网卡临时 IP、`iptables` 转发规则、`/run/weaknet_env` 以及 `tc` 弱网规则均为**运行态生效**，Ubuntu 重启后会自动清空。
> 每次开机准备测试时，执行一次 `./setup_gateway.sh`（1 秒拉起全部服务），再运行 `./weaknet_menu.sh` 即可。

---

## 四、 弱网场景控制（使用独立脚本 `weaknet_menu.sh`）

### 1. 交互式数字菜单模式

```bash
cd ~/weaknet
./weaknet_menu.sh
```

脚本会自动读取 `/run/weaknet_env` 中的双网卡配置，并展示如下场景预设：

| 选项 | 场景名称 | 下行 / 上行带宽 | 目标总 RTT（往返延迟） | 单向实际配置 | 单向丢包（等效往返丢包） |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `[1]` | **2G 极差网络** | `100kbit` / `50kbit` | `800ms ± 100ms` | `400ms ± 50ms` | `5%`（约 `9.8%`） |
| `[2]` | **3G 弱网环境** | `500kbit` / `200kbit` | `300ms ± 50ms` | `150ms ± 25ms` | `2.5%`（约 `4.9%`） |
| `[3]` | **4G 信号不佳** | `2mbit` / `1mbit` | `150ms ± 30ms` | `75ms ± 15ms` | `1%`（约 `2.0%`） |
| `[4]` | **电梯/地铁抖动** | `1mbit` / `500kbit` | `500ms ± 200ms` | `250ms ± 100ms` | `10%`（约 `19.0%`） |
| `[5]` | **纯高丢包测试** | 不限速 | `50ms` | `25ms` | `15%`（约 `27.8%`） |
| `[6]` | **乱序与重复包** | `2mbit` / `1mbit` | `200ms ± 40ms` | `100ms ± 20ms` + 乱序 `25%` + 重复 `5%` | `2%`（约 `4.0%`） |
| `[7]` | **有信号无网假死** | 不限速 | `0ms` | `100%` 丢包（保持 Wi-Fi 不断开） | `100%` |
| `[8]` | **自定义参数** | 手动输入（填 `none` 不限速） | 自动折半分配 | 按输入计算 | 上下行独立设置 |
| `[9]` | **查看当前状态** | 查看双网卡生效规则 + 当前接入终端列表（ARP 邻居表） | — | — | — |
| `[0]` | **恢复正常网络** | 清空上下行所有 `tc` 队列规则 | — | — | — |

> **为什么需要 RTT 折半与丢包换算？**
> 一个完整请求会依次经过 `WAN_IF`（上行）和 `LAN_IF`（下行）两次 `netem` 队列：
> * 实际往返延迟：`RTT = 单向上行延迟 + 单向下行延迟`；
> * 实际往返丢包率：`P_rtt = 1 - (1 - P_up) × (1 - P_down)`（例如单向各 10% 时，往返综合丢包率为 19%）。
> v4 脚本统一以 **测试人员实际用 `ping` 观测到的 RTT** 为基准自动对半拆分，且在存在 `/usr/lib/tc/normal.dist` 时自动启用 **正态分布抖动（`distribution normal`）**，更贴近真实移动网络。

### 2. 非交互 CLI 参数模式（自动化测试 / 脚本集成）

`weaknet_menu.sh` 同时支持命令行一键调用（无需进入交互菜单），方便 CI/自动化脚本或后续 Web 控制台直接驱动：

```bash
./weaknet_menu.sh --preset 2                           # 切换至预设 2（3G 弱网）
./weaknet_menu.sh --preset 7                           # 切换至有信号无网（假死模式）
./weaknet_menu.sh --custom 1mbit 500kbit 200 40 5 5    # 自定义: 下行1M/上行500K/RTT 200±40ms/单向丢包5%
./weaknet_menu.sh --status                             # 查看当前生效规则与在线设备
./weaknet_menu.sh --reset                              # 一键恢复正常网络
```

---

## 五、 常用底层 `tc` 命令速查

如需手动调试单条规则，可参考以下指令（以控制下行 `ens37` 为例）：

| 测试场景 | 执行命令 | 参数说明 |
| :--- | :--- | :--- |
| **HTB 精准限速** | `sudo tc qdisc add dev ens37 root handle 1: htb default 10 && sudo tc class add dev ens37 parent 1: classid 1:10 htb rate 2mbit ceil 2mbit` | 精准限制下行最大带宽为 2Mbps，无 `tbf` 低 `burst` 卡顿问题 |
| **高延迟 + 正态抖动** | `sudo tc qdisc add dev ens37 root netem delay 150ms 25ms distribution normal` | 单向延迟 150ms，正态抖动 ±25ms |
| **高丢包率** | `sudo tc qdisc add dev ens37 root netem loss 15%` | 随机丢弃 15% 的下行数据包 |
| **乱序与重复包** | `sudo tc qdisc add dev ens37 root netem delay 100ms reorder 25% 50% duplicate 5%` | 模拟极差网络下的包乱序与重传（`reorder` 需配合 `delay`） |
| **有信号无网（假死）** | `sudo tc qdisc add dev ens37 root netem loss 100%` | 不断开 Wi-Fi 连接，但 100% 丢弃业务数据包 |
| **查看当前规则** | `sudo tc qdisc show dev ens37` | 查看内网口当前生效的队列规则 |
| **一键恢复正常** | `sudo tc qdisc del dev ens37 root; sudo tc qdisc del dev ens33 root` | 清空所有弱网限制，立刻恢复千兆网络 |

---

## 六、 注意事项与常见排错（FAQ）

1. **宿主机切勿连接测试 Wi-Fi**：
   * 宿主机电脑必须始终连接**外部正常 Wi-Fi**，严禁让宿主机无线网卡去连接 `WeakNet_Test`，否则会形成路由死循环导致电脑断网。
2. **宿主机开启 VPN 时的注意事项**：
   * **普通系统代理模式（如 Clash 系统代理）**：宿主机正常走代理，手机直连外网，互不干扰。
   * **TUN 模式 / 全局企业 VPN**：可能接管虚拟网卡路由导致手机断网。请在 VPN 客户端中开启 **“允许局域网连接（Allow LAN）”**，或将 `192.168.0.0/16` 加入路由绕过列表。
3. **手机连上 `WeakNet_Test` 后获取不到 IP 或无法上网**：
   * 检查手机 Wi-Fi 详情，确认获取到的 IP 在 `192.168.100.10 ~ 100`，网关为 `192.168.100.1`。
   * 若未获取到 IP：确认是否已运行 `./setup_gateway.sh`，执行 `sudo systemctl status isc-dhcp-server` 检查服务状态，确认 Windows 有线网卡已勾选 **`VMware Bridge Protocol`** 且 `VMnet0` 桥接至正确的有线网卡。
   * 若拿到了 IP 但无法访问外网：在 Ubuntu 中检查 `ip a show <LAN_IF>` 确认 `192.168.100.1/24` 未被 NetworkManager 清除；若开启了 `ufw`，执行 `sudo ufw route allow in on <LAN_IF> out on <WAN_IF>`。
4. **运行 `weaknet_menu.sh` 时提示 `RTNETLINK answers: No such file or directory` 或缺少 `netem`**：
   * 极少数精简版 Ubuntu 镜像默认未安装扩展内核网络调度模块，执行以下命令安装后重试：
     ```bash
     sudo apt update && sudo apt install -y linux-modules-extra-$(uname -r)
     ```
5. **Windows 拷贝脚本到 Ubuntu 报错 `/usr/bin/env: 'bash\r': No such file or directory`**：
   * 这是 Windows `CRLF` 换行符导致，在 Ubuntu 终端执行 `sed -i 's/\r$//' *.sh` 转换即可。

---

## 七、 测试完毕后一键还原环境步骤

当弱网测试结束，需要将电脑、虚拟机和路由器恢复到初始状态时，按以下 4 步执行：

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
* **方式 A（快速重新开启 DHCP，推荐）**：
  手机连接 `WeakNet_Test`，浏览器直接访问 **`http://192.168.100.2`** 登录后台 → 进入 **`路由设置` → `DHCP服务器`** → 点击 **开启** 并保存（如需恢复默认网段，可在 `LAN口设置` 改回自动或 `192.168.1.1`），最后插回上级交换机/光猫网线即可。
* **方式 B（彻底恢复出厂）**：
  用卡针长按路由器背面 **`RESET` 小孔 5–8 秒**，指示灯快闪后松开，等待 1 分钟自动恢复为出厂初始状态。

### 4. （可选）停用 Ubuntu 虚拟机中的 DHCP 服务
若不再使用网关功能，可在 Ubuntu 终端执行以下命令清空规则并停用 DHCP 开机自启：
```bash
./weaknet_menu.sh --reset
sudo systemctl stop isc-dhcp-server && sudo systemctl disable isc-dhcp-server
```
