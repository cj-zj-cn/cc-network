# CC Network 同一客户端自动发现实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**目标** 所有人使用同一个 Windows 包，点「开始共享」自动找到 CC 节点，摆脱二次打包与人工配对。

**架构** 以本项目 GitHub 公开的首批种子为入口，在已有 UDP 和 QUIC 匹配层前验证签名并交换节点。应用使用 Python 3.12、asyncio、cryptography、httpx 和 Tk。见[设计](../specs/2026-12-16-cc-discovery-design.md)。

## Global Constraints

只改 cc-network 的 codex/windows-cc-v01 分支。用户点共享或单独启动后才联网。禁止自动上报地址、访问公共 BT DHT、扫描网络或开放 RPC。所有新测试均使用模拟网络或本机回环，不能改真实路由器。每项任务只提交所列文件。不要提交私有笔记 ROADMAP.md。优先复用现有代码并以测试驱动，确保 Ruff 通过。

## Review Focus

- 伪造签名、跨端点重放、局域网或任意端口转介应被丢弃。
- 多个入口应收敛到同一匹配服务，不能把同一个节点当作两个贡献者。
- 网络不可用、清单为空、过期和损坏缓存不应误报已接入。
- 取消期间应关闭查询、注册、自动服务及 UPnP 租约。
- 发现节点不能触发推理，模型摘要、显存和联合试算检查不可弱化。

### Task 1 CC 节点验证和相互介绍

**文件** 新建 src/mycellm/cluster/pool_exchange.py 和 tests/cluster/test_pool_exchange.py，修改 src/mycellm/cluster/peer_helper.py。

- [ ] 用离线测试重现新节点无法互相介绍。测试签名、错误源地址、公钥、重放、过期、不可路由转介、非固定端口、停止和回环双向发现。
- [ ] 在持久身份的公共 Helper 上装配独立的 Exchange，暴露 helper.exchange，非公共实例为 None。复用已绑定 UDP，独立版本前缀、随机挑战、Ed25519 证明、请求和响应有界且响应不长于请求，限速。不得干扰 QUIC 和旧协议。以观察到的来源为准，禁止向请求载荷指定的目的地自动转发。活动的对等服务可以互相验证并学到对方，只能介绍自己最近直接核验过的地址。可通过反向挑战或等效交互实现。普通临时出站客户端只能查询。关闭时取消挂起请求。
- [ ] 为上层提供 async probe(seed, *, helper=None) -> list[Seed]，成功返回未经验证的邻居提示列表，只有成功的 seed 本身被直接验证，失败抛 OSError 或 ValueError，超时短且有界。helper.exchange.recent() -> list[Seed] 提供刚验证的真实邻居。Seed 沿用 ((ip,port),pin_bytes)。提供 valid_seed(seed) -> bool，用于公网单播、端口 47681、32 字节摘要的严格校验。测试回环须通过注入实现，生产不放行保留地址。实现并运行对应测试和现有节点回归后提交。

### Task 2 首批种子、缓存和自动匹配

**文件** 新建 discovery/seeds-v1.json、src/mycellm/cluster/pool_bootstrap.py 和 tests/cluster/test_pool_bootstrap.py，修改 src/mycellm/cluster/pool_discovery.py 和 tests/cluster/test_pool_discovery.py。

- [ ] 先测试缓存重启、损坏、过期、GitHub 空清单、大小和重定向限制、第三节点经转介加入以及没有原种子的二次启动。
- [ ] 复用旧清单 JSON 结构。仅从 https://raw.githubusercontent.com/cj-zj-cn/cc-network/refs/heads/codex/windows-cc-v01/discovery/seeds-v1.json 匿名 GET，固定域名和路径，HTTPS 校验，不跟随重定向，不附加设备信息，限时限长。首批清单在有经授权的真实节点前保持空。只允许公网 47681 和有效公钥摘要。优先重验本地缓存和旧包清单，无可用远程入口时自动查 GitHub 并定期重试。直接验证每个提示后才能缓存、用于匹配或介绍，避免替换已有可信公钥。有限数量、过期、去重、并发限制、失败退避，缓存位于用户专属本机数据目录，原子更新。
- [ ] 公开 pool_bootstrap.Discovery(helper, emit)，async run() 持续刷新，snapshot() 返回已验证公网 Seed 列表，emit("discovery", 中文安全状态) 供 UI 显示。pool_discovery.find_live(discovery, own, digest, layers, capacity, relay) 持续发现并动态登记，保留 own 本机种子，等待最多 600 秒。多个匹配入口稳定排序和错峰尝试，新增节点可立即参与。未胜出任务和链路全部回收，控制并发。禁止提前进入推理。保留原有 find 兼容测试。测试并提交。

### Task 3 大厅与发行流程

**文件** 修改 src/mycellm/cluster/hall_share.py、hall_ui.py、tests/cluster/test_hall_share.py、scripts/check_hall.py、README.md、WINDOWS.md 和相关截图。

- [ ] 测试默认新用户无清单可启动发现、无 UPnP 仍可出站、独立种子运行、停止关闭、已知伙伴实际匹配，不要求导出或使用连接码。测试和诊断显式隔离真实网络。
- [ ] 在自动共享和单独启动发现节点的生命周期中接入后台发现。自动服务和独立服务均保留正确释放顺序。独立线程运行的 Helper 不跨事件循环直接调用。保留 GPU 分层与 QUIC 认证。去掉普通大厅的导出 ZIP 流程，仅在独立运行的发现服务提供志愿者主动复制公开种子条目，说明公开内容，不自动提交。明确 GitHub 入口为空或离线、正在发现、已验证待匹配、试算和断线。更新文档和截图。
- [ ] 运行相关测试、Windows 全量回归、回环双端推理、同一包冷启动与重连验证、打包及自检，记录真实异地测试条件。仅推送用户指定的开发分支。
