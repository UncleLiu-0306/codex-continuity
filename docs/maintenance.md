# 维护与兼容说明

## 源码、安装和数据

| 位置 | 职责 |
| --- | --- |
| `.agents/plugins/marketplace.json` | 本地 marketplace 注册，标识为 `codex-productivity` |
| `plugins/codex-continuity/.codex-plugin/plugin.json` | 插件清单，加载两组 Hook 和 Skill |
| `plugins/codex-continuity/hooks/` | 恢复、loop 交接、自动压缩和心跳传输 |
| `plugins/codex-continuity/scripts/plan.py` | 独立计划与证据核对命令 |
| `plugins/codex-continuity/skills/` | 插件随附的操作方法 |
| `tools/migrate.py` | 旧全局入口切换与回退 |
| `tests/` 和 Hook 目录中的测试 | 计划、包装、迁移和运行行为检查 |

源仓库是维护源；安装缓存是运行副本，不手工修改。私人计划、聊天、日志、机器配置和迁移备份保存在仓库外。`CLAUDE.md` 是项目开发约束，不是插件运行依赖；本地个人指令也无需随公开仓库分发。

## 更新流程

1. 在独立 TEST worktree 修改源码，复用已有项目计划。
2. 核对受影响的入口、调用方、配置、数据接续及失败路径，完成相关测试和实际验收。
3. 提交已验收候选，再通过 Codex 原生命令重新安装。
4. 比较源码候选与安装缓存哈希，在原生 `/hooks` 或桌面 Settings > Hooks 核对加载来源、状态和重复注册。

`plugin add` 不保证覆盖已安装的 local 副本。更新前在 TEST 演练 remove/add；remove 前确认没有在途 worker 使用该缓存。脚本更新后重新审阅并按宿主要求刷新或重启，不复制信任配置。源仓库中的文档修改不会自动替换日用安装，也无需重新迁移私人数据。

## 从旧全局 Hook 迁移

本节只适用于已有旧全局 Hook 的安装。新安装无需执行迁移工具。

先安装、审阅并验证候选，确认没有相关在途 worker，保留原数据根并准备一个尚不存在的私有备份目录：

```bash
python3 tools/migrate.py hash --installed /absolute/path/to/installed/plugin
python3 tools/migrate.py apply --installed /absolute/path/to/installed/plugin \
  --expected-hash HASH --backup /absolute/path/to/private/backup
```

`HASH` 使用第一条命令返回的 `package_hash`。工具默认操作 `~/.codex`，可通过 `--home` 指定旧全局目录。

工具只移除准确匹配旧三个入口的 Hook 注册，保留第三方 Hook。五个运行文件及两个恢复兼容入口改为指向安装副本的符号链接，原调用方无需批量改路径。私有备份包含旧脚本、注册与回执，不应加入公开包。

切换后用原生 `hooks/list` 检查来源、状态及同功能唯一注册；磁盘文件存在不能证明当前宿主已加载。

## 回退与卸载

先从原生插件配置禁用或移除插件，确认宿主不再加载其 Hook，再执行：

```bash
python3 tools/migrate.py rollback --backup /absolute/path/to/private/backup
```

工具拒绝覆盖切换后变动的注册或兼容入口，发生漂移时先人工对账。卸载插件不等于恢复旧注册。回退和卸载均保留恢复、压缩及计划数据，不删除第三方 Hook；在途 worker 的原身份和结果未知状态需要先核实。

## TEST 隔离

仅设置 `CODEX_HOME` 不足以隔离全部能力。旧脚本还使用 `Path.home()` 下的恢复目录、桌面 socket、IPC、会话和日志位置。

恢复测试可通过 `CODEX_RECOVERY_ROOT`、`CODEX_RECOVERY_SPOOL_ROOT`、`CODEX_RECOVERY_SESSIONS_ROOT` 指定私有副本；压缩状态可用 `CODEX_COMPACT_AFTER_LOOP_ROOT` 指定；计划状态使用 `CODEX_PLAN_ROOT`。桌面 socket 和日志等固定宿主路径仍需单独核对，不能只靠这些变量认定已经隔离。真实桌面压缩验收只操作专用可丢弃聊天。

## 兼容边界

版本 0.1.0 保留迁移时的五个运行文件、两个恢复兼容入口及四个测试的原始字节，哈希见 `plugins/codex-continuity/baseline-sha256.json`。模块开关和安装适配放在外层，计划私有状态不参与旧恢复算法。测试中的示例路径、假凭据和交接标识用于验证兼容与脱敏行为。

桌面自动压缩使用 macOS Codex 控制 socket、桌面 IPC 和日志布局。宿主升级后，需要重新确认这些接口及实际运行结果。

`hooks/codex-heartbeat` 是未默认启用的历史 stdio 适配器，内置 `/Applications/ChatGPT.app/Contents/Resources/codex`。只有该可执行文件确实存在且经过单独验收时才能使用；默认不设置 `CODEX_CLI_PATH`，也不注册 LaunchAgent。`heartbeat_transport.py` 的输入归一化与 Unix socket 双向桥接可独立使用。这个通用应用路径属于兼容实现，不能通过删除文件来做隐私清理。
