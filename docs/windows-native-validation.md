# Windows 原生分层验证记录

2026-12-15，Windows 11，单张 NVIDIA GeForce RTX 3050，6 GiB 专用显存。第二台物理机未上线。**已验证本机跨进程分层，还没有两台 Windows 电脑跨互联网运行 14B 的实测结论。**

使用 [b13304 的分层引擎 Fork](https://github.com/cj-zj-cn/llama.cpp/tree/363983d1eeab3d134434caf6c4e99fdd4eae8b8f/examples/cc-split)，2048 token 上下文，Q4_K_M 单文件 GGUF，贪心采样。前段产生 FP16 隐藏状态，末段计算输出并返回下一个 token 编号。两端独立打开本地文件。每个工作进程通过本地管道通信，无监听端口。

## 真实模型结果

| 测试 | 计算分配 | 结果 |
| --- | --- | --- |
| 3B，整模与双进程对照 | 18 + 18，共用一张显卡 | 算术题答案均为 42，传送 135,168 字节的隐藏状态 |
| 3B，原生客户端双向提问 | 18 + 18，共用一张显卡 | 两个桌面窗口分别得到 42、31。应用自检在直连、打洞、加密中继三种回环路径均通过双向提问和生成中断测试 |
| 3B，非对称分层 | 13 + 23，共用一张显卡 | 中文列出星期一到星期日，清空缓存后处理 189 token 输入，两次 token 序列均与整模一致 |
| 14B，离线数值对照 | 18 + 30，两段均使用 CPU | 算术题答案与整模一致 |
| 14B，两个独立身份，加密中继 | 前 18 层用 Vulkan，后 30 层用 CPU | 各自核对文件并加载，输出 42。层间共传 337,920 字节，不含加密、控制和返回消息 |
| 14B，显存不足 | 尝试把后 30 层放在本机 6 GiB 显卡 | 引擎在分配前拒绝，未自动改用 CPU |

CPU 只用于开发者对照实验。桌面组队要求两端实际用 GPU 执行分配到的 Transformer 层。输入词嵌入查表、分词和采样等辅助操作可使用 CPU。

算术题的输入为 31 个 token，要求只回答 17 + 25。原版引擎返回 42，改造后的整模和分段调用都得到 `[19, 17, -1]`，最后的 -1 表示生成结束。14B 逐步发送的隐藏状态共 33 行，每行 5,120 个 FP16 数。两段分别加载 3,422,109,696 和 5,560,033,280 字节的权重张量，两者合计与完整模型的 8,982,142,976 字节一致。GGUF 文件还包含元数据和对齐空间。单例验证不能保证所有提示词逐字一致，FP16 舍入可能改变预测。

## 可复现的离线检查

先按 [Windows 手册](../WINDOWS.md)准备源码环境、含分层引擎的便携包和模型。在仓库根目录执行，将路径换成实际文件位置。

```powershell
python scripts/check_shard.py "D:\Models\Qwen2.5-3B-Instruct-Q4_K_M.gguf" --exe ".\dist\split\cc-split.exe" --cut 18
python scripts/check_shard.py "D:\Models\Qwen2.5-14B-Instruct-Q4_K_M.gguf" --exe ".\dist\split\cc-split.exe" --cut 18 --cpu
foreach ($route in 'direct','punch','relay') {
    python scripts/check_paired.py "D:\Models\Qwen2.5-3B-Instruct-Q4_K_M.gguf" --cut 18 --route $route
    if ($LASTEXITCODE) { throw "Failed on $route" }
}
python -m pytest tests/cluster/test_peer.py tests/cluster/test_peer_routes.py tests/cluster/test_shard.py tests/cluster/test_split_runtime.py -q -rs
```

前两条命令会分别加载完整参考模型，再启动两个分段进程。请勿在显存不足的机器上移除 14B 对照命令的 `--cpu`。14B 文件 SHA-256 为 `f80eeedb22b52cfaca9e33551d07322e32ebb8a3fc4176c56c047034e6d9cd1a`，3B 文件为 `5ee4f07cdb9beadbbb293e85803c569b01bd37ed059d2715faa7bb405f31caa6`。可在 [README](../README.md) 查看 14B 来源和分片校验方法。

## 网络边界和双机验收

在 IPv4 回环上用两个 Windows 进程、两套设备密钥验证了直接连接、第三个本地服务协调的同端口打洞流程、模拟直连被阻断后的加密中继。三种路径都完成了 5 次双向数据核对。回环不经过真实 NAT。本机操作系统的原始 IPv6 UDP 回环探测未通过，IPv6 地址编码测试已通过，实际 IPv6 连接待验。

真正的双机验收需要两台独立电脑和不同网络。双方分别记录客户端版本、模型摘要、GPU、总显存及空闲显存、分配与实际层数、连接方式、首字时间和生成速度。先完成一次提问，再换另一端提问，最后在生成中途停止一端共享。预期两端都报告连接结束，未完成的回答明确中断，不自动重放。若要证明两张卡各自装不下模型，应选择专用显存都小于模型权重、分段后有足够缓存余量的设备。
