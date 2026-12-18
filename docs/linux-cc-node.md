# Linux CC 发现与中继节点

Windows 和 Linux 都可以提供志愿发现服务。使用同一个可达入口的贡献者按模型匹配，客户端分别计算并确认各自承担的层。负责会合的节点核验所有参与者的同意、登记信息和剩余连接配额，发放一次性连接凭据，必要时转发加密流量。志愿服务无需 GPU、GGUF 或 llama.cpp。

### 按模型寻找志愿节点

保留 UDP 47681，使用持久化密钥和准确的系统时间。升级两个以上互通的志愿节点，可以减少对单个入口的依赖。只升级一台时，支持该版本的客户端也可以协商分层。新旧匹配模式可同时提供服务，各自组队。

- 志愿节点交换经过验证的入口，并在分布式哈希表（DHT）中发布本机有参与者登记的模型标签。每条签名记录有效期 45 秒，正常每 15 秒刷新，最多向 3 个邻近节点复制。接收端回连核验，客户端使用前再次核验。
- DHT 查询只返回志愿服务的联系信息和签名记录。模型标签可以通过已知文件摘要计算。请勿把志愿节点的公网地址误认为贡献者的 GPU 地址。
- 同一组的客户端通过会合节点交换分层意见，全部同意后再打洞或经允许使用中继。试算通过后，直连组可以在会合服务关闭时继续运算。依赖中继的路径和新登记仍需相应服务在线。
- 升级后用同一模型启动两台新版客户端，确认显示 **节点协商**，再对照成员列表、分层数量和联合试算结果。**旧版目录匹配** 表示本次登记尚未使用新协议。

## 发布与升级

此版本面向 Linux amd64。只更新 Docker Hub 不会替换服务器正在运行的容器。先检查镜像发布结果，再在维护窗口切换容器。正常情况下无需修改公网 DNS、IP、UDP 47681、密钥或客户端入口清单。

### 发布镜像

- 向专用分支 `release/cc-node-p2p-20261217` 推送时，GitHub Actions 自动构建、测试并发布。工作流使用 [GitHub 环境](https://github.com/cj-zj-cn/cc-network/settings/environments) `DOCKERHUB_TOKEN` 下的同名密钥。令牌需对应 Docker Hub 账号 keol，并具备镜像推送权限。未配置时仍会生成离线镜像，发布步骤会报错。配置完成后重新运行失败的任务即可。发布成功后，任务摘要中两个标签的镜像摘要应相同。
- 需要离线升级时，在服务器解压 Actions 制品后运行 `sha256sum -c SHA256SUMS && docker load -i cc-node-linux-amd64.tar`。跳过下面的拉取操作，改用加载的版本标签。
- 也可在解压目录直接运行 `docker build --platform linux/amd64 -f docker/cc-node.Dockerfile -t cc-node:peer-pool .`。跳过拉取，将下方镜像变量改为 `cc-node:peer-pool`。该方式不会发布到 Docker Hub。

### 升级现有容器

下列示例仅适用于原先按照 README 启动的 `cc-node`，数据卷为 `cc-node-data:/data`。先检查真实挂载和参数。已有 Compose 部署请在原配置中仅更换镜像并重新创建服务，沿用原挂载、重启策略、网络和全部参数。

```bash
docker inspect cc-node --format '{{.Image}} {{json .Mounts}} {{json .Config.Cmd}} {{json .HostConfig.PortBindings}}'
docker exec cc-node cat /data/cc-nodes.json
docker volume inspect cc-node-data
```

请备份数据卷，尤其是 `/data/CC Network/pool/operator.key`，仅保存在受保护的位置。记录旧清单的公网 IP、端口和公钥摘要。没有原密钥时先恢复备份。在有自定义挂载、--no-relay 或 --peer-manifest 参数时，请在以下命令保留对应项。切换过程中登记和中继会中断。

```bash
# 拉取失败时停止，避免使用未核对的旧镜像。
image=keol/cc-node:p2p-20261217
docker pull "$image" &&
docker run --rm --network none --read-only --entrypoint python "$image" /app/cc_node_smoke.py
```

自测通过后再执行下一组。用原清单中的真实公网 IPv4 替换示例占位符。如果之前使用原生 IPv6，请保留原 --bind 设置。确认备份容器名未被占用。新旧容器不能同时使用同一密钥运行。

```bash
public_ip=YOUR_ORIGINAL_PUBLIC_IPV4
test "$public_ip" != YOUR_ORIGINAL_PUBLIC_IPV4 &&
docker volume inspect cc-node-data >/dev/null &&
docker stop cc-node &&
docker rename cc-node cc-node-pre-p2p &&
docker run -d --name cc-node --restart unless-stopped -p 47681:47681/udp \
  --mount type=volume,src=cc-node-data,dst=/data "$image" --public-ipv4 "$public_ip"
docker logs cc-node
docker exec cc-node cat /data/cc-nodes.json
```

确认 IP、端口和公钥摘要完全一致，再从外网检查 UDP 可达性、同模型登记和两端的节点列表。若失败且旧容器已改名，停止并改名保留新容器，然后恢复原容器。若新容器还未创建，可跳过前两行。不要删除数据卷。

```bash
docker stop cc-node &&
docker rename cc-node cc-node-p2p-failed &&
docker rename cc-node-pre-p2p cc-node &&
docker start cc-node
```

### 首次部署

```bash
docker run -d --pull always --name cc-node --restart unless-stopped -p 47681:47681/udp \
  --mount type=volume,src=cc-node-data,dst=/data keol/cc-node:p2p-20261217
docker logs cc-node
```

新版目录从登记连接取得公网 IP 和 UDP 端口。GPU 型号和预算由参与者上报。目录只向已登记且模型摘要、兼容参数和层数均匹配的参与者返回节点明细。相互信任的目录运营者也可读取双方同步的数据，请仅将可信运营者的公钥和地址加入 `--peer-manifest`。动态发现的目录仍只同步基础登记与路径数据，不同步 IP、端口、GPU 和显存预算。明细随登记移除，远端签名快照未刷新时最多保留 12 秒。旧客户端的地址和硬件详情不会自动公开。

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
2. 让多个 Linux 目录互相同步时，启动命令追加 `--peer-manifest directory-peers.json`。这个文件与种子清单格式相同，填入经验证的志愿目录公网地址、UDP 47681 和公钥摘要。初次部署建议在各目录配置互相的条目。目录也可从签名发现获得额外伙伴。升级时保留原数据卷或节点密钥。公网地址、端口和公钥摘要相同，可继续使用原条目。
3. 各端使用新版 Windows 客户端，可以取消 **共享时提供发现和助连**，保留 **允许中继**。选择 SHA-256 相同的 GGUF 后点 **开始共享**。使用 IPv6 入口时，各端都需要可用的公网 IPv6 路径。
4. 验收三个节点共同分层时，把预算调成任意两台都无法覆盖完整模型、三台合计可以覆盖。14B 有 48 层，可用每台约 16 层的预算。记录大厅的在线节点数、路径数和层覆盖，以及三台实际加载的层段。三台均显示 **联合试算通过** 后，从不同节点提问，再停止其中一台，确认路径消失、其余贡献节点仍在线。

如果是私下测试，可以把生成的 `cc-nodes.json` 放到测试客户端的 `CC-Network.exe` 同目录。

节点公钥摘要在重启后保持稳定，私钥保存在运行用户的 `~/CC Network/pool/operator.key`，权限为 `0600`。保留同一运行用户和私钥文件。用于发布或测试的文件是 `cc-nodes.json`。
