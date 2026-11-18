# Codex Continuity

让 Codex 长任务接得上、需求不漏项、完成有依据。

Codex Continuity 是一个 Codex 插件：把任务理解和进度保存在本地，在上下文压缩、恢复聊天后接续工作；通过「实现核对 → 测试与验收 → 结果核对」，帮助识别写完代码后仍未解决的问题。适合长时间开发、跨轮调试，也支持没有 Git 项目的独立任务。

## 能带来什么

| 价值 | 具体作用 |
| --- | --- |
| 少重复解释 | checkpoint 保存目标、已确认结论、排除方案、验证结果和下一步，恢复时有据可查 |
| 少丢失判断 | 除了进度，还保留关键原因和证据位置，减少压缩后重复排查、推翻已有结论 |
| 少遗漏需求 | 稳定需求编号贯穿计划、实现核对和结果核对，缺实现、缺验收、证据过期都有检查入口 |
| 少跨会话串线 | 区分主会话、子会话与任务归属，保留在途工作身份，帮助接回原任务 |
| 循环任务更连贯 | 对接已有 loop 交接信号，提交自动压缩并协调心跳；普通任务可只用计划或恢复能力 |
| 日用与开发可分离 | 源码、安装副本、私人运行数据分开维护；支持独立开关、旧入口兼容与迁移回退 |

这些机制为 Codex 提供恢复线索和核对依据。最终是否完成，仍需要根据实际代码、测试和业务结果判断。

## 适用场景

- **长程开发与调试**：上下文压缩或恢复聊天后，接续原目标、已有发现和下一步。
- **多需求交付**：逐项核对功能、入口、调用方与验收结果，避免把局部完成当作整体完成。
- **已有子任务或循环工作流**：保留会话归属和交接状态，协调压缩与心跳。插件本身不创建或调度 agent。
- **无项目的一次性工作**：把计划放在私有任务目录，独立使用计划工具。

## 安装

当前版本：**0.1.0**。需要 Python 3.9+ 和支持插件 Hook 的 Codex。桌面自动压缩使用 `websocket-client`，心跳传输工具使用 `websockets` 15.x；仅使用计划工具时只需 Python 标准库。

已验证的宿主范围为 macOS、Codex CLI `0.169.0-alpha.11.1`。桌面自动压缩还依赖 Codex 的控制 socket、桌面 IPC 和日志布局，其他版本或系统需要单独验证。

在 Codex 使用的 Python 环境中准备所需依赖，再从本地源码注册并安装：

```bash
codex plugin marketplace add /absolute/path/to/codex-continuity --json
codex plugin add codex-continuity@codex-productivity --json
```

`codex-productivity` 是清单中的 marketplace 标识，项目与插件名称为 `codex-continuity`。安装后在原生 `/hooks` 或桌面 Settings > Hooks 审阅脚本，并按宿主要求刷新或重启；安装成功不代表当前聊天已加载 Hook。

从旧全局 Hook 迁移、更新或回退，请按[维护与兼容说明](docs/maintenance.md)操作。

## 开始使用

**任务接续**：Hook 会向 Codex 注入 checkpoint 保存约定和恢复上下文。Codex 按约定记录目标、结论、当前步骤和唯一下一步；压缩或恢复后读回这些线索，核实当前状态再继续。历史记录不构成新的授权，结果未知的外部操作需要先核实再决定是否重试。

**计划核对**：长程开发先保存一份带稳定需求编号的计划。已有项目计划直接复用，无项目任务可放在私有目录。例如：

```markdown
| 编号 | 预期结果 |
| --- | --- |
| R01 | 用户从实际入口完成目标操作，结果可以读回确认 |
| R02 | 失败时有明确提示，已有数据保持完整 |
```

用安装副本的实际路径登记计划：

```bash
PLUGIN=/absolute/path/to/installed/codex-continuity
python3 "$PLUGIN/scripts/plan.py" init \
  --task example-task --plan /absolute/path/to/plan.md --session SESSION_ID
```

之后逐项绑定相关文件和运行环境，登记实现、测试、适用的真实验收及结果证据，再执行阶段检查：

```bash
python3 "$PLUGIN/scripts/plan.py" check --task example-task --stage implementation
python3 "$PLUGIN/scripts/plan.py" check --task example-task --stage complete
```

尚未登记的检查项会报告缺口。完整的 `scope`、`record`、`revise` 和子会话绑定用法见[计划核对 Skill](plugins/codex-continuity/skills/codex-implementing-plan/SKILL.md)。计划工具可以独立使用，不要求启动循环工作流。

## 公开源码与私人数据

开源仓库保存插件代码、清单、通用文档和测试；聊天、checkpoint、任务证据、机器配置和迁移备份留在本地私有目录。

| 内容 | 默认位置 |
| --- | --- |
| 插件安装副本 | `~/.codex/plugins/cache/codex-productivity/codex-continuity/0.1.0/` |
| 恢复状态 | `~/.codex/recovery/` |
| 自动压缩状态 | `~/.codex/compact-after-loop/` |
| 计划登记与证据索引 | `~/.codex/continuity-plans/` |
| 计划正文 | 原项目计划，或自行选择的私有任务目录 |

清理公开文档不需要删除这些运行数据。恢复模块会过滤部分常见凭据字段，但这不等于运行记录可以公开；分享前仍需检查内容。Git 忽略规则只防止常见文件误提交，直接打包整个本地目录时也要核对范围。

## 开关与边界

- `CODEX_CONTINUITY_LEGACY_ENABLED=0`：关闭恢复与 loop 相关 Hook，计划模块保持独立。
- `CODEX_PLAN_ENABLED=0`，或 `~/.codex/continuity-plans/config.json` 中设置 `{"enabled": false}`：关闭计划提醒；直接计划命令仍可使用。`CODEX_PLAN_ROOT` 可指定计划状态目录。
- 计划检查器校验记录、哈希、修订和阶段，无法自动证明业务结论正确。提醒不会无限阻止任务合法结束。

桌面自动压缩和历史心跳适配器的适用条件见[维护说明](docs/maintenance.md#兼容边界)。

## 参与开发

在独立 TEST worktree 修改源码，核对实现、运行相关测试与实际入口，再从已验收候选更新安装副本。日用 Codex 执行安装副本，避免直接执行变化中的开发分支。插件运行文件保留迁移字节基线，修改前先核对受影响的调用方和兼容入口。

```bash
python3 -B -m unittest discover -s plugins/codex-continuity/hooks -p 'test_*.py' -v
python3 -B plugins/codex-continuity/hooks/test_heartbeat_transport.py
python3 -B -m unittest discover -s tests -v
```

目录职责、TEST 隔离要求和更新步骤见[维护说明](docs/maintenance.md)，模块设计与验收清单见[实施计划](docs/implementation-plan.md)。

## 许可证

仓库尚未提供 LICENSE，开源许可证待确定。
