# CC Network · Windows 模型大厅操作手册

打开 **模型大厅** 即可搜索、下载和检查模型。大厅没有私人房间，启动时不会对外共享显卡，也不会扣除 CC。

## 下载与启动

1. 登录 GitHub，打开 [Windows x64 构建列表](https://github.com/cj-zj-cn/cc-network/actions/workflows/windows.yml?query=branch%3Acodex%2Fwindows-cc-v01)。在 `codex/windows-cc-v01` 分支最新成功的模型大厅构建中，点 **Artifacts → CC-Network-Windows-x64**。程序尚未签名。可在下载目录运行 `Get-FileHash .\CC-Network-Windows-x64.zip -Algorithm SHA256`，与该次构建的制品摘要核对。
2. 将 ZIP 完整解压到新文件夹，保留 `CC-Network.exe` 同级的 `runtime` 和 `split`。双击 `CC-Network.exe` 进入模型大厅。浏览模型、加载文件和下载模型都无需安装 Python 或 Ollama。

## 找到模型

| 想做什么 | 在大厅里怎么操作 |
| --- | --- |
| 浏览模型 | 在 **全球模型** 搜索型号，例如 `Qwen 14B`。单击选中，双击或点 **使用模型** 查看连接状态。 |
| 使用已有文件 | 在 **本机模型** 点 **加载本地模型**，选择本地磁盘上的完整 `.gguf` 文件。大文件校验需要一些时间。 |
| 下载官方模型 | 选中 Qwen2.5-14B-Instruct，点 **下载模型**。自动下载仅支持该模型的 Q4_K_M 版本。3B、7B、32B 和 72B 可点 **查看来源**。 |
| 查看或取消下载 | 打开 **下载管理**。取消或中断后，再次下载到同一目录，程序会复用校验通过的完整分片，未完成的分片会从头下载。 |

**本地文件要求**　当前支持 Qwen2 文本架构、上下文至少 2048 token 的单文件 GGUF v3。请先把文件完整保存在本机。单个分片、网盘占位文件、符号链接和网络共享路径都不能直接加载。程序通过 SHA-256 识别相同文件，同名但内容不同的文件会分开显示。

### 下载 14B

进入 **下载管理**，确认保存目录后点 **开始下载**。默认目录为 `%USERPROFILE%\Downloads\CC Network\Models`。请选择 NTFS 或 exFAT 本机磁盘，建议预留 **20 GB** 空间供分片和合并文件同时使用。自动模式先试 ModelScope，失败时再试 Hugging Face。程序逐片核对大小和 SHA-256，再用随包工具合并并校验整份文件。

首次打开会在后台校验本机模型，期间仍可浏览。程序会检查下载目录、程序旁的 `Models` 文件夹、曾手动加载的文件和本机 Ollama 的兼容模型。如果新旧便携包解压在同一层目录，程序也会检查旧版 `CC-Network-GEO-Windows-x64\Models`。发现相同的 14B 文件后会显示 **本机已就绪**，可点 **打开目录** 找到它，无需重复下载。

合并后的 `Qwen2.5-14B-Instruct-Q4_K_M.gguf` 为 **8,988,110,272 字节**，SHA-256 为 `f80eeedb22b52cfaca9e33551d07322e32ebb8a3fc4176c56c047034e6d9cd1a`。已有同名文件但校验不符时，程序不会覆盖它。可换一个空目录下载，或按[分片校验与手动合并步骤](https://github.com/cj-zj-cn/cc-network/blob/codex/windows-cc-v01/README.md#准备-14b-模型)检查版本。

### 调整显存预算

滑块取当前空闲显存的 **1%–100%**，默认 **85%**。例如当前空闲 6 GiB，默认预算为 5.1 GiB。程序会扣除共享权重和运行开销，并把上下文缓存计入每层占用，再估算本机能承担的层数。即使调到 100%，仍需留出这些空间。点 **保存显存设置** 可在本机记住比例，不会占用相应显存。

### 查看连接与本机试聊

**全球模型** 使用内置列表。全球节点目录尚未接入，在线人数和可用路径暂时无法查询。**使用模型** 会显示连接状态，当前无法进行公网推理。

如需在本机提问，先启动 [Ollama](https://ollama.com/download/windows)，在 **本机模型** 中选择已识别的 Ollama 聊天模型，点 **使用模型**，再选择 **本机试聊**。回答由本机 Ollama 生成。加载或下载 GGUF 只把文件加入大厅，不会自动将它安装到 Ollama。

---

## 开发者回归测试

以下是旧版功能的测试记录与操作步骤，仅供开发者回归验证。两个入口都需在 EXE 所在目录用 PowerShell 单独启动，不会接入全球模型目录。

| 命令 | 测试范围 |
| --- | --- |
| `.\CC-Network.exe --paired-test` | 原生双机分层推理。以下配对步骤仅适用于此命令。 |
| `.\CC-Network.exe --legacy-lobby` | 旧版私网大厅。仅限互信的隔离私网，涉及权重传输和[底层 RPC 风险](https://github.com/ggml-org/llama.cpp/blob/b13304/tools/rpc/README.md)。切勿公开 RPC 端口、关闭防火墙或设置路由器端口转发。旧版邀请与原生邀请互不通用。 |

### 原生双机测试准备

两位测试者各自使用同一构建的完整便携包，运行 `.\CC-Network.exe --paired-test`。**A** 发邀请，计算模型开头的几层。**B** 加入，计算余下的层。两边都能提问。无需安装 VPN、Python 或 Ollama。客户端没有公共配对服务器，不能保证任意两地都能连通。

> 只与信任的伙伴测试，不要输入敏感信息。两端使用加密连接，计算伙伴仍可能接触问题、回答和中间数据。B 提问时，A 会收到问题原文并返回回答。原生模式不传模型权重。

两边各自在本机准备内容完全相同的 Qwen2 架构单文件 GGUF v3 文本模型。可先用 Qwen2.5-3B-Instruct Q4_K_M 测试，或按[下载 14B](#下载-14b) 的说明准备并核对合并文件。

两人都需要支持 Vulkan 的独立显卡，程序检测第一张 Vulkan 设备。文件放在磁盘上，各自只加载分配到的层和必要的辅助权重。按 14B 的 48 层估算，A 承担第 1–18 层约需 **4.6 GiB 空闲显存**，B 承担第 19–48 层约需 **6.62 GiB 空闲显存**。建议 B 留出约 7 GiB 空闲显存，以实际试算为准。

### 先选连接方式

**无需填写 IP 或端口。** 客户端读取本机的活动网卡和路由，创建邀请时会再次检测。打开组队窗口不会开始监听，也不会共享显卡。

| 使用场景 | A 创建邀请 | B 收到邀请 |
| --- | --- | --- |
| 异地，可直连 | 保留 **异地组队**。若提示需要助连码，可以先交换角色。 | 保留 **异地组队**，复制邀请后加入。 |
| 同一个可信局域网 | 点 **同一局域网**，助连码留空。 | 点 **同一局域网**，再加入。 |
| 异地，双方都不能直连 | 先向[自愿助连的 CC 节点](#如何提供助连)索取助连码，粘贴到 **我来创建** 下方。 | 只需 A 发来的邀请，不用填写助连码。 |

**网络设置** 适合检查自动选择结果。更换网络后可点 **恢复自动选择**。有多张网卡时，可以从下拉框选择本机地址。推荐端口为 **UDP 47681**，已占用时会自动换用可用端口，实际端口由程序处理。自定义端口可填 1024–65535，若被占用会提示恢复自动选择。仅在同一台电脑做测试时，才在 **同一局域网 → 网络设置** 中选择 `127.0.0.1` 或 `::1`。实际 IPv6 连接仍待验证。

本机有公网地址也可能无法接收入站连接。助连码留空时只试直连。使用公网助连码时，程序自动选择与助连节点匹配的地址类型，用同一 UDP 端口尝试打洞。只有双方都允许加密中继，打洞超时后才会尝试转发密文。未内置常驻助连节点，网络禁止所需 UDP 通信时可能无法连接。请勿关闭防火墙或公开底层推理端口。

### 从邀请到提问

1. **A 选层。** 点 **选择 GGUF**，等整份文件校验和显卡检测完成。调整 **A 承担前几层**，让两人各承担至少一层。双方先商量可用显存，层数不合适时需重新邀请。
2. **A 私发邀请。** 点 **创建一次性邀请**，出现等待提示后点 **复制邀请**。将 `CC-P1.` 开头的完整邀请私发给 B。10 分钟内限用一次。请勿公开截图，注意系统剪贴板历史。
3. **B 加入。** 复制邀请，点 **粘贴邀请并加入**。也可以先手动粘贴到 **我有邀请** 下方，程序会优先使用框中的内容。请只使用可信伙伴发来的邀请。窗口顶部会显示 **直连**、**UDP 打洞直连** 或 **CC 加密中继**，旁边是握手往返时间。延迟越高，逐个生成 token 等待的时间通常越长。
4. **双方核对指纹。** 通过可信通话逐位核对 **02 私下核对配对指纹** 下显示的 20 位字符。两人的配对指纹应完全相同，右侧的 **伙伴设备** 编号则分别属于对方。各自在输入框填入对方读出的配对指纹，点 **确认伙伴**。任何一位不符就点 **停止并断开**。
5. **双方授权。** B 点 **选择 GGUF** 选本机文件。两人逐一核对 **本机 SHA-256** 与 **约定 SHA-256**、量化、总层数、各自的层段和显存估算。摘要只能确认文件内容相同，请另行确认文件来源可信。两人各点 **确认共享显卡**。程序复核文件、运行库和剩余显存，加载各自层段并联合试算。
6. **轮流提问。** 看到 **双端试算通过** 后，A 输入“只回答数字，17 加 25 等于几？”，点 **提问** 或按 Ctrl + Enter。等本次完成再由 B 提问。回答完成后显示给提问者。每次提问独立，双方同时提交时 A 优先。
7. **停止。** 任一方点 **停止并断开** 或关闭双机窗口，即可撤销本次共享。断线、超时或计算进程退出会中止会话，未完成的问题不会自动重发或改用单机、CPU 整模、旧协议。重新连接要用新邀请，重新确认指纹和共享。

一次配对最多 **30 分钟、两人合计 32 次提问**。单次限时 5 分钟，问题最多 4096 个 UTF-8 字节，总上下文 2048 token，最多生成 256 token。设备密钥由当前 Windows 用户保护，保存在 `%LOCALAPPDATA%\CC Network\peer`。不要复制或分享这个目录。

### 如何提供助连

仅在需要助连时请第三位自愿参与者操作。这台电脑需已有两边都能访问的 UDP 地址。它只协助会合和按限额转发加密数据，无需模型，也不参与计算。助连者能看到参与端的网络地址和流量特征。

1. 运行 `.\CC-Network.exe --paired-test`，打开 **网络设置**，检查自动选择的地址。异地组队需要可达的公网地址。设置 **并发组**、**每组 MiB** 和 **分钟**，默认是 8 组、每组 256 MiB、60 分钟。
2. 点 **开启助连并生成助连码 → 复制助连码**。将 `CC-H1.` 开头的助连码私发给 A。A 可填 1–4 个相同地址类型的助连码，用空格分隔。客户端选择可用节点并自动选择出站网卡。B 使用 A 随后生成的 `CC-P1.` 邀请。
3. 需要中继时保持窗口在线。流量用尽、时限到达或点 **停止并断开** 会中断依赖此中继的连接。重新开启后需发送新助连码。已打洞直连的两人无需继续使用中继。

### 双机测试常见问题

| 现象 | 检查方法 |
| --- | --- |
| 进入模型大厅，或提示运行库不符 | 检查是否带上 `--paired-test` 启动。两端完整解压同一构建，不要混用旧版 EXE、DLL 或覆盖旧目录。 |
| 邀请失败或超时 | 确认两边选择了相同的组队方式，检查时钟和邀请是否过期或已用。换过网络时，点 **网络设置 → 恢复自动选择**。异地无法直连时确认助连节点在线、配额未满，再创建新邀请。 |
| 提示助连码无效 | `CC-H1.` 助连码交给创建者，`CC-P1.` 邀请交给加入者。请完整复制，勿附加说明文字。 |
| **确认共享显卡** 不可点 | 等双方确认配对指纹，确认已选本机完整文件。文件名相同但摘要不同也会被拒绝。核对两端版本及合并工具，重新选择正确文件。 |
| 显存不足或试算失败 | 检查 Vulkan 驱动和本机空闲显存，关闭占显存的程序。若 B 放不下而 A 有余量，可提高 A 的层数后重新邀请。双方都没有余量时选较小的相同模型。 |
| 连接成功却不能提问 | 配对成功后还需双方授权并通过试算。检查伙伴是否仍在线，上一条问题是否结束，或是否达到配对、提问或助连限额。 |

### 怎么确认两台电脑确实参与了计算

已用一张显卡、两个 3B 分段进程（18 + 18 层）在 IPv4 回环上验证直连、助连打洞流程和加密中继。三条路径都通过双向提问和中途断开测试。[14B 本机对照](https://github.com/cj-zj-cn/cc-network/blob/codex/windows-cc-v01/docs/windows-native-validation.md) 用到了 CPU。**两台物理机跨互联网运行 14B、真实 NAT 打洞和公网中继性能仍待实测。**

双机验收时，记录两台电脑的客户端版本、文件摘要、显卡型号、空闲显存和分配层数。确认双方层段连续覆盖全部层、各自通过试算，任务管理器中各有 `cc-split.exe` 和显存变化。轮流发问，记录连接方式、往返时间和整次回答耗时。仅凭算术题答对无法证明分层。再生成较长回答，途中让 B 停止，核对两边停止、工作进程退出、显存释放和未完成问题未重发。

## 源码构建与自检

普通用户可跳过本节。开发者请使用 [客户端分支 `codex/windows-cc-v01`](https://github.com/cj-zj-cn/cc-network/tree/codex/windows-cc-v01) 的干净工作目录、带 Tk 的 Python 3.12、Git、Visual Studio C++ x64 构建工具、CMake 和 Ninja。在客户端仓库根目录打开 PowerShell。

```powershell
py -3.12 -m venv .venv
$py = '.\.venv\Scripts\python.exe'
& $py -m pip install -e ".[dev,training]" pillow "pyinstaller>=6,<7"
& $py -m ruff check src tests scripts/check_paired.py
& $py -m pytest -q
```

按 [Windows 构建流程](https://github.com/cj-zj-cn/cc-network/blob/codex/windows-cc-v01/.github/workflows/windows.yml) 使用 [分层引擎固定提交](https://github.com/cj-zj-cn/llama.cpp/tree/363983d1eeab3d134434caf6c4e99fdd4eae8b8f/examples/cc-split) 和 [llama.cpp b13304 Windows Vulkan x64](https://github.com/ggml-org/llama.cpp/releases/download/b13304/llama-b13304-bin-win-vulkan-x64.zip)。先把官方 ZIP 下载到 `Downloads`，再在同一个 PowerShell 窗口执行。

```powershell
$zip = "$HOME\Downloads\llama-b13304-bin-win-vulkan-x64.zip"
$sha = 'd1921e88a33f0d43b6a81cfd2703cecb46fa418c3a126834a6bcf7314f21f1ef'
if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $sha) { throw 'Unexpected archive' }
Expand-Archive -LiteralPath $zip -DestinationPath .\cc-ggml -ErrorAction Stop
git clone --branch codex/cc-split-b13304 --single-branch https://github.com/cj-zj-cn/llama.cpp.git cc-engine
if ($LASTEXITCODE) { throw 'Engine checkout failed' }
git -C cc-engine checkout --detach 363983d1eeab3d134434caf6c4e99fdd4eae8b8f
if ($LASTEXITCODE) { throw 'Engine revision unavailable' }
& .\cc-engine\examples\cc-split\build.ps1 -Runtime .\cc-ggml
if ($LASTEXITCODE) { throw 'Worker build failed' }
& $py scripts\build_windows.py --runtime-zip $zip --split-worker .\cc-engine\build-cc-split\cc-split.exe
```

保留 `dist` 中完整的 `runtime`、`split`、许可和说明，不要加入模型、身份密钥或用户配置。`.\dist\CC-Network.exe --check report.json` 运行本地自检，需使用未占用的报告文件名。源码环境默认查找 `dist\runtime` 及同级 `split`，也可将 `CC_RUNTIME_DIR` 指向可信便携包的 `runtime` 目录。运行 `& $py -m mycellm.cc_windows` 可从源码打开模型大厅。

要验证应用层的真实分层计算，准备一块能同时容纳两个 3B 分段进程的显卡，把以下路径换成本机文件。参考样本 SHA-256 为 `5ee4f07cdb9beadbbb293e85803c569b01bd37ed059d2715faa7bb405f31caa6`。

```powershell
$model = 'D:\Models\Qwen2.5-3B-Instruct-Q4_K_M.gguf'
& $py scripts\check_paired.py $model --cut 18 --route direct
& $py scripts\check_paired.py $model --cut 18 --route punch
& $py scripts\check_paired.py $model --cut 18 --route relay
```

脚本在本机用两套临时身份、真实 QUIC 和两个 Vulkan 工作进程，依次验证双向问答与任务中断。三条命令分别测试回环直连、助连打洞流程、加密中继。中继测试只在脚本内部丢弃直连数据包。所有地址限于 `127.0.0.1`，不修改网络配置，也不验证真实 NAT。

本分支基于 [mycellm v0.8.0](https://github.com/mycellm/mycellm/tree/2465f52c86e91b9237ce9fb3a27b8691e82ceab6)，保留 [Apache 2.0](LICENSE) 和 [NOTICE](NOTICE)。运行库随附 llama.cpp MIT 与 LLVM OpenMP 许可。
