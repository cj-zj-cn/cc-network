# CC Network · 两台 Windows 电脑一起运行大模型

**[下载 Windows x64 便携包](https://github.com/cj-zj-cn/cc-network/actions/workflows/windows.yml?query=branch%3Acodex%2Fwindows-cc-v01)** · [准备 14B 模型](#准备-14b-模型) · [双人操作与排查](WINDOWS.md) · [实测记录](docs/windows-native-validation.md)

点 **原生双机推理**，两台电脑就能分工计算同一个模型。A 算前几层，B 接着算到最后。**两边各自准备内容完全相同的 GGUF 文件**，推理时只交换中间结果、必要的问答和控制信息，不传模型权重。两个人都能提问，轮流使用。

无需安装 VPN 或 Ollama。能直连时只需两台电脑。若两地网络都限制入站连接，还需一台双方都能访问、自愿提供助连的 CC 节点。客户端不内置公共中继，也不能保证所有网络都能连通。

> **开发测试版**　已在一张显卡上用两个进程分层运行 3B。14B 的本机对照用到了 CPU，**两台 Windows 电脑跨互联网运行 14B 仍待实测**。仅邀请信任的人，伙伴可能接触输入、输出和中间数据。请勿输入敏感信息。

## 两边先准备好

1. 登录 GitHub，打开上方构建列表，在 `codex/windows-cc-v01` 分支选择最新成功的原生版构建，点 **Artifacts → CC-Network-Windows-x64**。也可由一人私下转发相同的原始 ZIP。**Code → Download ZIP** 只有源码。
2. 两边在 Windows x64 上各自解压到新文件夹，保留 `CC-Network.exe` 同级的 `runtime` 和 `split`。程序未签名。双击 EXE，点窗口顶部的 **原生双机推理**。找不到这个按钮或 `split\cc-split.exe` 时，请检查是否下载了旧版。
3. 两边各需一张支持 Vulkan 的独立显卡和一份本地单文件 GGUF。先从 Qwen2.5 Instruct 文本模型开始。已有相同文件可直接选择，缺少模型请按下方步骤[下载并合并](#准备-14b-模型)。

## 两台电脑怎么连

| 网络情况 | 创建邀请前的设置 |
| --- | --- |
| 同一可信局域网 | 两边勾选 **允许局域网 / 本机**。A 选择自己的局域网 IP，助连码留空。 |
| 异地，B 可以直接访问 A | A 选本机已有、B 能通过 UDP 访问的公网地址，助连码留空。若仅 B 可达，可交换角色。 |
| 异地，双方都在路由器后且无法直连 | 向[自愿助连的第三台电脑](WINDOWS.md#如何提供助连)索取助连码。使用公网 IPv4 助连时，A 填 `0.0.0.0` 和助连码。两边勾选 **允许加密中继**，打洞失败时才会走中继。 |

**A 创建。** 点 **选择 GGUF**，设置 **A 承担前几层**。点 **A 创建一次性邀请 → 复制**，把邀请私发给 B。每份邀请限用一次，10 分钟有效。

**B 加入。** 将邀请粘贴到 **复制** 按钮左侧的框，点 **B 粘贴邀请后加入**。两人查看顶部连接方式，再通过可信通话核对 **20 位配对指纹**。双方各自输入对方读出的指纹，点 **确认伙伴**。不一致就停止。

**双方授权。** B 点 **选择 GGUF** 选自己的文件。两人核对 **本机 SHA-256** 与 **约定 SHA-256** 完全一致，检查层段与空闲显存，各自点 **确认共享显卡**。待 **双端试算通过** 后，任一方可输入问题，点 **提问**。结束时点 **停止并断开**。断线后要重新邀请，不会自动换成单机回答。

![A 在原生双机推理中离线选好 14B 文件，预览 A 算第 1–18 层、B 算第 19–48 层](docs/screenshots/windows-native-14b.png)

上图只展示 A 的离线估算。`127.0.0.1` 仅供本机自测。图中的 48 层按 18 + 30 分配，A 预计需约 4.6 GiB 空闲显存，B 约 6.62 GiB。请预留余量，以两端实际试算为准。

## 准备 14B 模型

**A 和 B 各做一次。** 在各自的 `CC-Network.exe` 旁新建 `Models` 文件夹，下载 [Qwen 官方 ModelScope 仓库](https://modelscope.cn/models/Qwen/Qwen2.5-14B-Instruct-GGUF/files) 的 Qwen2.5-14B-Instruct Q4_K_M 三个分片，放进 `Models` 并保留原名。分片和合并文件会同时占用磁盘，建议每台先留出 20 GB。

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

两边都选合并后的 `Qwen2.5-14B-Instruct-Q4_K_M.gguf`，不能单选分片。参考文件为 **8,988,110,272 字节**，SHA-256 为 `f80eeedb22b52cfaca9e33551d07322e32ebb8a3fc4176c56c047034e6d9cd1a`。同名、同量化的其他文件也可能有不同摘要。

## 其他入口与源码

主窗口的 **创建私有小组** 属于旧版私网大厅，邀请与原生模式互不通用。旧版涉及权重传输和[底层 RPC](https://github.com/ggml-org/llama.cpp/blob/b13304/tools/rpc/README.md)，仅限可信隔离私网。请勿公开 RPC 端口、关闭防火墙或设置路由器端口转发。原生模式不提供 CC 结算或收益。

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
