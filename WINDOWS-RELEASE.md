## Windows x64 · 在线模型目录测试版

- 启动大厅会自动更新模型目录，也可以点「刷新目录」。按名称、版本、量化和下载来源搜索。联网失败时会使用最近一次有效目录或内置目录。
- 打开大厅即可查询在线节点数和可用路径数，列表按在线节点数降序排列。每个条目显示版本、量化和下载来源。
- 双击在线节点表头可对 IP、UDP 端口、GPU、显存预算和可承担层数排序。再次双击反转顺序。

### 安装与升级

1. 下载 **CC-Network-Windows-x64.zip** 和对应的 **.sha256** 文件，按[操作手册](https://github.com/cj-zj-cn/cc-network/blob/v0.1.1-windows.2/WINDOWS.md#下载与启动)核对。程序尚未签名，模型文件需另行准备。
2. 退出旧版，将新包完整解压到新目录，运行 `CC-Network.exe`。已有 GGUF 可以继续使用。
3. 升级后，模型条目的增删由[在线目录清单](https://github.com/cj-zj-cn/cc-network/blob/codex/windows-cc-v01/src/mycellm/cluster/models-v1.json)发布。需要共享时，在各台电脑上选用相同的已校验 GGUF。

仅在可信测试环境使用。推理伙伴可能接触问题、回答和中间数据。请勿输入敏感信息。
