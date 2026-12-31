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
2. 打开 Codex CLI，输入 `/hooks`，逐项审核这 9 个 Hook，只信任你要启用的定义。
3. 在 **Codex 对话输入框**中单独发送 `:cs help`。返回内容以 `[cs]` 开头，就说明本地拦截成功。

`:cs` 命令成功被拦截时，无需发起模型请求。桌面应用和 IDE 能否使用这些命令，取决于当前会话是否执行本地 `UserPromptSubmit` Hook 并展示结果。项目尚未逐一实测这些客户端。若模型直接回答了命令，请先看[排障指南](docs/setup.md#troubleshooting)。

[0.6.1 版](CHANGELOG.md#061) 通过现有 Stop Hook 在回复下方显示会话统计。从 [0.6.0](CHANGELOG.md#060) 之前的版本升级时，请核对已有的模型前缀，重新运行安装命令，并在 `/hooks` 审核新增的 Hook。

### 模型前缀、一次性提示和子代理限制

自动交接、补充用户输入和禁止子代理共用 `handoff.model_prefixes`。内置列表为空，可自行设置。
例如，发送 `:cs default handoff model-prefix demo` 设置新会话，或用 `:cs handoff config model-prefix demo` 设置当前会话。
模型名以小写 `demo` 开头就匹配，包括 `demo-east/model` 和 `demo-new`。仅供应商名称相同不会触发。

- **只补一次。** 用户第一次提问、助手首次正式答完后，若仍只有一条用户输入，插件会尝试通过本机客户端发送「注意依照指令推进，有不明白的地方请询问用户」。进度消息、重复回调和已有两条输入都不会触发补发。助手消息数量没有达标要求。
- **交接优先。** 达到共享请求触发点或交接已经开始时，暂停补充输入。用 `:cs handoff status` 查看 Magpie 共享用量估算。
- **结束时显示会话统计。** 交接监控开启且未达交接线时，主会话正常答完后，支持显示 Hook 提示的客户端会在回复下方显示一行累计统计。示例为「会话统计｜用户输入 3 条｜助手消息 8 条（正式回复 3，进度 5）｜请求估算 42/90，距交接线还剩 48 次」。其中 90 是请求交接线，Token 或轮数也可能先达到上限。
- 统计和补充提示共用消息计数。确认收到的自动补充计入用户输入，会标明「含自动补充」。等待补充回复时暂不显示，缺少可靠记录时跳过统计，缺少请求用量时只显示消息数。统计本身不调用模型，也不改变回答正文。客户端若隐藏提示，可用 `:cs handoff status` 查看最近一次统计。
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

任何一项达到触发点后，工具会在下一个符合条件的回复结束时请求交接。一次对话可能产生多次模型请求，本地计数与服务端可能不同。

Magpie 统计默认关闭。需要时在插件数据目录中新建 `magpie.json`，用 `{"providers":["demo-east","demo-west"]}` 这样的格式填写实际共享额度的渠道名。名单独立于模型前缀，仅保存在本机。启用后，插件按共享会话 ID 统计本机 `~/.config/magpie/usage.jsonl` 的请求。主线程与网关记录去重，另计共享额度的子代理请求和上游已返回成功的取消请求。自动审批（Guardian）单列，暂不计入。用 `:cs handoff status` 查看明细。没有网关数据时沿用本地线程估算，设置 `CODEX_SESSION_CONTROLS_MAGPIE_USAGE=0` 可关闭网关日志读取。详见[请求统计](docs/handoff.md#how-usage-is-counted)。

- `:cs handoff on` 和 `:cs handoff off` 手动固定当前会话的开关。`:cs handoff auto` 恢复按模型名判断。
- `:cs handoff now` 排队请求一次交接。先让 Codex 完成下一次正常回复，再核对生成的 `SESSION_HANDOFF`，手动复制到新会话。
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
