# Git 提交规则

本仓库由代理代维护者创建的提交，作者和提交人均使用 viosonlee <viosonlee114@gmail.com>。附注标签也使用该身份。

- 使用仓库本地 Git 配置。禁止使用 Codex、AI Assistant 或 localhost 等临时身份，也不要修改其他仓库的配置。
- 提交前用 git var GIT_AUTHOR_IDENT 和 git var GIT_COMMITTER_IDENT 核对实际身份。若不一致，先检查本地配置、环境变量和命令行覆盖。
- 提交后用 git log -1 --format='%an <%ae> | %cn <%ce>' 复核两项身份。
- 改写历史或强制推送前须取得用户明确授权。先备份并核对远端引用，再用指定原始哈希的 --force-with-lease 防止覆盖其他人的更新。
