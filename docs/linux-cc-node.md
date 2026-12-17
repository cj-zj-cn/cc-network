# Linux CC 发现与中继节点

当两台 Windows 算力电脑都在运营商 NAT 后面时，可让它们主动连接同一台公网 Linux 服务器。服务器负责模型匹配，必要时转发端到端加密的推理流量。服务器无需 GPU、GGUF 或 llama.cpp。

有 Docker 的服务器可以直接使用 [精简 CC 节点镜像](../README.md#用-docker-一键运行-linux-发现与中继节点)。下面是通过 Python 直接运行的步骤。

## 安装和启动

1. 把本版本的 `cc-network` 源码放到服务器。用普通用户在源码根目录创建 Python 3.11 或更高版本的虚拟环境。

   ```bash
   python3 -m venv .venv
   .venv/bin/python -m pip install 'cryptography>=43.0' 'aioquic>=1.0'
   ```

2. 在云安全组和服务器启用的防火墙中允许入站 **UDP 47681**。
3. 默认监听 `0.0.0.0:47681`，通过 HTTPS 查询出口 IPv4，并在种子清单中公布该地址。

   ```bash
   PYTHONPATH=src .venv/bin/python -m mycellm.cluster.pool_node
   ```

   如果出口和公网入口不同，或服务器无法访问查询服务，用 `--public-ipv4` 手动指定入口。指定公网 IPv6 时，请用 `--bind` 传入网卡上的全局 IPv6 地址。

   ```bash
   PYTHONPATH=src .venv/bin/python -m mycellm.cluster.pool_node \
     --public-ipv4 "$SERVER_PUBLIC_IPV4"
   ```

   如果通过云平台转发，映射的内外端口均为 UDP 47681。自动查到的出口 IPv4 仍需从外部验证入站可达性。程序在前台运行，收到 `Ctrl+C` 或 `SIGTERM` 时关闭监听和中继会话。默认启用中继。传入 `--no-relay` 可以仅提供发现。

## 发布公共入口并连接 Windows 客户端

1. 将生成的 `cc-nodes.json` 交给维护者。维护者从外网验证 UDP `47681` 可达性和节点公钥摘要后，将 `nodes` 中的条目加入 `codex/windows-cc-v01` 分支的[首批节点清单](../discovery/seeds-v1.json)。名单更新后，普通 Windows 客户端会读取公开清单并自动发现节点。
2. 两端可以取消 **共享时提供发现和助连**，保留 **允许中继**。选择同一份 GGUF 后点 **开始共享**。程序应先显示 **已验证节点**，再尝试匹配。使用 IPv6 入口时，两台 Windows 都需要可用的公网 IPv6 路径。
3. 两端显存预算合计需覆盖模型全部层。14B 有 48 层，两端都看到 **联合试算通过** 后即可提问。

如果是私下测试，可以把生成的 `cc-nodes.json` 放到测试客户端的 `CC-Network.exe` 同目录。

节点公钥摘要在重启后保持稳定，私钥保存在运行用户的 `~/CC Network/pool/operator.key`，权限为 `0600`。保留同一运行用户和私钥文件。用于发布或测试的文件是 `cc-nodes.json`。
