# CC Network · Windows 本机体验

这个版本在本机运行一次问答，也可以单独核对一笔测试订单。它不会把显卡开放给其他用户，不需要钱包，不收取 CC，不保存对话。

## 第一次使用

1. 在 Windows x64 上解压完整的便携包。双击 **CC-Network.exe** 即可打开窗口。该程序未做代码签名。
2. 点击左下角 **账本自检**。即使没有显卡和模型，也能验证订单计算。程序用临时 SQLite 文件预留 0.006 CC、支付 0.004 CC、退回 0.002 CC，然后重新打开文件并重试同一个订单，最后清理该文件。
3. 要体验回答，请在 [Ollama](https://ollama.com/download/windows) 中启动并下载一个适合本机的聊天模型。已安装模型的用户可直接点击 **刷新模型**。本机测试用的是 `qwen2.5:3b`。
4. 选择模型，在下方输入问题，按 **Ctrl + Enter**。首次加载可能要多等一会儿。每次提问独立，回答下方的输入与输出数量来自后端报告。

程序只访问本机 `127.0.0.1:11434`，过滤带有云端标记的模型。确认 Ollama 本身使用本地模型。关闭窗口后，原有 Ollama 服务仍按用户的设置运行。

| 现象 | 处理方式 |
| --- | --- |
| 找不到模型 | 启动本机 Ollama 并下载聊天模型，点击「刷新模型」 |
| 生成失败 | 先在 Ollama 里试同一个模型。显存不足时选用更小的模型 |
| 只有源代码 | 使用下方的源码入口，或者从 Windows 构建任务获取便携包 |

## 源码运行与构建

源码入口需要带 Tk 的 Python 3.11 或更高版本。双击 `Start-CC.cmd`，若已有本地构建则优先打开它，否则在项目目录检测或创建虚拟环境，并按需安装 HTTP 客户端。首次安装依赖需要联网。

在仓库根目录使用 PowerShell 构建或检查。以下命令使用与本机验证相同的 Python 版本系列。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,training]" pillow pyinstaller
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts\build_windows.py
```

构建结果位于 `dist\CC-Network.exe`。以 `--check report.json` 启动时，程序在后台初始化窗口、运行账本自检并将结果写入一个新文件。加上 `--model qwen2.5:3b` 还会请求本机模型完成一次计算。报告文件名必须尚未存在。

## 开发边界

- 桌面版复用项目的流式推理客户端，不启动网络监听。普通用户无需运行上游的 `mycellm init`。该命令默认加入上游公共网络。
- 完整的节点服务可在源码环境中用两个临时身份验证。回环测试与三节点启动、故障恢复测试见 `tests/integration`、`tests/e2e`。端到端测试给子进程分配临时配置目录，并设置 `MYCELLM_NAT_DISCOVERY_ENABLED=false` 关闭公共 STUN 探测。多机公网运行及生产结算尚未验收。
- [CCLedger](src/mycellm/accounting/cc_ledger.py) 供单一可信结算方做本地实验。它按 12 位小数使用整数计算，按输入和输出分别计价。报价校验、身份和时钟由调用方提供。到期退款由调用方触发 `expire()` 或访问到期订单时执行。
- 上游 tracker 的积分和 CC 测试账本分开。相同网络、订单号和签名内容的回执重试会返回首次结算时的余额，标记为 `replay`，不会重复计费。相同订单号下的内容变更会返回 `conflict`。新增的去重记录只覆盖升级后登记的回执，旧回执不含完整的网络与订单索引。不要将历史回执直接重放到升级后的系统。
- 修改自 [mycellm](https://github.com/mycellm/mycellm) v0.8.0。保留 [Apache 2.0](LICENSE) 与 [NOTICE](NOTICE)。CC Network 是独立分支。
