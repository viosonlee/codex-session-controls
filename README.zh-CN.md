# Codex Session Controls

[English](README.md) · **简体中文**　|　[安装排障](docs/setup.md) · [命令速查](docs/commands.md) · [自动交接](docs/handoff.md) · [历史查询](docs/history.md) · [更新记录](CHANGELOG.md)

在 Codex 里查看会话还剩多少预算，找回之前执行过的命令和结果，把未完成的任务交给新会话。
工具通过本地 Hook 工作，使用 Python 3.10 及以上版本和 SQLite，核心功能只使用 Python 标准库。

| 想做什么 | 在 Codex 输入框中发送 |
| --- | --- |
| 查看 Token、轮数、估算请求次数和交接余量 | `:cs handoff status` |
| 查看上次正常结束时的用户输入、助手正式回复和进度消息数 | `:cs handoff status` 中的 `last stop` |
| 统计消息、快照、召回查询和实际注入次数 | `:cs recall stats` |
| 查看历史事件数量、索引覆盖和不可用记录 | `:cs history stats` |
| 查找之前失败的命令 | `:cs history errors` |
| 固定本会话的工作规则 | `:cs rule add 提交前先运行测试` |
| 保存一份可用于恢复上下文的快照 | `:cs snapshot` |
| 在当前会话每次压缩后提示 Agent 主动核对历史 | `:cs fidelity on` |
| 已经丢失细节时，排队恢复一次 | `:cs fidelity recover` |
| 预览可以复制给新会话的交接稿 | `:cs handoff show` |
| 在同一工作区新建独立会话 | `:cs new` 或 `:cs new 检查最近一次构建` |
| 将已通过校验的正式交接稿发给新会话 | `:cs handoff launch` |
| 检查启动环境或查看最近启动结果 | `:cs launch check` 或 `:cs launch status` |
| 查看插件占用空间和清理策略 | `:cs storage status` |
| 只预览清理计划，不写入文件 | `:cs storage clean --dry-run` |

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
2. 打开 Codex CLI，输入 `/hooks`，逐项审核这 10 个 Hook，只信任你要启用的定义。
3. 在 **Codex 对话输入框**中单独发送 `:cs help`。返回内容以 `[cs]` 开头，就说明本地拦截成功。

`:cs` 命令成功被拦截时，无需发起模型请求。桌面应用和 IDE 能否使用这些命令，取决于当前会话是否执行本地 `UserPromptSubmit` Hook 并展示结果。项目尚未逐一实测这些客户端。若模型直接回答了命令，请先看[排障指南](docs/setup.md#troubleshooting)。

### 升级到 0.7.0

[下载正式版](https://github.com/viosonlee/codex-session-controls/releases/tag/v0.7.0) · [更新说明](CHANGELOG.md#070) · [安装和校验](docs/setup.md#upgrade-to-070)

1. 源码安装请在原目录执行 `git pull --ff-only`，然后用原解释器重新执行上方的 `install` 和 `doctor`。使用 wheel 的用户请在原虚拟环境升级，并运行 `codex-session-controls install` 和 `codex-session-controls doctor`。
2. 在 Codex 中用 `/hooks` 审核新增的 `PostModelRequest`。它让一次性提醒可以在首次进度更新后送达。升级前版本低于 0.6.0 时也请检查 `PreToolUse` 和 `SubagentStop`。
3. 分别发送 `:cs handoff status` 和 `:cs default`，核对当前会话与新会话的设置。已有尝试次数保持不变。新版内置上限为 3 次，包含首次请求。自动启动默认关闭。

### 手动启动和自动接续

`:cs new` 创建空白会话，加上任务文字会立即发送首条消息。新会话默认沿用当前工作目录、模型和思考等级，缺少可靠信息时使用客户端默认值。原会话保留。发送任务和交接稿可能产生费用。

自动启动出厂默认关闭。要在达到交接线后自动接续，先配置下方的模型前缀，再在当前会话发送 `:cs handoff auto-launch auto`。要为以后新建的会话启用，发送 `:cs default handoff auto-launch auto`。两者都沿用各自的交接前缀。只有正式稿保存并校验通过后才会启动，包括通过 `:cs handoff now` 请求的正式稿。

连续自动接续默认最多 3 次。在本机数据目录的 `launch.json`（通常为 `~/.codex/session-controls/launch.json`）中写入 `{"max_auto_depth": 10}`，即可将本机已有会话和新会话的上限改为 10 次。可设为 1 到 10 的整数，缺失或无效时使用默认值。用 `:cs launch status` 查看已接续次数和上限。

- `:cs handoff auto-launch off` 关闭当前会话的自动启动，仍可手动发送 `:cs handoff launch`。`on` 允许任何模型在完成正式交接后自动启动。
- `:cs launch mode auto` 优先使用本机 Paseo，创建前确认不可用时才用原生 Codex。也可选 `paseo` 或 `native`。在 `launch` 前加 `default` 设置新会话的默认方式。
- Paseo 需要 Node.js、带 SDK 的本地 CLI 和可访问的用户套接字。原生方式有任务时后台运行 `codex exec`，用 `codex resume 线程ID` 接回。空白原生会话需要 tmux 或支持的桌面终端。
- Paseo 在创建请求中一并提交首条指令。服务端受理后，即使本地等待超时也能继续启动。用 `:cs launch status` 核对结果。`sent` 表示已确认首条指令开始执行。若出现 `unknown`、`delivery_unknown` 或长期停在 `starting`，先检查目标客户端，避免重复执行。详见[启动与恢复](docs/handoff.md#start-a-new-session)。

#### 确认交接进行到哪一步

先在原会话分别发送 `:cs handoff status` 和 `:cs launch status`。用 `:cs launch check` 可以检查当前环境，检查本身不会创建会话。

| 看到的结果 | 下一步 |
| --- | --- |
| `idle` 且 `pending tokens` 有数值 | 已达到触发点。工具完成后会提示模型收尾，等回复结束时的 `Stop` 请求正式稿。若请求已中断，查看草稿路径和 `:cs handoff show`。 |
| `requested` 或 `manual_required` | 查看尝试次数及错误原因。前者在等正式稿，后者需要人工恢复。复制前用 `:cs handoff show` 核对完整内容。 |
| `delivered` 但没有本次启动记录 | 正式稿已保存。检查自动启动、模型前缀和接续次数。确认尚未启动后，可用 `:cs handoff launch` 手动接续。 |
| 已建会话但首条消息不明确 | 按目标或请求 ID 核对 Paseo 中的首条消息及任务进度。若已有任务在跑，避免重复发送。 |

连续自动接续时，请同时核对[当前会话和新会话的前缀与启动设置](docs/handoff.md#enable-automatic-continuation)。新会话使用自己的默认设置。

### 模型前缀、一次性提示和子代理限制

自动交接、补充用户输入和禁止子代理共用 `handoff.model_prefixes`。内置列表为空，可自行设置。
例如，发送 `:cs default handoff model-prefix demo` 设置新会话，或用 `:cs handoff config model-prefix demo` 设置当前会话。
模型名以小写 `demo` 开头就匹配，包括 `demo-east/model` 和 `demo-new`。仅供应商名称相同不会触发。

- **首次动作后只补一次。** 用户第一次提问后，助手发出进度消息或调用工具时，若仍只有一条用户输入，插件会尝试通过本机客户端发送「注意依照指令推进，有不明白的地方请询问用户」。升级后请重新安装并在 `/hooks` 中审核 `PostModelRequest`。未启用该钩子时，`PostToolUse` 会在工具完成后检查，直接回答时由 `Stop` 兜底。重复回调和后续动作不会重复补发。工具调用和进度消息都不计作正式回复。
- **交接优先。** 达到共享请求触发点或交接已经开始时，暂停补充输入。用 `:cs handoff status` 查看 Magpie 共享用量估算。
- **工具完成后更新请求估算。** 交接监控默认使用 `reply` 模式。普通回复末尾显示当前轮数，以及上次回复结束时的消息数。累计请求估算起初取自上次回复结束时的记录，本轮工具完成后会更新，并标明统计时点。分母是本地交接触发点。生成最终回复还会消耗请求，Stop 钩子会在回复结束后重新核对用量并提示剩余次数。
- 统计会占用少量上下文，不额外请求模型。严格格式、交接稿和交付文件应省略统计。正文没有统计行时，结束提示还会显示完整消息数。若客户端隐藏结束提示，用 `:cs handoff status` 查看 `last stop requests` 和当前用量。缺少的数据会省略。
- 如需保持正文原样，用 `:cs handoff counts hook` 只显示客户端支持的 Stop 提示，用 `:cs handoff counts reply` 恢复正文统计。在 `handoff` 前加 `default` 可设置新会话。详见[显示条件和回退行为](docs/handoff.md#end-of-reply-counts)。
- **匹配时默认禁止派发子代理。** 升级后重新执行安装命令，在 `/hooks` 中审核 `PreToolUse` 和 `SubagentStop`。前者负责拦截派发，后者仅在允许子代理且启用子代理补充任务时工作。等待、查看和停止已有代理仍可用。
- `:cs pirten off` 关闭当前会话的输入补全。`:cs pirten config block-subagents off` 单独解除子代理限制。用 `:cs pirten status` 查看开关，`:cs pirten logs` 查看记录。

发送提示可能增加费用。客户端需支持本机 Paseo 或可接收输入的 Codex app-server。未能确认送达时不会反复发送。每线程尝试上限仍为 16，`CODEX_SESSION_CONTROLS_PIRTEN_REQUIRE_EVIDENCE` 默认值为 `0`。详见[配置和日志](docs/setup.md#pirten-reviews)。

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

### 压缩后如何接着做长任务

如果已经压缩过多次，可以单独发送 `:cs fidelity recover`，再正常发送「继续之前的任务」。插件会在下一次符合条件的提示中附上恢复清单和可用的历史摘录。这个命令只排队一次，不改变自动开关。

希望以后每次压缩都核对时，在当前会话发送 `:cs fidelity on`。用 `:cs fidelity status` 查看开关和排队状态，`:cs fidelity off` 关闭并取消排队。新会话默认关闭。此功能需要启用本地录制和召回，无需开启交接或归档。

插件会优先提供原始目标、用户修正、决策依据、待办和近期工具结果等线索，提示 Agent 通过历史编号主动核实缺失细节。自动选取仅限本会话，受上下文预算和索引覆盖限制。Agent 是否继续查询取决于模型和可用工具。查看[保真模式说明](docs/commands.md#fidelity-after-compaction)了解触发条件和限制。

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

任何一项达到触发点后，插件会在下一个符合条件的回复结束时请求正式交接。长任务中，工具完成时发现 Token 或请求次数达到触发点，插件会尝试保存草稿，并提示模型停止调用工具、简短收尾。两项同时达到时只提示一次。若请求中断、没有触发 `Stop`，可用 `:cs handoff status` 查看草稿路径。一次对话可能产生多次模型请求，本地计数与服务端可能不同。

Magpie 统计默认关闭。需要时在插件数据目录中新建 `magpie.json`，用 `{"providers":["demo-east","demo-west"]}` 这样的格式填写实际共享额度的渠道名。名单独立于模型前缀，仅保存在本机。启用后，插件按共享会话 ID 统计本机 `~/.config/magpie/usage.jsonl` 的请求。主线程与网关记录去重，另计共享额度的子代理请求和上游已返回成功的取消请求。自动审批（Guardian）单列，暂不计入。用 `:cs handoff status` 查看明细。没有网关数据时沿用本地线程估算，设置 `CODEX_SESSION_CONTROLS_MAGPIE_USAGE=0` 可关闭网关日志读取。详见[请求统计](docs/handoff.md#how-usage-is-counted)。

- `:cs handoff on` 和 `:cs handoff off` 手动固定当前会话的开关。`:cs handoff auto` 恢复按模型名判断。
- `:cs handoff now` 排队请求一次交接。先让 Codex 完成下一次正常回复。交接回复的第 10 节可能显示 `[CS_RECALL]`，本机会在保存前根据交接快照填入召回设置、旧会话 ID 和历史引用。用 `:cs handoff show` 查看或复制完整版本。只有正式稿通过校验后才可启动新会话。
- 每份交接稿默认最多尝试 3 次，包含首次请求。生成成功后立即停止重试。已保存的设置继续生效，用 `:cs handoff config attempts 3` 修改当前会话，用 `:cs default handoff attempts 3` 修改新会话默认值。设为 1 可关闭重试。`:cs handoff status` 会显示重试或失败的具体原因。
- 如果没能完成交接，先用 `:cs handoff status` 查状态和草稿路径，再用 `:cs handoff show` 取回可复制版本。详见[交接与恢复](docs/handoff.md)。

### 哪些内容会保留

新会话默认采用 `hybrid 75 80 keep 20`，每 75 条助手回复或上下文占用达到 80% 时创建本地快照。原生上下文压缩时机由 Codex 决定。

- `:cs recall off` 关闭自动召回。录制和固定规则仍然有效。
- `:cs off` 暂停本地消息录制、快照和上下文注入。已启用的交接监控仍可继续。用 `:cs hybrid 75 80 keep 20` 恢复默认快照策略。
- 默认数据目录是 `~/.codex/session-controls/`。会话消息以明文存储，自动召回的片段、规则和交接材料可能进入模型上下文。归档默认关闭。
- 复制交接稿不会授权新会话读取旧历史。单独授权会持续覆盖指定来源已索引的记录和后续新增记录，直到撤销。用 `:cs history sessions` 查看权限，用 `:cs history revoke A` 撤销，`A` 需替换为完整来源会话 ID。

### 怎样安全地释放空间

**自动清理默认关闭。** Storage 策略对同一插件数据目录内的所有会话生效。先分开发送下面三条只读命令。

```text
:cs storage status
:cs storage list
:cs storage clean --dry-run
```

用 `:cs storage inspect ID` 查看指定会话的相对文件名、大小、记录数和保护原因。将 `ID` 换成完整会话 ID。需要长期保留时，先执行 `:cs storage protect ID`，再预览一次。用 `:cs storage unprotect ID` 解除手动保护，其他保护条件仍然有效。

| 配置项 | 默认值 | 含义 |
| --- | ---: | --- |
| `days` | 90 | 收到明确的 `SessionEnd` 后至少经过的天数 |
| `keep` | 30 | 最近结束的会话中，免于整会话删除的数量 |
| `snapshots` | 20 | 每个保留会话至少留下的最新快照数。更早的手动、压缩前、正式交接快照和交接引用的快照也保留 |
| `versions` | 5 | 每个保留会话留下的交接历史版本数，不含当前正式稿和草稿 |
| `max-mib` | 1024 | 插件总空间软预算，超出时可压缩有空闲页的数据库 |
| `archive-mib` | 256 | 单独的归档软预算。可核实归属的归档总量超标时，才会从符合整会话删除条件的最早会话开始回收归档及对应索引 |

例如 `:cs storage config days 120 keep 40` 只改两个字段，其他值保持不变。各项接受正整数。修改配置后请重新预览。当前会话、活动或结束状态不明的会话、手动保护的会话、授权链涉及的会话和等待交接或恢复的会话会跳过维护。即使超预算也可能无法释放足够空间。

**`:cs storage clean` 会重新计算并执行计划，删除后无法撤销。** 预览中的 `expire` 为 `age` 或 `archive_budget` 时，会删除该会话的本地消息、会话笔记、所有快照、事件索引、交接文件及相应归档。即使总量未超标，未归档的旧会话也可能到期。`expire` 为空时仍可能裁剪旧自动快照和交接版本。只希望压缩符合条件的数据库时用 `:cs storage optimize`。执行后检查 `failures`、各项 `result` 和 `reclaimed_bytes`，中途出错可能只完成一部分。

清理保留会话设置、固定规则、诊断、保护策略和 `.retired` 标记。Codex 原始日志、共享笔记和授权不受影响。标记保存清理时间、旧编号上限和可用的日志位置指纹，不包含正文或日志路径。重新打开会话或替换日志时，会跳过匹配的旧内容。其余已有记录的时间必须晚于清理时间且不晚于当前时间，后续实时追加可接受无时间戳的记录。请保留标记并统一使用支持 Storage 的版本。旧版本不会识别这个标记。

确认接受上述范围后，可用 `:cs storage auto on` 开启自动清理。成功处理 `SessionEnd` 后触发，间隔至少 24 小时，不在后台定时运行。`:cs storage auto off` 停止后续自动清理。实际清理和压缩需要 POSIX 文件锁及目录描述符支持。详见[空间管理命令](docs/commands.md#storage-and-retention)。

## 常见问题

**可以在另一台电脑安装吗？** 可以。在目标电脑上重新运行安装步骤并检查 Hook 信任状态。直接复制 `hooks.json` 会带上旧电脑的路径，安装也不会自动同步会话和授权。详见[安装、升级与卸载](docs/setup.md)。

**在普通终端怎么查状态？** 在项目根目录运行下面的命令。`current` 需要当前环境已有 `CODEX_THREAD_ID`。从独立终端操作自己管理的会话时，可用 `command SESSION_ID` 替换 `current` 并填入完整 ID。

```sh
python3 -m codex_session_controls.cli current handoff status
```

**可以用自然语言吗？** 仓库附带[历史召回与保真技能](.agents/skills/codex-history-recall/SKILL.md)、[交接设置技能](.agents/skills/codex-session-handoff/SKILL.md)和[空间管理技能](.agents/skills/codex-session-storage/SKILL.md)。在项目内可以这样说。

- `$codex-history-recall 开启本会话的保真模式，以后每次压缩后自动核对。`
- `$codex-history-recall 现在找回之前的用户修正和最后一次复测结果，接着做。`
- `$codex-session-handoff 当前自动交接开启了吗？`
- `$codex-session-storage 只预览清理计划，说明会删除哪些会话，先不要执行。`

## 更多资料

[命令速查](docs/commands.md) · [历史授权与只读 MCP](docs/history.md) · [中文实现笔记](docs/history-recall-plan.md) · [安全与隐私](SECURITY.md) · [参与贡献](CONTRIBUTING.md) · [更新记录](CHANGELOG.md)

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
