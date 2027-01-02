# claude-subagent

[![PyPI](https://img.shields.io/pypi/v/claude-subagent.svg)](https://pypi.org/project/claude-subagent/)
[![PyPI Downloads](https://img.shields.io/pypi/dm/claude-subagent.svg)](https://pypistats.org/packages/claude-subagent)
[![CI](https://github.com/Luckycat133/claude-subagent/actions/workflows/ci.yml/badge.svg)](https://github.com/Luckycat133/claude-subagent/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/Luckycat133/claude-subagent/blob/main/LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://github.com/Luckycat133/claude-subagent/blob/main/pyproject.toml)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen.svg)](https://github.com/Luckycat133/claude-subagent/blob/main/pyproject.toml)

[English](https://github.com/Luckycat133/claude-subagent/blob/main/README.md) | 简体中文 | [llms.txt](https://github.com/Luckycat133/claude-subagent/blob/main/llms.txt)

**`claude-subagent` 是纯 Python 3.9+ 标准库实现的无头 Claude Code 子代理运行器与通用 Agent Skill（`Skill + CLI`），为外部 AI 编程代理与终端编排器提供持久化会话、上下文隔离与 Git Worktree 隔离能力。**

不依赖任何第三方路由工具，**直接调用原生 `claude` CLI 即可运行**；如果搭配 [`crouter`](https://github.com/Luckycat133/crouter)（自动附带 `--once`），可无缝支持多供应商、本地 Ollama 或免费模型路由。

开箱适配 **Antigravity**、**Codex**、**Cursor**、**Windsurf**、**Gemini CLI**、**OpenClaw** 与 **Cline**；**零常驻 MCP Token 负担**，**零第三方 Python 依赖**（Claude Code 本身已内置原生 `Agent` 子代理，因此 Skill 主要面向外部编排端提供）。

![claude-subagent v0.9.0 并行 worktree 团队工作流演示](https://raw.githubusercontent.com/Luckycat133/claude-subagent/main/docs/assets/demo.gif)

![claude-subagent v0.10.0 零依赖本地 Web 团队协作看板](https://raw.githubusercontent.com/Luckycat133/claude-subagent/main/docs/assets/team-kanban-ui.png)

## 核心特性

- **极速、零依赖、开箱即用的原生 Claude Code 体验**：约 45 ms 冷启动、零常驻守护进程、零第三方依赖。支持 `claude-subagent "做 X"`、`claude-subagent -C /repo -R "..."`、`claude-subagent -w "..."` 或管道 `stdin` 传参；默认完整继承手开交互式 Claude Code 的 MCP、Chrome、插件、`CLAUDE.md`、LSP、记忆与思考深度，无需额外配置参数。
- **双模式多 Agent 团队编排（原生带队 + 多会话受控团队）**：
  - **Claude 原生带队模式（`--agents`）**：把复杂目标和角色定义（`--agents <json|file>`）交给单个 Claude Code Lead，由其原生调用内部 `Task`/`SendMessage`/`EnterWorktree`/`Workflow` 自动决定单干还是拆队并行，并自动开启 `--forward-subagent-text` 透传嵌套进度。
  - **多会话受控团队模式（`claude-subagent team ...`）**：纯标准库端到端并行控制面（`init`/`up`/`spawn -w --bg`/`send`/`watch`/`logs`/`status`/`board`/`post`/`wait`/`check`/`diff`/`merge`/`stop`/`close`/`list`），支持单命令声明式起队（`team up --watch`）、裸 `-w` 自动按 `<team>-<member>` 命名独立分支、合并前契约审计（`--owns` / `--protect` / `team check`）、一键看分支变更（`team diff`）以及审计后自动提交合并（`team merge --auto-commit --cleanup`）。
- **零依赖人类监控界面（`tui` 与 `webui`）**：直接运行 `claude-subagent tui` 打开交互式终端看板（`j`/`k`/`l`/`d`/`c`/`r`/`q` 快捷键、进度条、实时契约徽章与中文宽字符对齐），或运行 `claude-subagent webui`（别名 `dashboard`）打开仅监听 `127.0.0.1` 的深色毛玻璃 Web 看板，跨工作区查看团队与所有实时子代理（Live Workers）。
- **零依赖 Shell 补全**：`claude-subagent completion bash|zsh|fish` 一键生成全命令与 `team` 子命令补全脚本。
- **目标文件夹（Workspace）会话绑定（全 IDE 通用）**：`#1`、`#2`、`-c`、`send`、`fork`、`ps`、`show`、`stop`、`rm` 严格绑定到指定目标目录（`-C` / `--cwd` / `--workspace`，经 `realpath` 规范化），不依赖宿主 IDE 环境变量，所有客户端行为一致（`ps --all` 可跨工作区列出全部会话，`ps --native` 可同屏查看原生 `claude agents --json` 会话）。
- **原生风格动词 & 可观测性**：提供 `send <id> "消息"`、`fork <id> "消息"`、`ps [--all] [--status S] [--limit N] [--sort recent|id] [--prune]`、`sessions prune [--all]`、`show <id>`、`stop <id>`、`rm <id>`、`models`、`doctor --json` 与 `--json` 结构化信封；执行过程通过 `stream-json` 向 `stderr` 输出实时进度。
- **默认模型稳固 + 按次自由选模**：保留已持久化的默认路由，同时支持单次 `-m <model>` 覆盖（`sonnet`/`opus`/`haiku`/`fable`/`claude-*` 自动走原生 `claude`，其余模型自动继承已保存的默认供应商）、`--provider <p>` 与 `--fallback-model`。
- **原生 Claude Code 会话持久化**：默认传入预分配的 `--session-id`（仅在传 `--ephemeral` / `--no-session-persistence` 时跳过），原生 Claude Code JSONL 会话记录与中断遥测恢复开箱即用。
- **Git Worktree 隔离**：通过 `-w` / `--worktree [branch]` 在独立 worktree 分支中隔离并行写入，续接会话时自动保留 `worktree_path`，并按运行增量汇报 Git 变更。
- **原子级活跃轮次准入 & 全进程组清理**：同一会话仍在运行或启动中时，并发 `send` / `-r` / `-c` 会在启动重复进程前被原子拒绝并保留原属主；`stop` / `rm` 按 `SIGINT → SIGTERM → SIGKILL` 升级终止全进程组，并在确认退出后才返回成功。
- **强制首次 Setup & 零常驻税负**：首次运行探测 `claude` 与可选 `crouter` 模型并持久化至 `~/.config/claude-subagent/config.json`，支持安全增量合并部分参数，且调用 `crouter` 始终附带 `--once` 不改写全局 `crouter use`。

## 安装方式

### 1. 安装通用 Agent Skill

```bash
npx skills add Luckycat133/claude-subagent
```

或克隆仓库一键安装 CLI + 已检测到的 Skill 目录 + 预设子代理角色：

```bash
git clone https://github.com/Luckycat133/claude-subagent.git
cd claude-subagent
./install.sh --all
```

使用 `--skill-dir DIR` 可安装到 `DIR/claude-subagent`。更新时会先暂存完整 Skill 再替换旧版；指向仓库自身的 Skill 时保留原件。

### 2. 安装 CLI

```bash
# uv tool（推荐，直接从 PyPI 安装）：
uv tool install claude-subagent

# 或免安装临时试跑：
uvx claude-subagent --version

# 或 pip：
pip install claude-subagent

# 或在克隆仓库中创建本地软链接：
./install.sh
```

### 环境要求

- Python **3.9+**（仅标准库）
- [Claude Code CLI](https://code.claude.com/)（`claude` 位于 `$PATH` 或 `~/.local/bin/claude`）
- **可选（用于多供应商 / 本地 / 免费模型路由）**：[`crouter`](https://github.com/Luckycat133/crouter)

## 快速上手

### 第一步：首次探测并持久化配置（只需一次）

```bash
# 查看当前可用的 Claude CLI 与可选 crouter 模型列表：
claude-subagent setup --discover

# 终端交互式向导：
claude-subagent setup

# 或非交互式直接写入：
# 方案 A：直接使用原生 Claude Code（无需安装 crouter）
claude-subagent setup --backend native --provider claude --delegation-mode proactive

# 方案 B：搭配 crouter
claude-subagent setup \
  --backend crouter \
  --provider openrouter \
  --model nvidia/nemotron-3.5-super-vl:free \
  --delegation-mode proactive \
  --usage-policy "默认主动派工；遇到特殊场景先提醒用户。"
```

### 第二步：派发、续接与独立审查

```bash
# 健康检查与可用模型列表：
claude-subagent doctor --json
claude-subagent models

# 极简派发、指定目标目录只读排查与按次切模：
claude-subagent "修复 parser.py 边界问题并重跑 pytest -q"
claude-subagent -C /path/to/repo --readonly "排查 src/auth/ 的 token 校验遗漏"
claude-subagent -m sonnet "用 sonnet 精审本次并发修复"

# 在独立 Git Worktree 中运行代码修改任务：
claude-subagent -w "重构 src/auth/ 401 错误返回并跑 pytest tests/test_auth_errors.py -q"

# Claude 原生带队模式（单会话自动调度内部子代理，stderr 实时透传 [subagent] 进度）：
claude-subagent -C /path/to/repo \
  --agents '{"scout":{"description":"代码测绘","prompt":"只读排查入口"},"reviewer":{"description":"独立审 diff","prompt":"检查边界回归"}}' \
  "先让 scout 测绘鉴权入口，再修复过期 token 处理并补测试，最后让 reviewer 独立审查 diff。"

# 多会话受控团队模式（并行 --bg 隔离 worktree、契约审计、diff、串行合并与零残留清理）：
claude-subagent team init auth-fix -C /path/to/repo --goal "修复 401 与文档同步" --protect pyproject.toml
claude-subagent team spawn auth-fix backend "修复 401 处理、跑 pytest tests/test_auth.py 并 git commit" -C /path/to/repo -w --owns src/auth/,tests/test_auth.py --bg
claude-subagent team spawn auth-fix docs "同步更新 docs/auth.md 并 git commit" -C /path/to/repo -w --owns docs/auth.md --bg
claude-subagent team wait auth-fix -C /path/to/repo
claude-subagent tui                                          # 打开交互式终端看板（自动选中活跃团队）
claude-subagent webui                                        # 打开本地浏览器 Web 看板（别名 dashboard，127.0.0.1）
claude-subagent team check auth-fix -C /path/to/repo          # 检查 --protect、--owns 与跨成员文件重叠
claude-subagent team diff auth-fix --stat -C /path/to/repo   # 一键查看各 worktree 分支 diffstat
claude-subagent team merge auth-fix --dry-run -C /path/to/repo
claude-subagent team merge auth-fix --cleanup -C /path/to/repo
claude-subagent team close auth-fix -C /path/to/repo

# 会话查看、僵死 PID 清理、续接、分叉、中止与删除：
claude-subagent ps -C /path/to/repo --native --status running --limit 10 --sort recent
claude-subagent ps -C /path/to/repo --prune
claude-subagent sessions prune --all
claude-subagent show 1 -C /path/to/repo
claude-subagent send 1 -C /path/to/repo "补齐缺失 Authorization 头的边界情况并重跑 pytest"
claude-subagent fork 1 -C /path/to/repo "尝试另一种中间件实现思路"
claude-subagent stop 1 -C /path/to/repo
claude-subagent rm 1 -C /path/to/repo
```

只有确认进程组完全退出后，`stop` 和 `rm` 才返回成功；若 PID 尚未登记或终止失败，则返回非零退出码（`--json` 中 `ok:false`）并保留会话记录。重试前请先执行 `show <id>` 核对状态。

`clear` 会在发送停止信号前检查整个工作区。若有 PID 尚未登记、进程组未确认退出，或停止期间会话增减、轮次发生变化，则不删除任何记录，返回非零退出码（JSON：`ok:false`，`removed:0`）。部分进程可能已停止，重试前请先查看 `ps`。

## CLI 快速参考

| 命令 | 用途 | 常用参数 |
|---|---|---|
| `claude-subagent [run] "<prompt>"` | 在目标工作区启动子代理或原生 Claude Lead | `-C`, `-w [branch]`, `-R`/`--readonly`, `--role research\|review\|implement`, `--agents <json\|file>`, `--forward-subagent-text`, `-m`, `--provider`, `--json`, `-q` |
| `claude-subagent tui [team]` | 交互式终端监控界面（TUI，自动选中活跃团队） | `-C`, `--once`, `--interval`, `--keep-open`, `--timeout` |
| `claude-subagent webui [team]` | 本地浏览器 Web 看板（别名 `dashboard`，跨工作区团队 + Live Workers） | `-C`, `--port`, `--no-open` |
| `claude-subagent team <subcmd>` | 多会话团队控制面（`init`/`up`/`spawn`/`send`/`watch`/`logs`/`status`/`board`/`post`/`wait`/`check`/`diff`/`merge`/`stop`/`close`/`list`） | `-C`, `-w`, `--owns`, `--protect`, `--bg`, `--readonly`, `--watch`, `--once`, `--stat`, `--strategy`, `--dry-run`, `--auto-commit`, `--cleanup`, `--cleanup-worktrees`, `--force`, `--json` |
| `claude-subagent completion <shell>` | 生成 Shell 补全脚本（`bash`/`zsh`/`fish`） | — |
| `claude-subagent send <id> "<msg>"` | 续接编号会话 `#id`（别名 `reply`, `followup`, `resume`） | `-C`, `-m`, `--provider`, `--json`, `-q` |
| `claude-subagent fork <id> "<msg>"` | 从会话 `#id` 分叉出新编号会话 | `-C`, `-w`, `-m`, `--json`, `-q` |
| `claude-subagent ps` | 列出工作区会话（别名 `list`） | `-C`, `--all`, `--native`, `--status running\|completed\|failed\|interrupted\|stopped`, `--limit N`, `--sort recent\|id`, `--prune`, `--json` |
| `claude-subagent show \| stop \| rm <id>` | 查看详情、终止进程组或删除记录（`close` 为 `rm` 别名） | `-C`, `--json` |
| `claude-subagent clear` | 清空指定工作区的全部会话记录 | `-C`, `--json` |
| `claude-subagent sessions <action>` | 会话管理子命令（`list`, `show`, `stop`, `delete`, `clear`, `prune`） | `-C`, `--all`, `--status`, `--limit`, `--sort`, `--prune`, `--json` |
| `claude-subagent models` | 列出默认路由、原生别名与 `crouter` 供应商 | `--json` |
| `claude-subagent doctor` | 只读健康检查（配置、二进制、路由与会话摘要） | `-C`, `--json` |
| `claude-subagent setup` | 探测模型并持久化默认配置 | `--discover`, `--backend`, `--provider`, `-m`, `--delegation-mode`, `--permission-mode`, `--usage-policy`, `--scenario`, `--claude-args`, `--replace`, `--json` |
| `claude-subagent config <action>` | 查看或重置持久化配置（`show`, `path`, `reset`） | — |

完整参数（`--agent`, `--effort`, `--json-schema`, `--fallback-model`, `--strict-mcp`, `--mcp-config`, `--chrome`, `--no-chrome`, `--bare`, `--ephemeral`, `--budget`, `--timeout`, `-- <extra args>`）与环境变量见 [Recipes & Flags](https://github.com/Luckycat133/claude-subagent/blob/main/skills/claude-subagent/references/recipes-and-flags.md)。

## 项目结构（`Skill + CLI`）

| 路径 | 用途 |
|---|---|
| `src/claude_subagent/` | Python CLI、参数解析、子命令、会话注册表、Git Worktree 检测与遥测恢复（仅标准库） |
| `bin/claude-subagent` | 可执行入口 |
| `skills/claude-subagent/SKILL.md` | 通用 Agent Skill（团队/Swarm 分工、强弱模型分级提示与授权优先选模规范） |
| `skills/claude-subagent/references/` | 团队与 Swarm 拓扑、强弱模型提示模板、异常恢复与完整参数参考文档 |
| `agents/workflow-*.md` | 可选预设角色（`workflow-researcher`、`workflow-implementer`、`workflow-reviewer`） |
| `tests/` | 离线确定性单元测试与集成测试 |

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

## 开源协议

[MIT](https://github.com/Luckycat133/claude-subagent/blob/main/LICENSE)
