# CC Network · 两台 Windows 电脑一起运行大模型

**[登录 GitHub 下载 Windows x64 便携包](https://github.com/cj-zj-cn/cc-network/actions/runs/49488925403/artifacts/16855425911)** · [两地组网](#两地如何连接) · [A 发起](#a-电脑如何发起) · [B 加入](#b-电脑如何加入) · [完整操作手册](WINDOWS.md)

CC Network 让两台电脑的显卡分别计算同一个模型的不同层。A 保存模型文件、创建小组，B 从模型大厅加入并贡献部分显存。两台都通过分层核验后，任一成员都可以在大厅提问。组队失败时客户端不会自动改用单机回答。

> **当前下载包仅限相互信任的设备和隔离私网。** 暂不支持两台电脑通过互联网直接组队。不要将小组端口或原始 RPC 暴露到公网。参与者可能接触问题、回答和模型权重，请勿输入敏感信息。使用前请阅读 [llama.cpp 的 RPC 风险说明](https://github.com/ggml-org/llama.cpp/blob/b13304/tools/rpc/README.md)。

## 两台电脑各需要什么

| 准备项 | A 电脑 · 发起人 | B 电脑 · 贡献者 |
| --- | --- | --- |
| 客户端 | Windows x64，完整解压便携包 | 同一个版本，完整解压便携包 |
| 显卡 | 支持 Vulkan，承担模型开头的层 | 支持 Vulkan，补齐剩余层 |
| 模型 | 一份完整的本地模型文件 | **不用安装 Ollama，也不用另下完整模型** |
| 连接 | 创建私有小组并保持在线 | 收到一次性邀请后加入，保持在线 |

登录 GitHub 后下载。若上方链接已过期，打开 [Windows 构建列表](https://github.com/cj-zj-cn/cc-network/actions/workflows/windows.yml?query=branch%3Acodex%2Fwindows-cc-v01)，选最近一次有绿色对勾的构建，在 **Artifacts** 里点 **CC-Network-Windows-x64**。也可以由 A 把同一份原始 ZIP 私下传给 B。GitHub 的 **Code → Download ZIP** 只包含源码。

两边都先解压到普通文件夹，保留 `CC-Network.exe` 旁边的 `runtime` 文件夹，然后双击 `CC-Network.exe`。便携包已带推理引擎，无需安装 Python。程序尚未做代码签名，首次打开不会自动联网组队、定位或共享显卡。

<details>
<summary>如何核对上方下载包？</summary>

上方直链对应 [Windows 构建 49488925403](https://github.com/cj-zj-cn/cc-network/actions/runs/49488925403)，源代码版本为 [4352826](https://github.com/cj-zj-cn/cc-network/commit/4352826793733e507b2979512c10a190c284da78)。在 ZIP 所在文件夹打开 PowerShell，执行以下命令。

```powershell
Get-FileHash .\CC-Network-Windows-x64.zip -Algorithm SHA256
```

仅该次 GitHub 构建的 ZIP 对应 `eedd80f80a154db8405ef6f569421e43a78dba65f86585b24af3bfde7cb14ada`。其他版本请核对各自构建日志中的摘要。

</details>

## 两地如何连接

**当前版本**要求两台电脑已经能在同一个可信隔离私网内互相访问。A 创建小组时填写自己在该网络的 IPv4 地址，支持 `10.x.x.x`、`172.16.x.x` 至 `172.31.x.x` 和 `192.168.x.x`。`127.0.0.1` 只能本机自测。若两台电脑只有互联网连接，先不要组队，切勿映射路由器端口或关闭防火墙。

**为什么不能公开 RPC 端口？** 小组端口负责邀请、大厅和授权连接。聊天服务和 GPU 计算服务只监听本机。底层 [GPU RPC](https://github.com/ggml-org/llama.cpp/blob/b13304/ggml/src/ggml-rpc/ggml-rpc.cpp) 允许分配显存、读写计算数据和提交计算图。把它直接暴露给陌生人，可能导致资源被占满、数据泄露或进程崩溃。现版授权后的连接仍能传递这些底层操作。

**[原生互连设计稿](docs/superpowers/specs/2026-12-15-native-p2p-design.md)尚未实装。** 目标是客户端优先直连，必要时由自愿的 CC 节点协助加密中继。双方各自准备相同 GGUF、核对完整 SHA-256，只允许对方请求执行已授权的层段。两机仍要传递中间计算结果。当前下载包尚不能利用 B 的本地文件跳过权重传输。

### 先看上传速度

B 首次加载可能要通过私网接收数 GB 权重。以本文的 18＋30 层为例，后 30 层仅分层权重就约 4.92 GB。若有效传输速度为 100 Mbps，仅这部分就约需 394 秒，已超过当前[引擎启动时限](src/mycellm/cluster/runtime.py)的 300 秒。实际还要计算文件校验、其他张量传输和试推理时间。

异地测试可优先让上行更快、能承担更多层的一方保存模型并发起。若链路太慢，先在有线隔离局域网验收。能加入大厅只说明入组成功，无法保证模型能按时加载。

## A 电脑如何发起

1. 准备 [Qwen2.5 14B Instruct](https://ollama.com/library/qwen2.5:14b)。已有完整的单文件 GGUF v3 可直接进入第 2 步。使用 [Ollama for Windows](https://ollama.com/download/windows) 时，在 PowerShell 执行下方命令，等待下载校验成功。两种方式任选其一。

   ```powershell
   ollama pull qwen2.5:14b
   ```

2. 打开 CC Network，点 **创建私有小组**，把默认的 `127.0.0.1` 换成上面选好的 A 电脑私网 IPv4。
3. 点 **选 Ollama** → **qwen2.5:14b**，或点 **选 GGUF** 打开本地文件。模型越大，读取和校验所需时间越长。无需提前在 Ollama 中运行该模型。
4. 查看预计显存、允许分配的层数和还缺多少层，点 **确认共享**。先看看大厅中模型是否出现。只有 A 时显示 **就绪 0** 属于正常现象。
5. 等 B 准备好再点 **复制邀请**，通过私密渠道发给 B。每份邀请限用一次，10 分钟失效。过期后重新复制，切勿把邀请贴到 GitHub 或公开截图中。

![A 选择 Qwen2.5 14B 后，确认共享 18 层，预计使用 4.6 GiB 显存，还缺 30 层](docs/screenshots/windows-14b-share.png)

<details>
<summary>不用 Ollama，如何下载并合并 Qwen 官方的三个 GGUF 分片？</summary>

在 [Qwen 官方 ModelScope 文件列表](https://modelscope.cn/models/Qwen/Qwen2.5-14B-Instruct-GGUF/files)中找到名称以 `qwen2.5-14b-instruct-q4_k_m-` 开头的三份文件。只在 A 上下载，保留原名。合并时分片和输出会同时存在，建议先留出 20 GB 磁盘空间。

下列链接指向官方仓库的三个分片。仓库内容可能更新，以下校验值对应此次实测版本。两台电脑可独立核对来源。

| 分片 | 字节数 | SHA-256 |
| --- | ---: | --- |
| [1 / 3](https://modelscope.cn/models/Qwen/Qwen2.5-14B-Instruct-GGUF/resolve/master/qwen2.5-14b-instruct-q4_k_m-00001-of-00003.gguf) | 3,991,999,872 | `a09ea5e7b1eafb1b30b241726c3cc3c905c96f14ad41e246ffa5f44e53904f68` |
| [2 / 3](https://modelscope.cn/models/Qwen/Qwen2.5-14B-Instruct-GGUF/resolve/master/qwen2.5-14b-instruct-q4_k_m-00002-of-00003.gguf) | 3,989,373,504 | `21b9457d079680d284e90ef69607c4b2d8ef64a09d4729cb7b5e1357bdba41ae` |
| [3 / 3](https://modelscope.cn/models/Qwen/Qwen2.5-14B-Instruct-GGUF/resolve/master/qwen2.5-14b-instruct-q4_k_m-00003-of-00003.gguf) | 1,006,737,120 | `c8d37006760a387a35216e070e6664d7da927f10be8eb870fef2e3d4833d9976` |

在 `CC-Network.exe` 旁新建 `Models` 文件夹，把三份分片都放进去。在 **EXE 所在文件夹** 打开 PowerShell，运行下面的命令。[合并工具](https://github.com/ggml-org/llama.cpp/blob/b13304/tools/gguf-split/README.md)会从第一份文件的名字找到其余两份。

先用 `Get-FileHash .\Models\qwen2.5-14b-instruct-q4_k_m-*-of-00003.gguf -Algorithm SHA256` 查看分片摘要。和表格逐一核对后再合并。

```powershell
.\runtime\llama-gguf-split.exe --merge .\Models\qwen2.5-14b-instruct-q4_k_m-00001-of-00003.gguf .\Models\Qwen2.5-14B-Instruct-Q4_K_M.gguf
Get-FileHash .\Models\Qwen2.5-14B-Instruct-Q4_K_M.gguf -Algorithm SHA256
```

本次用 b13304 合并的测试文件为 8,988,110,272 字节，SHA-256 为 `f80eeedb22b52cfaca9e33551d07322e32ebb8a3fc4176c56c047034e6d9cd1a`。这只标识该份文件。其他来源的同名模型即使量化相同，摘要也可能不同。

合并成功后点 **选 GGUF**，选择 `Models\Qwen2.5-14B-Instruct-Q4_K_M.gguf`。单独的 `00001-of-00003` 不能直接运行。此方式下，模型在大厅可能显示为 `qwen2.5-14b-instruct`。

</details>

## B 电脑如何加入

1. 确认已与 A [连入同一个隔离私网](#两地如何连接)。打开 `CC-Network.exe`，点 **使用邀请加入**，粘贴 A 发来的 CC Network 邀请。无需另建小组。
2. 在大厅找到 A 发布的 **Qwen2.5 14B**，核对量化为 Q4_K_M、总层数为 48。点 **检测显卡**，查看本机空闲显存与预计可承担层数。客户端使用第一张 Vulkan 显卡，每台电脑同一时间仅承诺一份算力。
3. 选中模型，点 **为所选模型贡献算力**。确认愿意承担的层数，检查预计显存和剩余缺口，然后点 **确认共享**。若上限低于缺口，可先关闭占显存的程序再检测，或邀请更多可信电脑。
4. 保持客户端打开。**调配中** 表示正在加载和核验。出现 **就绪 1、空闲 1** 后，选择该模型，输入问题并点 **发送**。结束时点 **停止共享**，正在使用这台电脑的回答会中断。

下图是在同一台电脑上用第二个临时身份演示的加入界面。示例中即使再提供 19 层，仍缺 11 层。双机使用时请填 A 的隔离私网地址，不要照抄图中的回环地址。

![B 加入小组后看到 48 层的 Qwen 模型，左侧可选择为该模型贡献算力](docs/screenshots/windows-14b-join.png)

## 怎样确认确实用了两张显卡

这次选用的 Q4_K_M 文件约 9.0 GB（约 8.37 GiB），共 48 层。用 6 GiB 和 8 GiB 两张卡时，文件大小超过任一单卡的专用显存。模型还要预留缓存和运行开销，实际分配以检测结果为准。

| 观察位置 | 示例和判断方法 |
| --- | --- |
| A 单独登记 | A 估算能承担 18 层，大厅显示还缺 30 层，不能接单。 |
| B 加入 | 以本例的量化和 2,048 个 token 的上下文估算，B 需预留约 6.62 GiB **空闲**显存来补 30 层。建议检测时有约 7 GiB 空闲。 |
| 查看各组 | 在两台电脑核对不同设备编号和层段。示例为 A 第 1–18 层、B 第 19–48 层，合计 48 层，连续且无重复。已就绪后“下组缺层”指下一组。 |
| 实际问答 | 在大厅发送“只回答数字，23 加 19 等于几？”。预期得到 42。核对这次回答的两段路径、两台电脑的专用显存变化和试算记录。仅凭答案正确无法验证分层。 |
| 中断与恢复 | 再要求生成一篇长文，输出途中让 B 点 **停止共享**。确认本次标为不完整、不新增试算，唯一一组失效。B 重新贡献并就绪后，手动重试。 |

同一模型可以有多组设备。新成员优先补缺层，同一份算力不会重复分配。位置可选，客户端根据可用性、预计耗时和粗略区域选组。贡献与可用性仅作试算，无真实 CC 收付。

**验证进度**　已在一台 RTX 3050 6 GB 电脑上验证 14B 的文件合并、模型识别、显存估算、发布、邀请入组与缺层拒单。此前还用单卡多进程完成了 3B 分层推理和 100 个模拟节点的调度测试。两台物理机运行 14B 和跨互联网性能仍待实测。

若邀请失败，先核对两边是否在同一私网、邀请是否有效。需要防火墙放行时，只允许可信 B 在专用私网访问 A 界面显示的小组 TCP 端口。不要关闭防火墙或单独运行 RPC 服务。[更多排查与源码运行方法](WINDOWS.md) · [CC Inference 项目](https://github.com/cj-zj-cn/cc-inference)

---

本分支基于 [mycellm v0.8.0](https://github.com/mycellm/mycellm/tree/2465f52c86e91b9237ce9fb3a27b8691e82ceab6)，保留 [Apache 2.0](LICENSE) 与 [NOTICE](NOTICE)。

<details>
<summary>原项目说明（其中的安装脚本、公众服务和加入网络命令属于上游项目）</summary>

## Upstream mycellm documentation

<p align="center">
  <strong>Pool GPUs worldwide. Earn credits. No cloud required.</strong><br>
  <em>A peer-to-peer inference network with credits, privacy, and federation.</em>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-blue.svg" alt="License"></a>
  <a href="https://pypi.org/project/mycellm/"><img src="https://img.shields.io/pypi/v/mycellm.svg?color=green" alt="PyPI"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.11+-blue.svg" alt="Python"></a>
  <a href="https://apps.apple.com/app/id6761091607"><img src="https://img.shields.io/badge/App_Store-mycellm-black?logo=apple" alt="Download on the App Store"></a>
  <a href="https://mycellm.ai"><img src="https://img.shields.io/badge/website-mycellm.ai-spore" alt="Website"></a>
</p>

<p align="center">
  <a href="https://mycellm.ai">Website</a> ·
  <a href="https://docs.mycellm.dev/quickstart/install">Docs</a> ·
  <a href="https://github.com/mycellm/mycellm-ios">iOS App</a> ·
  <a href="https://mycellm.ai/join">Join the network</a>
</p>

---

<p align="center">
  <img src="https://raw.githubusercontent.com/mycellm/mycellm/main/docs/screenshots/dashboard-overview.png" alt="mycellm dashboard — fleet overview with network health, hardware cards, and QUIC peer topology" width="100%">
</p>

## What is mycellm?

mycellm pools GPUs across the internet into a single inference network. Contribute compute and earn credits. Chat with open models for free. No blockchain, no tokens, no cloud vendor — just peers serving peers.

- **Credit economy** — earn credits by seeding, spend them consuming. Ed25519-signed receipts for every request. No cryptocurrency.
- **Sensitive Data Guard** — outgoing prompts are scanned on-device for API keys, passwords, and PII. Sensitive queries route to your local model automatically.
- **Private networks** — create invite-only inference networks for your team, lab, or org. A node can belong to multiple networks at once and, since 0.6.1, **host** private networks itself — one process serves the public network and coordinates your private ones on the same port. Fleet management for enterprise.
- **OpenAI-compatible API** — drop-in replacement at `/v1/chat/completions`. Works with Claude Code, aider, Continue.dev, or any tool that accepts an OpenAI base URL.
- **iOS app** — native app for iPad and iPhone. Your iPad serves inference at 30+ tokens/sec on Metal and earns credits as a full network peer.
- **No cloud, no lock-in** — QUIC transport with NAT traversal. Works across the internet, not just your LAN. Your hardware, your models.

## Quick Start

```bash
# Install
pip install mycellm

# Create identity and join the public network
mycellm init

# Start serving (auto-detects GPU)
mycellm serve
```

Your node is now live. Load a model and start earning credits:

```bash
# Interactive chat
mycellm chat

# Or use the OpenAI-compatible API
curl http://localhost:8420/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Hello!"}]}'
```

## One-liner Install

```bash
curl -fsSL https://mycellm.ai/install.sh | sh
```

Or with Docker:

```bash
docker run -p 8420:8420 -p 8421:8421/udp ghcr.io/mycellm/mycellm serve
```

## How It Works

```
You (consumer) ──QUIC──▶ Bootstrap (relay) ──QUIC──▶ Seeder (GPU)
                                                       │
                                                  llama.cpp / vLLM
                                                       │
                                              Tokens stream back ◀──
```

1. **Consumers** send prompts via the API or chat interface
2. **Bootstrap** relays requests to available seeders via QUIC
3. **Seeders** run inference on their local GPU and stream tokens back
4. **Credits** flow to seeders — signed Ed25519 receipts for every request
5. **NAT traversal** enables direct P2P connections when possible

## Why mycellm?

| | mycellm | Cloud APIs | Local-only tools | Blockchain projects |
|---|---|---|---|---|
| **Works over internet** | QUIC + NAT traversal | N/A | LAN only | Varies |
| **No vendor lock-in** | Your hardware | Their hardware | Your hardware | Token buy-in |
| **Credit accounting** | Signed receipts | Pay per token | None | Token economics |
| **Private networks** | Invite-only federation | N/A | N/A | Public by default |
| **Privacy** | PII scanning + local redirect | Trust the provider | Full control | Trust the miner |
| **Mobile nodes** | Native iOS app | N/A | N/A | N/A |
| **Cost** | Free (contribute compute) | $$$ | Free | Buy tokens |

## Architecture

| Layer | Purpose | Tech |
|-------|---------|------|
| **Canopy** | Client access | iOS app, CLI chat, web UI, OpenAI API |
| **Mycelium** | Routing & discovery | QUIC transport, Kademlia DHT, STUN/ICE |
| **Roots** | Inference compute | llama.cpp (Metal/CUDA/ROCm/CPU), vLLM |
| **Ledger** | Accounting | Consumer co-signed Ed25519 receipts, per-network tracker-authoritative balances |

## Features

<p align="center">
  <img src="https://raw.githubusercontent.com/mycellm/mycellm/main/docs/screenshots/dashboard-models.png" alt="mycellm models — fleet device management with HuggingFace model browser" width="100%">
</p>

### Inference
- **llama.cpp** backend with Metal, CUDA, ROCm, and CPU support
- **MLX** backend for Apple Silicon (M-series) — typically faster than Metal-via-llama.cpp for the same quantization, uses unified memory more efficiently
- **Multimodal (vision)** — vision-language models (Qwen2.5-VL, Gemma 3) via the MLX-VLM backend; `/v1/chat/completions` accepts OpenAI image content parts (`image_url`), and the public gateway routes image requests only to vision-capable nodes
- **OpenAI tool/function calling** — `tools` and `tool_choice` pass through local backends, the OpenAI-compat relay, and QUIC peer routing
- **Streaming** token generation via SSE — exact usage reporting (`stream_options.include_usage`) and effective `context_length` on `/v1/models` for coding agents; stop sequences never leak partial markers into output
- **Embeddings** — OpenAI-compatible `/v1/embeddings` backed by native MLX embedding models (MiniLM/BERT/XLM-R via the `mlx-embeddings` backend, with length-grouped batching), llama.cpp GGUF embedding models (load with `"embedding": true`), or an OpenAI-compatible upstream
- **Grammar-constrained output** via GBNF (`grammar` field on chat completions)
- **Model management** — download from HuggingFace with content-hash verification (SHA-256 against the repo's published hashes), load/unload, scope control, platform-aware recommender
- **Memory resilience** — KV-aware load preflight (validated empirically), bounded KV cache (`max_kv_size`), and a runtime memory-pressure watcher that clears caches and evicts idle models before the OS OOM killer fires
- **Thermal throttling** — auto-adjusts on mobile devices
- **macOS menu bar monitor** — `pip install "mycellm[menubar]"` then `mycellm menubar`: the mushroom sits in your menu bar (green = healthy, cycling colors = inference in flight, gold = no models, gray = offline) with node stats, credits, and a link to the dashboard; hideable, optional launch-at-login

### Networking
- **QUIC** transport with bidirectional streams (NWConnectionGroup on iOS, aioquic on Python)
- **NAT traversal** — STUN discovery + UDP hole punching for direct P2P
- **HTTP fallback** — works when QUIC is blocked
- **Bootstrap relay** — always works, even behind symmetric NAT

### Security & Privacy
- **Sensitive Data Guard** — scans every outgoing prompt for API keys, passwords, credit cards, and PII. High-severity matches are automatically redirected to your local model — sensitive data never leaves your device.
  - Gateway: returns 422 with explanation for flagged requests
  - Override: `X-Privacy-Override: acknowledged` header
- **Ed25519 identity** — account key → device cert → peer ID. Every node has a cryptographic identity.
- **Signed receipts** — cryptographic proof of inference served. Verifiable accounting without a blockchain.
- **Fleet management** — remote node control with admin key auth

### Multi-Network
- **Public network** — open to all, auto-approved
- **Private networks** — invite-only with Ed25519-signed tokens
- **Federation** — gateway nodes bridge multiple networks
- **Fleet** — enterprise management with remote commands
- **Trust levels** — strict (verify all), relaxed (verify, don't enforce), honor (trusted LAN)

## Use Cases

### AI Coding Assistants
mycellm works as a drop-in backend for OpenAI-compatible coding tools:

- **[OpenClaw](https://openclaw.ai)** — autonomous AI agent framework. Point it at `http://localhost:8420/v1` and your fleet serves the inference.
- **[OpenCode](https://github.com/opencode-ai/opencode)** — open-source coding assistant. Set `OPENAI_BASE_URL` to your mycellm node.
- **Claude Code / aider / Continue.dev** — any tool that accepts an OpenAI base URL.

No API keys to manage, no usage limits, no vendor lock-in. Your hardware, your models.

Or build your own: [`examples/hyphae/`](examples/hyphae/) is a coding agent that plans a task DAG and executes it across your nodes, using no cloud API. [Running a coding agent on a heterogeneous local fleet](docs/coding-agent-on-a-heterogeneous-fleet.md) writes up what measuring it taught us — including why small local models fail at tool calling, and why a "total time" number is meaningless unless it says whether the model was already loaded.

### Homelab GPU Fleet
Pool every GPU in your house into one inference endpoint. An M1 Max Mac Studio, an old gaming PC with an RTX 3090, an iPad Pro — they all join the same network and share the load. The dashboard lets you manage models across all devices from a single browser tab.

### Research Labs & Universities
Create a private mycellm network for your lab. Students and researchers get free inference from shared departmental GPUs. Ed25519 identity ensures accountability. Credit-based access prevents one user from monopolizing the cluster.

### At Scale
When dozens of nodes contribute compute, mycellm's quality-aware routing shines:
- **Tier routing** — route to the best model that fits the request (1B for quick tasks, 70B for complex reasoning)
- **Automatic failover** — if a node goes offline, requests route to the next best
- **Credit economics** — contributors earn credits, consumers spend them, freeloaders get throttled

## iOS App

Native app for iPad and iPhone. Your iPad is a full peer on the network — serve inference at 30+ tokens/sec on Metal, earn credits, and chat with privacy protection.

- **On-device inference** — llama.cpp and MLX on Metal, optimized for M-series iPads (incl. vision models)
- **Network + local routing** — toggle between network and on-device per message, with automatic fallback
- **Chat persistence** — threaded conversations with full metadata (model, node, tokens/sec, route). Export and share threads. Private ephemeral sessions.
- **Sensitive Data Guard** — prompts are scanned on-device; sensitive queries route to your local model
- **Serves an OpenAI API** — your iPad exposes `/v1/chat/completions` on your LAN for other tools to use

Requires iOS 17.0+. Also works on iPhone. [Source on GitHub.](https://github.com/mycellm/mycellm-ios)

## Configuration

```bash
# Environment variables
MYCELLM_API_HOST=0.0.0.0         # API listen address
MYCELLM_API_PORT=8420            # API port
MYCELLM_QUIC_PORT=8421           # QUIC transport port
MYCELLM_LOG_LEVEL=INFO           # Logging level
MYCELLM_FLEET_ADMIN_KEY=...      # Fleet management key (optional)
MYCELLM_NO_DHT=true              # Disable Kademlia DHT
MYCELLM_DEFAULT_CTX_LEN=32768    # Default context window for loaded models
MYCELLM_RELAY_BACKENDS=...       # Comma-separated OpenAI-compatible relay URLs
```

See [docs/config](https://docs.mycellm.dev/config/settings/) for full reference.

## API

OpenAI-compatible. Works with any client that supports the OpenAI API format.

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8420/v1", api_key="unused")
response = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "Hello!"}],
)
print(response.choices[0].message.content)
```

### Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Health check |
| GET | `/v1/models` | List available models |
| POST | `/v1/chat/completions` | Chat (streaming + non-streaming) |
| POST | `/v1/embeddings` | Embeddings (string or list of strings) |
| GET | `/v1/node/status` | Node status |
| GET | `/v1/node/peers` | Connected peers |
| POST | `/v1/node/models/load` | Load a model |
| POST | `/v1/node/models/download` | Install a model (Hugging Face, or any URL) |
| POST | `/v1/node/federation/invite` | Create network invite |
| POST | `/v1/node/federation/join` | Join a network |

See [API docs](https://docs.mycellm.dev/api/overview/) for the full reference.

### Installing a model from somewhere other than Hugging Face

A fleet often needs a model the Hub doesn't have — a private fine-tune, or
anything an air-gapped network has to stage itself. `/v1/node/models/download`
takes a URL instead of a `repo`/`filename` pair:

```bash
# Single file (GGUF) — `filename` is optional; it defaults to the URL's last path component
curl -X POST localhost:8420/v1/node/models/download \
  -H "Authorization: Bearer $MYCELLM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"url": "https://models.example.org/my-finetune-Q4_K_M.gguf",
       "sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
       "filename": "my-finetune-Q4_K_M.gguf"}'

# MLX directory — many files, so pass `files`; `name` is the directory it publishes as
curl -X POST localhost:8420/v1/node/models/download \
  -H "Authorization: Bearer $MYCELLM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"name": "my-finetune-mlx", "files": [
        {"path": "config.json",       "url": "https://…/config.json",       "sha256": "…"},
        {"path": "model.safetensors", "url": "https://…/model.safetensors", "sha256": "…", "size": 4128},
        {"path": "tokenizer.json",    "url": "https://…/tokenizer.json",    "sha256": "…"}]}'
```

A manifest must include `config.json` and at least one `.safetensors` file — a
directory missing either is refused up front rather than published as something
the model picker offers and the engine cannot load.

`https` and a `sha256` per file are **required**, and the digest is verified as
each file lands — a mismatch fails the install and deletes the staged bytes.
Files stage under `.staging/` and the model is published by rename, so an
interrupted install never leaves a half-written model that looks loadable. The
same request shape works against an iOS node.

## Private Networks

Create a private network for your team, lab, or organization:

```bash
# On the bootstrap node
mycellm init --bootstrap --name "my-org"

# Generate an invite
mycellm network invite --max-uses 10

# On member nodes
mycellm network join mcl_invite_eyJ...
```

## Contributing

mycellm is open source under the Apache 2.0 license.

```bash
git clone https://github.com/mycellm/mycellm
cd mycellm
pip install -e ".[dev]"
pytest
```

## Built with AI

This project was developed in collaboration with [Claude Code](https://claude.ai/code) by Anthropic. Claude served as a pair-programming partner throughout architecture design, implementation, and testing. All technical decisions, project direction, and code review are my own.

## Credits

Built by [Michael Gifford-Santos](https://github.com/mijkal).

- **AI pair programming**: [Claude Code](https://claude.ai/code) by Anthropic
- **Protocol**: QUIC + CBOR + Ed25519
- **Inference**: [llama.cpp](https://github.com/ggerganov/llama.cpp) by Georgi Gerganov; [MLX](https://github.com/ml-explore/mlx) + [mlx-lm](https://github.com/ml-explore/mlx-lm) by Apple; [mlx-embeddings](https://github.com/Blaizzy/mlx-embeddings) by Prince Canuma
- **Design references**: [oMLX](https://github.com/jundot/omlx) (batching engine, calibration, memory-pressure recovery, streaming correctness) and [turbo-fieldfare](https://github.com/drumih/turbo-fieldfare) (verified downloads) — see [NOTICE](NOTICE)
- **DHT**: [kademlia](https://github.com/bmuller/kademlia) by Brian Muller
- **iOS inference**: [llama.swift](https://github.com/mattt/llama.swift) by Mattt

## License

Apache 2.0 — see [LICENSE](LICENSE).

"mycellm" and the mycellm logo are trademarks of Michael Gifford-Santos.
See [TRADEMARK.md](TRADEMARK.md) for usage guidelines.

---

<p align="center">
  <sub>mycellm_ — /my·SELL·em/ — mycelium + LLM</sub>
</p>

</details>
