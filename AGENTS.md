# xiaotai-sim repository instructions

本仓库是 xiaotai-server 设备协议的消费者，包含 Python 设备模拟器和 Linux C 参考实现。

## 事实来源

- 设备 HTTP / MQTT 协议、字段、错误码和业务流程以 [xiaotai-server](https://github.com/tangeai/xiaotai-server) 的 `thing-connect/api-reference.md`、`thing-connect/device-*.md` 和服务端集成测试为准。本仓库不重新定义协议；发现不一致时先确认服务端契约。
- TiRTC SDK 接口以 `sdk/<平台>/<版本>/include/tirtc/` 头文件为准。预编译 SDK 只作为外部产物使用，除非任务明确要求替换指定版本。
- 修改前先读对应目录的 `README.md`。

## 边界

- 示例用于展示协议和接入流程，不等于量产实现。
- 修改 Linux C 产品适配层时保留 `DeviceAdapterV1` seam；平台、SDK ABI、资源和会话生命周期不得泄漏到业务协议模块。
- 涉及业务互斥、资源抢占、迟到回调或会话代次时，按服务端 `device-session-model.md` 和 `device-session-arbiter.md` 实现。
- 不提交设备凭证（`device_creds.json`）、令牌、证书私钥或生产配置。

## 分支、PR 与发布

- 从最新的 `origin/main` 创建短期分支，经 PR 和 CI 后 Squash 合并。流程参照 [xiaotai 贡献指南](https://github.com/tangeai/xiaotai/blob/main/CONTRIBUTING.md#分支pr-与发布流程)。
- 合并后的收尾包含清理分支。确认 PR 已合并并记录被合并的分支提交，检查本地和远端分支有无后续提交。切回并更新 `main`，清理确认已合入的本地分支、远端分支和失效的远端跟踪引用。Squash 合并以 PR 的合并记录和提交为准。
- 发布已构建的 GitHub Actions 产物时，在 GitHub runner 上校验并转存到 Release。

## 验证

| 改动范围 | 最低验证 |
|---|---|
| Python 模拟器 | 在 `device-sim-py/` 运行 `python -m unittest discover -p 'test_*.py'`；SDK、硬件和媒体场景单独说明 |
| Linux C 参考实现 | 在 `device-sim-c/` 运行 `make WERROR=1 test`；适配接口变化再运行 `make WERROR=1 framework adapter-template-check`；生命周期风险按该目录 README 运行 sanitizer |

报告验证结果时单独列出跳过项和缺失的 SDK、硬件或外部服务。

## 文档

- README 面向使用者与二次开发者，只描述稳定的当前行为、使用步骤、接入约束和故障排查，使用当前时态，不写变更记录口吻。
- 文案精简但不省略操作所需的细节。避免大段落；并列项用表格或列表，有顺序的操作用编号步骤，需要时用 Mermaid 图。同一事实只在一处完整描述，其他位置用链接引用。
- 协议细节链接到 xiaotai-server 文档，不在本仓库复制。
