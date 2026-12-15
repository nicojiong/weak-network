# WeakNet — 局域网整机弱网测试环境方案

基于 **Windows 宿主机 + VMware Ubuntu 弱网网关（`tc` + `HTB` + `Netem`）+ 闲置物理路由器（纯 AP 模式）** 搭建的全协议（TCP/UDP/ICMP）局域网弱网测试环境。手机、平板及 IoT 智能硬件只需连接专属测试 Wi-Fi `WeakNet_Test`，即可通过 **手机浏览器访问内置轻量 Web 控制台** 或 Ubuntu 终端，实时模拟 2G/3G/4G 弱网、电梯地铁高抖动、高丢包、乱序重复包以及有信号无网（假死）等场景。

## 核心亮点

* **零依赖轻量 Web 控制台**：[scripts/weaknet_web.py](./scripts/weaknet_web.py) 仅使用 Ubuntu 自带的 Python 3 标准库，无需 `pip install`，断网也能运行；手机连 `WeakNet_Test` 打开 `http://192.168.100.1:8080` 即可点选切换弱网、自定义参数并查看在线设备。
* **管理通道永不失联**：网关自动通过 `HTB + u32` 为 `192.168.100.1` 开辟独立直通通道，即使切到 **100% 丢包假死** 或 **2G 极慢网络**，手机依然可以秒开 Web 控制台并一键恢复正常。
* **RTT 精准建模**：按测试人员实际观测的总往返延迟（RTT）自动对半拆分到上下行，附带 `kbit ↔ KB/s` 换算与等效往返丢包率实时计算。

## 文件结构

```text
.
├── README.md
├── .gitattributes
├── .gitignore
├── weaknet_setup_guide-v5.md   # 最新搭建与操作手册（推荐，含轻量 Web 控制台）
├── weaknet_setup_guide-v4.md   # 历史版本存档（独立脚本 + 指标详解）
├── weaknet_setup_guide-v3.md   # 历史版本存档
└── scripts/
    ├── setup_gateway.sh        # Ubuntu 弱网网关一键部署脚本
    ├── weaknet_menu.sh         # 弱网场景交互控制台 & CLI 底层脚本
    └── weaknet_web.py          # 零依赖单文件轻量 Web 控制台（Python 3）
```

## 快速开始

1. 按照 [weaknet_setup_guide-v5.md](./weaknet_setup_guide-v5.md) 完成路由器纯 AP 配置（固定管理 IP `192.168.100.2`、关闭 DHCP）、宿主机有线网卡隔离与 VMware 双网卡绑定。
2. 在 Ubuntu 虚拟机中拉取本仓库并部署弱网网关：
   ```bash
   git clone https://github.com/nicojiong/weak-network.git
   cd weak-network/scripts
   ./setup_gateway.sh
   ```
3. 启动轻量 Web 控制台（推荐）：
   ```bash
   sudo python3 weaknet_web.py
   # 手机连接 WeakNet_Test 后，浏览器打开 http://192.168.100.1:8080 即可控制
   ```
4. 或使用终端交互菜单 / CLI：
   ```bash
   ./weaknet_menu.sh
   # 或 CLI 一键切换：
   ./weaknet_menu.sh --preset 2   # 3G 弱网
   ./weaknet_menu.sh --reset      # 恢复正常网络
   ```
