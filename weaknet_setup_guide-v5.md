# 局域网整机弱网测试环境搭建与操作手册（v5）

> **v5 版本更新说明（对比 v4）**：
> 1. **新增零依赖单文件轻量 Web 控制台**（[scripts/weaknet_web.py](./scripts/weaknet_web.py)）：纯 Python 3 标准库实现，**无需 `pip install`、断网也能一键启停**；手机连上 `WeakNet_Test` 后打开 **`http://192.168.100.1:8080`** 即可在移动端自适应页面点选 7 大弱网场景、自定义参数（实时预览 `KB/s` 换算、单向延迟与等效往返丢包率）、查看接入设备与底层 `tc` 规则。
> 2. **新增网关管理通道 HTB 直通豁免（防失联）**：[scripts/weaknet_menu.sh](./scripts/weaknet_menu.sh) 在下行内网口 `LAN_IF` 上自动为网关本机 IP（`192.168.100.1`）开辟 `1:20` 高优先级直通类。即使切换到 **`[7] 有信号无网假死（100% 丢包）`** 或 `2G` 极差网络，手机访问 Web 控制台与 DHCP 续租依然毫秒级畅通，随时可一键恢复正常网络。
> 3. **按需启停、不测不留后台**：[scripts/setup_gateway.sh](./scripts/setup_gateway.sh) 默认**禁用 `isc-dhcp-server` 开机自启**（仅本次按需启动）并支持 `--web` 一条命令同时拉起网关与 Web 控制台；新增一键关闭脚本 [scripts/stop_gateway.sh](./scripts/stop_gateway.sh)，测试完毕执行一条命令即可干净关闭 Web 控制台、清空 `tc` 规则、停止 DHCP、撤回 NAT/转发规则并清理临时 IP。
> 4. **终端菜单与 Web 控制台双向状态同步**：双方共享 `/run/weaknet_state.json`，且 Web 控制台支持直接解析底层 `tc` 真实输出兜底。

---

## 项目文件结构

```text
weak network/
├── README.md                   # 项目概览与快速开始
├── .gitattributes              # 锁定脚本/文档为 LF 换行
├── .gitignore                  # 忽略 Python 缓存等临时文件
├── weaknet_setup_guide-v5.md   # 本手册（最新 v5 版，含轻量 Web 控制台与一键启停）
├── weaknet_setup_guide-v4.md   # 历史版本存档（独立脚本 + 指标详解）
├── weaknet_setup_guide-v3.md   # 历史版本存档
└── scripts/
    ├── setup_gateway.sh        # 一键启动弱网网关（支持 --web 直接拉起控制台；DHCP 默认不开机自启）
    ├── stop_gateway.sh         # 一键干净关闭弱网网关与 Web 控制台（不测时收尾专用）
    ├── weaknet_menu.sh         # 弱网场景控制台 & CLI 底层驱动（HTB + Netem + 管理通道豁免）
    └── weaknet_web.py          # 零依赖单文件轻量 Web 控制台（Python 3 标准库，手机自适应）
```

---

## 一、 架构原理与网络拓扑

本方案通过在 VMware 虚拟机中搭建一台 **Linux（Ubuntu）弱网网关**，利用 Linux 内核级流量控制工具 `tc`（`HTB` + `Netem`）对底层数据包进行精准拦截与模拟（支持 TCP/UDP/ICMP 全协议），再通过闲置物理路由器发射专属 Wi-Fi，供手机、平板、IoT 智能硬件等终端接入测试；测试人员可直接用手机浏览器访问网关上的轻量 Web 控制台实时切换弱网场景。

### 完整数据流向图

```text
[互联网]
   │
   ▼ (无线 Wi-Fi)
[Windows 宿主机]  ──(隔离物理有线网卡 IPv4/IPv6，保留 VMware Bridge Protocol)
   │
   ▼ (VMware NAT 模式: 外网口 WAN_IF，如 ens33)
[Ubuntu 弱网网关虚拟机]  ──(内核 IP 转发 + DHCP + HTB/Netem + Web 控制台 :8080)
   │                        网段: 192.168.100.0/24，网关: 192.168.100.1
   │                        HTB 1:20 管理直通 (192.168.100.1 -> 手机，永不丢包)
   │                        HTB 1:10 业务弱网 (外网 -> 手机，精准限速/延迟/丢包)
   ▼ (VMware 桥接模式 VMnet0: 内网口 LAN_IF，如 ens37)
[宿主机物理有线网口] ══(网线直连)══► [TL-XDR3010 路由器 (纯 AP 模式)]
                                            │
                                            ▼ (发射 Wi-Fi: WeakNet_Test)
                                    [待测设备: 手机 / 平板 / 硬件 (IP: 192.168.100.10~100)]
                                    └─ 浏览器访问 http://192.168.100.1:8080 控制弱网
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

让路由器仅作为无线发射器，并将 IP 分配权统一交由 Ubuntu 虚拟机管理（**保持路由器 LAN 口为默认设置即可，无需手动修改 LAN 口 IP**）。

1. 手机连接路由器默认 Wi-Fi，浏览器访问 `tplogin.cn` 进入管理后台。
2. **设置无线网络**：进入 `路由设置 -> 无线设置`，将 Wi-Fi 名称设为 `WeakNet_Test` 并设置密码（建议 2.4G 与 5G 分开命名以便按需测试）。
3. **关闭 DHCP（关键）**：进入 `路由设置 -> DHCP服务器`，点击 **关闭** 并保存。
   * *注 1：TL-XDR3010 关闭 DHCP 后会自动将所有网口转为 LAN 口，成为纯 AP 模式。*
   * *注 2：实测 TL-XDR3010 不建议手动修改 LAN 口 IP（如改 `192.168.100.2`），关闭 DHCP 后容易受路由器自动识别/防冲突机制影响导致静态管理 IP 无法访问，保持默认即可。*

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

### 步骤 3：部署 Ubuntu 弱网网关（`setup_gateway.sh`）

1. 在 Ubuntu 虚拟机中拉取本仓库（或直接复制 `scripts/` 目录）：
   ```bash
   git clone https://github.com/nicojiong/weak-network.git
   cd weak-network/scripts
   chmod +x setup_gateway.sh stop_gateway.sh weaknet_menu.sh weaknet_web.py
   ```
   > *若曾经过 Windows 记事本等工具重新保存，可执行 `sed -i 's/\r$//' *.sh *.py` 去除潜在的 `\r` 换行符。*

2. **日常“测时开启、不测关闭”极简用法**：
   * **开始测试（一条命令启动网关 + Web 控制台）**：
     ```bash
     ./setup_gateway.sh --web
     ```
     * 如果只需要启动网关（不用 Web 控制台），直接运行 `./setup_gateway.sh`；若有多张额外网卡可手动指定 `./setup_gateway.sh -w ens33 -l ens37 --web`。
   * **结束测试（一条命令干净关闭）**：
     按 `Ctrl + C` 停止 Web 控制台后，执行：
     ```bash
     ./stop_gateway.sh
     ```
     它会自动清空 `tc` 规则、停掉 DHCP 并禁用开机自启、撤回 `iptables` NAT/转发规则、关闭内核 `ip_forward` 并清空内网口临时 IP。

3. **部署脚本自动完成的工作**：
   * 自动识别外网 NAT 网卡（`WAN_IF`）和内网桥接网卡（`LAN_IF`）；
   * 自动将 `LAN_IF` 设为 `NetworkManager unmanaged`（若启用了 NM），防止桌面版 Ubuntu 定时重置静态 IP；
   * 配置内网网关 IP 为 `192.168.100.1/24`；
   * 开启内核 `ip_forward=1`，以**幂等方式**在 `FORWARD` 链首放行转发（兼容已开启的 `UFW` 防火墙，且不会清空 Docker 等其他服务规则）；
   * 自动安装并校验配置 `isc-dhcp-server`（分配 `192.168.100.10 ~ 192.168.100.100`），并**自动禁用其开机自启**，确保仅在本次运行期间生效；
   * 将当前网卡映射写入 `/run/weaknet_env`，供 `weaknet_menu.sh`、`weaknet_web.py` 与 `stop_gateway.sh` 自动读取。

> **按需启停说明**：
> 网卡临时 IP、`iptables` 转发规则、`tc` 弱网规则、Web 控制台以及 `isc-dhcp-server` 均为**按需本次有效**（DHCP 已禁用开机自启）。
> 即使直接关机 Ubuntu，下次开机也不会在后台偷偷跑任何弱网或 DHCP 服务；若不关机只想结束测试，执行一次 `./stop_gateway.sh` 即可立即彻底关闭。

---

## 四、 轻量 Web 控制台（推荐日常使用）

[scripts/weaknet_web.py](./scripts/weaknet_web.py) 基于 Ubuntu 自带的 **Python 3 标准库**编写，**零第三方依赖、无需 `pip install`、断网环境也可直接启动**，前端页面完全内联无任何外部 CDN 依赖。

### 1. 一键启动 Web 控制台

```bash
cd ~/weak-network/scripts
sudo python3 weaknet_web.py
```

启动后终端会输出访问地址，手机/平板连上 **`WeakNet_Test`** Wi-Fi，打开浏览器访问：

> **`http://192.168.100.1:8080`**

### 2. 常用启动选项

| 使用场景 | 启动命令 | 说明 |
| :--- | :--- | :--- |
| **默认启动** | `sudo python3 weaknet_web.py` | 监听 `0.0.0.0:8080`，局域网内免密直连 |
| **自定义端口** | `sudo python3 weaknet_web.py --port 9000` | 若 8080 端口被占用时更换端口 |
| **开启口令保护** | `sudo python3 weaknet_web.py --token 123456` | 多人共享测试 Wi-Fi 时防止误操作，首次打开页面输入口令即可 |
| **后台常驻运行** | `sudo nohup python3 weaknet_web.py > /tmp/weaknet_web.log 2>&1 &` | 关闭 SSH 终端后仍保持 Web 服务运行；停止可用 `sudo pkill -f weaknet_web.py` |
| **无环境演示/预览** | `python3 weaknet_web.py --mock --port 8080` | 不调用系统 `tc`，可在任意电脑（含 Windows/macOS）预览界面与联调 |

### 3. Web 控制台核心功能一览

* **顶部状态横幅 & 一键复位**：实时显示当前网络状态（正常绿 / 弱网橙 / 断网红）、生效参数及 `KB/s` 换算，右上角常驻**「一键恢复正常」**大按钮。
* **快捷场景 Tab**：点击即可一键切换 7 大预设弱网，当前激活卡片高亮展示，支持多人打开页面每 8 秒自动同步状态。
* **自定义参数 Tab**：支持分别设置上下行带宽（`kbit` / `mbit` / 不限速）、总 RTT 延迟、抖动、上下行丢包率、乱序与重复包，输入时**实时自动计算并展示 `KB/s` 下载上限、单向实际写入延迟与等效往返丢包率**；点击「填入当前值」可在现有预设基础上快速微调。
* **设备与诊断 Tab**：合并读取 ARP 邻居表与 `dhcpd.leases` 租约文件，列出当前连上 `WeakNet_Test` 的所有终端（含设备主机名、IP、MAC、在线状态，并自动高亮标记**「当前手机」**），下方可直接展开查看实时 `tc qdisc/class` 原始规则。

> **为什么开启「100% 丢包假死」后手机还能打开 Web 控制台？**
> v5 版本的 `weaknet_menu.sh` 在下行口 `LAN_IF` 上通过 `HTB + u32 filter` 为源 IP `192.168.100.1` 开辟了独立直通类 `1:20`。手机访问外网服务器的业务流量全部命中 `1:10`（100% 丢包或限速），而手机访问网关 `http://192.168.100.1:8080` 及 DHCP 续租的回包命中 `1:20` 零丢包直通，因此无论切多恶劣的弱网，手机随时可以一键点「恢复正常网络」。

---

## 五、 终端弱网控制与核心指标详解（`weaknet_menu.sh`）

除了 Web 控制台，你依然可以随时在 Ubuntu 终端使用交互式菜单或 CLI 参数（与 Web 控制台实时同步状态）。

### 1. 交互式数字菜单模式

```bash
cd ~/weak-network/scripts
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

### 2. 表头术语与弱网核心指标通俗说明

为了方便测试和开发同学一眼读懂上表每个参数对手机/硬件的实际影响，这里以 **`[2] 3G 弱网环境`**（`500kbit / 200kbit`、`RTT 300ms ± 50ms`、单向 `150ms ± 25ms`、单向丢包 `2.5%`）为例逐项拆解：

1. **选项 & 场景名称**：
   * **选项（`[1]`~`[7]`）**：运行 `./weaknet_menu.sh` 后在终端中输入的数字快捷键（与 Web 控制台卡片编号一一对应）。
   * **场景名称**：面向典型弱网体验打包的预设模板（如 2G/3G、电梯地铁高抖动、音视频乱序重复包、以及有 Wi-Fi 信号但完全无网的“假死”场景）。

2. **下行 / 上行带宽（决定传输速率上限，类比“车道宽窄”）**：
   * **下行（Download）**：数据从 **外网 → 待测设备**（刷网页、看视频、加载图片、下载安装包），由内网口 `LAN_IF` 控制。
   * **上行（Upload）**：数据从 **待测设备 → 外网**（发语音/图片、上传日志、视频通话传出画面），由外网口 `WAN_IF` 控制。
   * **单位换算（除以 8）**：`tc` 配置使用的是 **`kbit` / `mbit`（比特每秒，bps）**，而手机测速/下载常见的是 **`KB/s` / `MB/s`（字节每秒）**，二者相差 **8 倍**（`1 Byte = 8 bit`）。
     * 示例：`500kbit ÷ 8 ≈ 62.5 KB/s`（加载一张 1MB 图片约需 16 秒）；`2mbit ÷ 8 ≈ 256 KB/s`。

3. **目标总 RTT（往返延迟，Round-Trip Time，决定“响应慢不慢”）**：
   * **RTT**：设备发出一个请求，经过服务器处理并把响应传回设备，**一去一回总共花费的时间**（`1000ms = 1 秒`）。平时 `ping` 某网站看到的 `time=30ms` 就是 RTT。
   * **`± 50ms`（抖动 / Jitter）**：表示延迟并非死板固定，而是在均值上下波动（如 `300ms ± 50ms` 表示大多数包落在 `250ms ~ 350ms` 之间）。抖动越大，语音/视频越易卡顿断续、实时互动越易出现跳变。
   * 当系统存在 `/usr/lib/tc/normal.dist` 时，脚本会自动启用 **正态分布抖动（`distribution normal`）**，相比均匀分布更贴近真实蜂窝网络。

4. **单向实际配置（为什么需要把目标 RTT 对半拆？）**：
   * Ubuntu 弱网网关相当于网络链路中的**双向收费站**：数据包出去（上行 `WAN_IF`）要经过一次 `netem`，回来（下行 `LAN_IF`）还要再经过一次 `netem`，即：
     $$\text{RTT} = \text{单向上行延迟} + \text{单向下行延迟}$$
   * 如果希望终端实测的**总 RTT 为 `300ms ± 50ms`**，就必须自动**对半拆分**：上行与下行网卡各施加 `150ms ± 25ms`（若两头各写 300ms，实际 RTT 会翻倍变成 600ms）。
   * 本列展示的就是**底层 `tc` 实际写入每张网卡的参数**，便于用 `tc qdisc show` 核对规则。

5. **单向丢包（等效往返丢包，决定网络“稳不稳”）**：
   * **单向丢包**：数据包在**单程**（仅看去程，或仅看回程）中被随机丢弃的概率。
   * **等效往返丢包**：一次完整通信（请求发出去 **且** 响应收回来，两边都不能丢）中**至少丢一次包**的概率：
     $$P_{\text{往返}} = 1 - (1 - P_{\text{上行}}) \times (1 - P_{\text{下行}})$$
   * **计算示例**：
     * 单向丢包 `2.5%`：往返都成功的概率为 `0.975 × 0.975 ≈ 95.1%`，等效往返丢包率约 **`4.9%`**（平均每 20 次请求约丢 1 次）；
     * 单向丢包 `10%`：往返都成功的概率为 `0.9 × 0.9 = 81%`，等效往返丢包率约 **`19.0%`**。
   * **实际业务体感参考**：
     * 丢包 `1% ~ 2%`：图文加载基本无感，实时音视频偶有轻微卡顿；
     * 丢包 `5% ~ 10%`：TCP 触发大量重传并主动降速，页面明显转圈、音视频花屏或断续；
     * 丢包 `100%`：Wi-Fi 图标保持满格但业务完全无响应，专门用于验证 App 超时提示、断网重试与离线缓存机制。

> **一句话串联理解 `[2] 3G 弱网环境`**：
> 切换后，测试机下载上限约 **62.5 KB/s**、上传上限约 **25 KB/s**；一次请求来回大约慢 **0.3 秒（上下波动 0.05 秒）**；去程和回程各自随机丢 **2.5%** 的包，综合起来大约每 **20 个请求里有 1 个会丢包触发重传**。

### 3. 非交互 CLI 参数模式（自动化测试 / CI 集成）

```bash
./weaknet_menu.sh --preset 2                           # 切换至预设 2（3G 弱网）
./weaknet_menu.sh --preset 7                           # 切换至有信号无网（假死模式）
./weaknet_menu.sh --custom 1mbit 500kbit 200 40 5 5    # 自定义: 下行1M/上行500K/RTT 200±40ms/单向丢包5%
./weaknet_menu.sh --status                             # 查看当前生效规则与在线设备
./weaknet_menu.sh --reset                              # 一键恢复正常网络
```

---

## 六、 常用底层 `tc` 命令速查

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

## 七、 注意事项与常见排错（FAQ）

1. **宿主机切勿连接测试 Wi-Fi**：
   * 宿主机电脑必须始终连接**外部正常 Wi-Fi**，严禁让宿主机无线网卡去连接 `WeakNet_Test`，否则会形成路由死循环导致电脑断网。
2. **手机打不开 `http://192.168.100.1:8080` Web 控制台**：
   * 确认手机已连上 `WeakNet_Test` 且获取到的 IP 为 `192.168.100.x`；
   * 确认 Ubuntu 已运行 `sudo python3 scripts/weaknet_web.py`；
   * 如果 Ubuntu 开启了 `ufw` 防火墙，放行 8080 端口：`sudo ufw allow in on <LAN_IF> to any port 8080 proto tcp`。
3. **宿主机开启 VPN 时的注意事项**：
   * **普通系统代理模式（如 Clash 系统代理）**：宿主机正常走代理，手机直连外网，互不干扰。
   * **TUN 模式 / 全局企业 VPN**：可能接管虚拟网卡路由导致手机断网。请在 VPN 客户端中开启 **“允许局域网连接（Allow LAN）”**，或将 `192.168.0.0/16` 加入路由绕过列表。
4. **手机连上 `WeakNet_Test` 后获取不到 IP 或无法上网**：
   * 检查手机 Wi-Fi 详情，确认获取到的 IP 在 `192.168.100.10 ~ 100`，网关为 `192.168.100.1`。
   * 若未获取到 IP：确认是否已运行 `./setup_gateway.sh`，执行 `sudo systemctl status isc-dhcp-server` 检查服务状态，确认 Windows 有线网卡已勾选 **`VMware Bridge Protocol`** 且 `VMnet0` 桥接至正确的有线网卡。
   * 若拿到了 IP 但无法访问外网：在 Ubuntu 中检查 `ip a show <LAN_IF>` 确认 `192.168.100.1/24` 未被 NetworkManager 清除；若开启了 `ufw`，执行 `sudo ufw route allow in on <LAN_IF> out on <WAN_IF>`。
5. **切换弱网时提示 `RTNETLINK answers: No such file or directory` 或缺少 `netem`**：
   * 极少数精简版 Ubuntu 镜像默认未安装扩展内核网络调度模块，执行以下命令安装后重试：
     ```bash
     sudo apt update && sudo apt install -y linux-modules-extra-$(uname -r)
     ```
6. **Windows 拷贝脚本到 Ubuntu 报错 `/usr/bin/env: 'bash\r': No such file or directory`**：
   * 这是 Windows `CRLF` 换行符导致，在 Ubuntu 终端执行 `sed -i 's/\r$//' *.sh *.py` 转换即可。

---

## 八、 测试完毕后一键还原环境步骤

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
* **方式 A（快速重新开启 DHCP，推荐）**：
  手机连接 `WeakNet_Test`，浏览器访问 **`tplogin.cn`** 登录后台 → 进入 **`路由设置` → `DHCP服务器`** → 点击 **开启** 并保存即可（如需作为普通路由上网，插回上级交换机/光猫网线即可）。
  > *提示：若因路由器已关闭 DHCP 导致 `tplogin.cn` 无法打开（或忘记路由器后台地址），请直接使用下方方式 B 恢复出厂。*
* **方式 B（彻底恢复出厂，最稳妥）**：
  用卡针长按路由器背面 **`RESET` 小孔 5–8 秒**，指示灯快闪后松开，等待 1 分钟自动恢复为出厂初始状态。

### 4. 一键关闭 Ubuntu 虚拟机中的弱网网关服务
测试结束后，只需执行一条命令即可清空所有弱网规则、停止 Web 控制台与 DHCP 服务（并保持禁用开机自启）、撤回转发规则与临时 IP：
```bash
cd ~/weak-network/scripts
./stop_gateway.sh
```
