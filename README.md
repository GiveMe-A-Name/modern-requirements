# modern-requirements

用结构化 JSON 向 `web-infra-dev/modern.js` 提交与管理功能需求。CLI 将需求保存为 GitHub Issue，自动使用 Modern.js 的功能建议标题前缀（`[Feature]:`）、正文模板和 `✨ feature request` 标签。编辑直接更新 Issue，审批（`decision:*`）和进度（`status:*`，含 `deferred` 暂缓状态）记录在标签中。

认领（`todo`/`blocked` → `doing`）与普通编辑不产生噪音评论；其他状态流转会写入简洁的 Markdown 评论（完成时标题为“需求完成报告”并附上关联 PR，其他流转为“需求状态更新”）。所有写操作在返回成功前都会自动做写权限预检查与写后只读回读校验（含瞬时延迟重试）。

## 安装

项目需要 Python 3.12 或更高版本。运行 GitHub 操作还需要安装 `gh` 并登录 `github.com`。

在源码仓库中运行以下命令，把 CLI 安装到 uv 管理的独立环境。安装后可在任意目录运行 `modern-requirements`。

```sh
uv tool install .
gh auth login --hostname github.com
modern-requirements --help
```

要把工具交给另一台机器，先用 `uv build --wheel` 构建 wheel，再在目标机器上安装这个文件。macOS、Linux 和 Windows 可使用同一个 wheel。

```sh
uv tool install path/to/modern_requirements-0.1.1-py3-none-any.whl
```

## 常用工作流

准备需求 JSON（包含 `title`、`problem`、`expected_outcome`，可选 `source`；已批准需求需包含 `acceptance` 列表，每项含 `criterion`、`verification`、`pass_condition`）：

```sh
# 收集待审批想法 / 提交已批准需求
modern-requirements create --input idea.json --decision pending
modern-requirements create --input requirement.json --decision approved

# 列表查询（服务端按状态与决策过滤，按命中条数分页）
modern-requirements list --decision pending
modern-requirements list --status todo --decision approved

# 查看详情与评论分页（默认每页 10 条，首页不重复返回原始 body）
modern-requirements get 123

# 更新需求或直接审批已保存内容
modern-requirements edit 123 --input requirement.json
modern-requirements edit 123 --approve

# 状态流转：认领无需 --reason 且不发评论；支持 deferred 暂缓；完成时使用 --pr 或 --no-pr
modern-requirements transition 123 --from todo --to doing
modern-requirements transition 123 --from todo --to deferred --reason "延后至下个版本排期。"
modern-requirements transition 123 --from doing --to done --reason "PR 已合入且全部验收通过。" --pr 456
modern-requirements transition 123 --from doing --to done --reason "文档需求验收通过，无需代码 PR。" --no-pr
```

创建和修改需求需要 `web-infra-dev/modern.js` 仓库的写权限。首次提交或流转至 `deferred` 时会自动补齐缺失的工作流标签并同步标签描述。成功输出为单行 UTF-8 JSON（`ok: true`），写操作仅返回 Issue 摘要（及已发布评论的 `audit_url`）。

## 开发

```sh
uv sync --locked
uv run --locked modern-requirements --help
uv run --locked python -m unittest discover -v
```
