# WeakNet — 局域网整机弱网测试环境方案

基于 **Windows 宿主机 + VMware Ubuntu 弱网网关（`tc` + `HTB` + `Netem`）+ 闲置物理路由器（纯 AP 模式）** 搭建的全协议（TCP/UDP/ICMP）局域网弱网测试环境。手机、平板及 IoT 智能硬件只需连接专属测试 Wi-Fi `WeakNet_Test`，即可实时模拟 2G/3G/4G 弱网、电梯地铁高抖动、高丢包、乱序重复包以及有信号无网（假死）等场景。

## 文件结构

```text
.
├── README.md
├── .gitattributes
├── weaknet_setup_guide-v4.md   # 最新搭建与操作手册（推荐）
├── weaknet_setup_guide-v3.md   # 历史版本存档
└── scripts/
    ├── setup_gateway.sh        # Ubuntu 弱网网关一键部署脚本
    └── weaknet_menu.sh         # 弱网场景交互控制台 & CLI 脚本
```

## 快速开始

1. 按照 [weaknet_setup_guide-v4.md](./weaknet_setup_guide-v4.md) 完成路由器纯 AP 配置（固定管理 IP `192.168.100.2`、关闭 DHCP）、宿主机有线网卡隔离与 VMware 双网卡绑定。
2. 将 `scripts/` 目录拷贝到 Ubuntu 虚拟机并赋予执行权限：
   ```bash
   chmod +x scripts/setup_gateway.sh scripts/weaknet_menu.sh
   ```
3. 部署弱网网关（自动识别双网卡 + 防 NetworkManager 干扰 + 启动 DHCP/NAT）：
   ```bash
   ./scripts/setup_gateway.sh
   ```
4. 启动弱网控制台（支持交互菜单或非交互 CLI）：
   ```bash
   ./scripts/weaknet_menu.sh
   # 或 CLI 一键切换：
   ./scripts/weaknet_menu.sh --preset 2   # 3G 弱网
   ./scripts/weaknet_menu.sh --reset      # 恢复正常网络
   ```
