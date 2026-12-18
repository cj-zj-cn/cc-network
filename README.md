# CC Network · Windows 模型大厅

**[下载 Windows x64 便携包](https://github.com/cj-zj-cn/cc-network/releases/download/v0.1.1-windows.1/CC-Network-Windows-x64.zip)** · [SHA-256](https://github.com/cj-zj-cn/cc-network/releases/download/v0.1.1-windows.1/CC-Network-Windows-x64.zip.sha256) · [发布说明](https://github.com/cj-zj-cn/cc-network/releases/tag/v0.1.1-windows.1) · [操作手册](WINDOWS.md) · [14B 模型校验](#准备-14b-模型)

CC Network 让多台 Windows 电脑分担同一个模型的计算。每台电脑保留完整的 GGUF，只把分配到的层加载到显卡。打开大厅可以查看模型和在线算力汇总。点 **开始共享** 后，客户端才会登记本机算力。

> **v0.1.1-windows.1 · P2P 自动汇合测试版**
> 修复了勾选「共享时提供发现和助连」时，多台电脑可能各自只看到自己的问题。客户端在等待期间会继续寻找同一模型的伙伴，优先在已验证、已有伙伴的公共入口汇合。正在运行的推理不会因切换目录而中断。请更新参与计算的 Windows 客户端，现有 Docker 发现节点无需为此升级。

![Windows 模型大厅中的模型列表和本机显存预算](docs/screenshots/windows-model-hall.png)

## 第一次使用

1. 从 [Releases](https://github.com/cj-zj-cn/cc-network/releases/tag/v0.1.1-windows.1) 下载 `CC-Network-Windows-x64.zip` 和同名的 `.sha256` 文件，按[校验步骤](WINDOWS.md#下载与启动)核对后再解压。ZIP 是 GitHub Actions 构建的便携客户端，模型需要另行下载或加载。
2. 将 ZIP 完整解压到新文件夹，保留与 `CC-Network.exe` 同级的 `cc-nodes.json`、`runtime` 和 `split`。程序尚未签名。双击 `CC-Network.exe` 打开 **模型大厅**。
3. 在 **全球模型** 搜索 `14B`，选中 Qwen2.5-14B-Instruct，点 **下载模型**。在 **下载管理** 确认保存目录，点 **开始下载**。其他规格可点 **查看来源**。已有完整的 Qwen2 文本模型 GGUF 时，直接在 **本机模型** 点 **加载本地模型**。
4. 双击模型或选中后点 **使用模型**，查看连接状态。已识别的本机 Ollama 聊天模型可单独选择 **本机试聊**。下载 GGUF 不会自动将它安装到 Ollama。

显存滑块默认取当前空闲显存的 **85%**，可在 **1%–100%** 之间调整。点 **开始共享** 会记住比例并授权参与这个模型的公共推理。程序在匹配和校验完成后加载分配给本机的层。

## 通过公网共同运行 14B

![共享推理页面和可选的公共节点设置](docs/screenshots/windows-sharing.png)

1. 在两台或更多电脑上运行同一版客户端，下载或加载 `Qwen2.5-14B-Instruct-Q4_K_M.gguf`。确认各台电脑的模型 SHA-256 一致。
2. 各台电脑调整显存比例并点击 **开始共享**。使用默认的 **节点协商** 模式，无需手动交换 IP、端口或配对码。可以保持勾选 **共享时提供发现和助连**。
3. 点 **返回大厅** 查看[在线节点](WINDOWS.md#返回大厅看在线节点)。后台共享会继续。每条路径至少需要两台电脑，合计覆盖 **48 层**。例如两台最多可承担 33 层和 16 层时，可以分配为 33 层和 15 层。也可以由三台各承担 16 层。
4. 回到 **共享推理**，等到 **联合试算通过** 后再轮流提问。点 **停止共享** 会中断当前路径、释放本机资源。

**首次连接**需要一个共同可达的入口。客户端会验证随包清单和本机缓存，已知入口均不可用时尝试从 GitHub 读取[公开清单](discovery/seeds-v1.json)。看到「已验证 1 个 DHT 节点」表示已验证一个发现服务。要确认有几台电脑正在共享同一个模型，请查看大厅下方的 **在线节点**。显存不足时也能看到同池伙伴，但无法凑齐所有层时不会开始推理。

**提供发现服务是可选的。** 右侧默认勾选「共享时提供发现和助连」。点 **开始共享** 后，客户端优先使用网卡上的公网 IPv4，必要时向路由器申请临时映射 UDP 47681。请仅在有权限的网络上启用。取消勾选或映射失败仍可主动连接。随共享开启的服务会在共享结束时停止。中继会使用带宽，可在 **共享推理** 里关闭。

**愿意提供首批入口的志愿者** 可单独启动发现节点，手动复制公网 IP、UDP 端口和公钥摘要交给维护者审核。客户端不会自动提交地址到 GitHub。普通用户无需复制条目、交换邀请码或重新打包。[节点发现与 UPnP 排查](WINDOWS.md#upnp-提示怎么处理)

两台 Windows 电脑都在运营商 NAT 后面时，可以用一台公网 Linux 服务器做发现与加密中继。

**隐私提示**　参与者可能看到同一算力池中其他电脑的公网 IP、端口、GPU 型号和显存预算。会话通过加密通道交换推理数据，客户端不传 GGUF，也不把推理引擎 RPC 放到公网。计算伙伴可能接触问题、回答或中间数据。请仅在可信测试环境使用，不要输入敏感信息。

## 用 Docker 一键运行 Linux 发现与中继节点

在公网 **Linux x86-64** 服务器上安装 Docker，并在主机防火墙和云安全组放行入站 **UDP 47681**。这条命令会自动拉取镜像、创建数据卷并启动节点，无需 GPU 或模型文件。 [Docker Hub 镜像](https://hub.docker.com/r/keol/cc-node)

```bash
docker run -d --pull always --name cc-node --restart unless-stopped -p 47681:47681/udp \
  --mount source=cc-node-data,target=/data \
  keol/cc-node:latest
```

容器监听 `0.0.0.0:47681`，启动时通过 HTTPS 查询出口 IPv4，再把它写入节点清单。如果入口地址与出口不同，或服务器无法访问查询服务，在镜像名后加 `--public-ipv4 SERVER_PUBLIC_IPV4`。出口查询只提供地址，入站还需要有实际可达的公网 IP 和 UDP 转发。重建容器时沿用 `cc-node-data` 卷即可保留节点身份。 [公网 IP 查询服务](https://www.ipify.org/)

```bash
docker logs cc-node
docker cp cc-node:/data/cc-nodes.json ./cc-nodes.json
```

将生成的 `cc-nodes.json` 交给维护者。维护者从外网验证节点的 UDP 可达性和公钥摘要后，将通过验证的条目加入 `codex/windows-cc-v01` 分支的[首批节点清单](discovery/seeds-v1.json)。普通 Windows 用户直接点 **开始共享** 即可自动发现。私下测试时，可以把 `cc-nodes.json` 放在测试客户端的 `CC-Network.exe` 同目录。 [Linux 部署与原生启动](docs/linux-cc-node.md)

从源码构建镜像，可在仓库根目录运行 `docker build -f docker/cc-node.Dockerfile -t cc-node:local .`，再用 `cc-node:local` 替换启动命令里的 Docker Hub 镜像名，并去掉 `--pull always`。

## 准备 14B 模型

建议预留 **20 GB** 磁盘空间。点 **开始下载** 后，程序会从 Qwen 的 [ModelScope](https://modelscope.cn/models/Qwen/Qwen2.5-14B-Instruct-GGUF/files) 或 [Hugging Face](https://huggingface.co/Qwen/Qwen2.5-14B-Instruct-GGUF/tree/main) 仓库下载 Q4_K_M 的三个分片，逐一校验 SHA-256，自动合并并再次校验。取消后在同一目录重新下载可复用已通过校验的分片，未完成的分片会从头下载。

### 手动下载与校验（可选）

自动下载成功后可跳过本节。手动操作时，在 `CC-Network.exe` 旁新建空的 `Models` 文件夹，将下表中的三个分片放进去并保留原名。

| 分片下载 | 字节数 | 本次实测版本的 SHA-256 |
| --- | ---: | --- |
| [1 / 3](https://modelscope.cn/models/Qwen/Qwen2.5-14B-Instruct-GGUF/resolve/master/qwen2.5-14b-instruct-q4_k_m-00001-of-00003.gguf) | 3,991,999,872 | `a09ea5e7b1eafb1b30b241726c3cc3c905c96f14ad41e246ffa5f44e53904f68` |
| [2 / 3](https://modelscope.cn/models/Qwen/Qwen2.5-14B-Instruct-GGUF/resolve/master/qwen2.5-14b-instruct-q4_k_m-00002-of-00003.gguf) | 3,989,373,504 | `21b9457d079680d284e90ef69607c4b2d8ef64a09d4729cb7b5e1357bdba41ae` |
| [3 / 3](https://modelscope.cn/models/Qwen/Qwen2.5-14B-Instruct-GGUF/resolve/master/qwen2.5-14b-instruct-q4_k_m-00003-of-00003.gguf) | 1,006,737,120 | `c8d37006760a387a35216e070e6664d7da927f10be8eb870fef2e3d4833d9976` |

在 **EXE 所在文件夹** 打开 PowerShell，先逐一核对三份摘要。仓库内容可能更新，若不符请先检查来源和版本。

```powershell
Get-FileHash .\Models\qwen2.5-14b-instruct-q4_k_m-*-of-00003.gguf -Algorithm SHA256
```

全部一致后，使用随包附带的 [b13304 合并工具](https://github.com/ggml-org/llama.cpp/blob/b13304/tools/gguf-split/README.md)。指定第一片即可，工具会自动读取后两片。

```powershell
.\runtime\llama-gguf-split.exe --merge .\Models\qwen2.5-14b-instruct-q4_k_m-00001-of-00003.gguf .\Models\Qwen2.5-14B-Instruct-Q4_K_M.gguf
if ($LASTEXITCODE) { throw 'GGUF merge failed' }
Get-FileHash .\Models\Qwen2.5-14B-Instruct-Q4_K_M.gguf -Algorithm SHA256
```

合并后的 `Qwen2.5-14B-Instruct-Q4_K_M.gguf` 应为 **8,988,110,272 字节**，SHA-256 为 `f80eeedb22b52cfaca9e33551d07322e32ebb8a3fc4176c56c047034e6d9cd1a`。确认一致后点 **加载本地模型**，选择合并后的单文件。仅凭文件名和量化规格无法确认文件内容。

## 开发者资料

模型大厅已集成自动分层。旧版手动分层和私网大厅保留[命令行回归测试入口](WINDOWS.md#开发者回归测试)。[原生分层实测记录](docs/windows-native-validation.md) 说明了本机实验条件与限制。

[Windows 构建与验证](WINDOWS.md#源码构建与自检) · [分层引擎源码](https://github.com/cj-zj-cn/llama.cpp/tree/363983d1eeab3d134434caf6c4e99fdd4eae8b8f/examples/cc-split) · [llama.cpp MIT 许可](llama-b13304-LICENSE.txt) · [CC Inference 项目](https://github.com/cj-zj-cn/cc-inference)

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
