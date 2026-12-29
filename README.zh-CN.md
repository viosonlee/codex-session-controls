# Codex Session Controls

[English](README.md) · **简体中文**　|　[安装排障](docs/setup.md) · [命令速查](docs/commands.md) · [自动交接](docs/handoff.md) · [历史查询](docs/history.md) · [更新记录](CHANGELOG.md)

在 Codex 里查看会话还剩多少预算，找回之前执行过的命令和结果，把未完成的任务交给新会话。
工具通过本地 Hook 工作，使用 Python 3.10 及以上版本和 SQLite，运行时无需第三方 Python 包。

| 想做什么 | 在 Codex 输入框中发送 |
| --- | --- |
| 查看 Token、轮数、估算请求次数和交接余量 | `:cs handoff status` |
| 统计消息、快照、召回查询和实际注入次数 | `:cs recall stats` |
| 查看历史事件数量、索引覆盖和不可用记录 | `:cs history stats` |
| 查找之前失败的命令 | `:cs history errors` |
| 固定本会话的工作规则 | `:cs rule add 提交前先运行测试` |
| 保存一份可用于恢复上下文的快照 | `:cs snapshot` |
| 预览可以复制给新会话的交接稿 | `:cs handoff show` |

## 快速开始

先查看[本地数据与隐私说明](SECURITY.md)。在装有 Python 和 Codex 的电脑上，打开终端执行以下命令。
如果已经有项目源码，在项目根目录执行最后两行即可。

```sh
git clone https://github.com/viosonlee/codex-session-controls.git
cd codex-session-controls
python3 -m codex_session_controls.cli install
python3 -m codex_session_controls.cli doctor
```

1. 确认诊断结果包含 `missing hooks: none`。Hook 使用绝对路径，安装后请保留项目目录和 Python 解释器。
2. 打开 Codex CLI，输入 `/hooks`，逐项查看并信任这 7 个 Hook。
3. 在 **Codex 对话输入框**中单独发送 `:cs help`。返回内容以 `[cs]` 开头，就说明本地拦截成功。

`:cs` 命令成功被拦截时，无需发起模型请求。桌面应用和 IDE 能否使用这些命令，取决于当前会话是否执行本地 `UserPromptSubmit` Hook 并展示结果。项目尚未逐一实测这些客户端。若模型直接回答了命令，请先看[排障指南](docs/setup.md#troubleshooting)。

**版本说明**　[0.4.0](CHANGELOG.md#040) 新增按模型名前缀自动开启交接、`handoff auto` 和请求次数预算。可通过 `:cs help` 核对当前支持的命令。

## 从一次任务开始

假设你让 Codex 修复数据库迁移问题，想确认哪次复测通过了。下面每行都是一条独立命令。

```text
:cs history ask 数据库迁移为什么失败，复测通过了吗？
:cs history search test_migrate
:cs handoff status
```

前两条命令用于定位证据。用返回的事件编号执行 `:cs history show 3`，将示例中的 `3` 换成实际编号。分别核对命令和对应结果，再判断是否通过。

最后一条命令显示交接状态。以下示例使用默认配置，工具已识别出模型名称。

```text
[cs] handoff: off
handoff mode: auto
model prefix: unset
model: demo-large
automatic match: no
```

### 什么时候会自动交接

新会话默认使用 `auto` 模式，内置前缀列表为空，自动交接关闭。可自行设置一个或多个模型名前缀。模型名以其中**任意一个**开头就开启监控，匹配区分大小写，供应商不限。达到下方任一用量触发点后才会请求交接。

| 作用范围 | 单个前缀 | 多个前缀 | 清空列表 |
| --- | --- | --- | --- |
| 当前会话 | `:cs handoff config model-prefix demo-` | `:cs handoff config model-prefix demo-,Lab/` | `:cs handoff config model-prefix ""` |
| 以后新建的会话 | `:cs default handoff model-prefix demo-` | `:cs default handoff model-prefix demo-,Lab/` | `:cs default handoff model-prefix ""` |

多个前缀用英文逗号分隔，不加空格。`demo-,Lab/` 可以匹配 `demo-large` 和 `Lab/small`，不会匹配 `Demo-large` 或 `other/demo-large`。每次设置都会替换整个列表，重复项会合并。`demo-,,Lab/` 这样的空项会导致整次修改被拒绝。

修改默认值只影响新会话。用 `:cs default` 检查默认值，用 `:cs handoff status` 检查当前会话。若 `handoff mode` 显示 `manual`，设置列表后再发送 `:cs handoff auto` 恢复按模型名判断。前缀以明文保存在本地，分享状态输出前请检查模型名和前缀。

开启后，工具会监控以下三项用量。

| 指标 | 默认上限 | 预留 | 默认触发点 |
| --- | ---: | ---: | ---: |
| 上下文 Token | 250,000 | 12,000 | 238,000，模型窗口较小时会提前 |
| 已完成轮数 | 90 | 1 | 89 |
| 估算模型请求次数 | 100 | 10 | 90 |

任何一项达到触发点后，工具会在下一个符合条件的回复结束时请求交接。一次对话可能产生多次模型请求，本地计数与服务端可能不同。

- `:cs handoff on` 和 `:cs handoff off` 手动固定当前会话的开关。`:cs handoff auto` 恢复按模型名判断。
- `:cs handoff now` 排队请求一次交接。先让 Codex 完成下一次正常回复，再核对生成的 `SESSION_HANDOFF`，手动复制到新会话。
- 如果没能完成交接，先用 `:cs handoff status` 查状态和草稿路径，再用 `:cs handoff show` 取回可复制版本。详见[交接与恢复](docs/handoff.md)。

### 哪些内容会保留

新会话默认采用 `hybrid 75 80 keep 20`，每 75 条助手回复或上下文占用达到 80% 时创建本地快照。原生上下文压缩时机由 Codex 决定。

- `:cs recall off` 关闭自动召回。录制和固定规则仍然有效。
- `:cs off` 暂停本地消息录制、快照和上下文注入。已启用的交接监控仍可继续。用 `:cs hybrid 75 80 keep 20` 恢复默认快照策略。
- 默认数据目录是 `~/.codex/session-controls/`。会话消息以明文存储，自动召回的片段、规则和交接材料可能进入模型上下文。归档默认关闭。
- 复制交接稿不会授权新会话读取旧历史。单独授权会持续覆盖指定来源已索引的记录和后续新增记录，直到撤销。用 `:cs history sessions` 查看权限，用 `:cs history revoke A` 撤销，`A` 需替换为完整来源会话 ID。

## 常见问题

**可以在另一台电脑安装吗？** 可以。在目标电脑上重新运行安装步骤并检查 Hook 信任状态。直接复制 `hooks.json` 会带上旧电脑的路径，安装也不会自动同步会话和授权。详见[安装、升级与卸载](docs/setup.md)。

**在普通终端怎么查状态？** 在项目根目录运行下面的命令。`current` 需要当前环境已有 `CODEX_THREAD_ID`。从独立终端操作自己管理的会话时，可用 `command SESSION_ID` 替换 `current` 并填入完整 ID。

```sh
python3 -m codex_session_controls.cli current handoff status
```

**可以用自然语言吗？** 仓库附带[交接设置技能](.agents/skills/codex-session-handoff/SKILL.md)和[历史召回技能](.agents/skills/codex-history-recall/SKILL.md)。在项目内可发送 `$codex-session-handoff 当前自动交接开启了吗？`。

## 更多资料

[命令速查](docs/commands.md) · [历史授权与只读 MCP](docs/history.md) · [中文实现笔记](docs/history-recall-plan.md) · [安全与隐私](SECURITY.md) · [参与贡献](CONTRIBUTING.md) · [更新记录](CHANGELOG.md)

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
