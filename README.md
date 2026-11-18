# Codex Productivity

当前只提供 `codex-continuity` 0.1.0：任务理解落盘、压缩恢复、主子隔离、loop 交接后自动压缩和心跳协调，以及可独立关闭的计划双核对。

旧五个运行文件、两个恢复兼容入口和四个测试按原字节保存，哈希见插件 `baseline-sha256.json`。开关与安装适配在外层。计划模块的私有状态不参与旧恢复算法；源仓库是唯一维护源，安装缓存不能手工改。

## 安装与维护

需要 Python 3.9+；既有依赖为自动压缩 worker 使用的 `websocket-client` 和心跳传输使用的 `websockets` 15.x。首版在 macOS、Codex CLI 0.169.0-alpha.11.1 测试；桌面自动压缩还依赖原生控制 socket、桌面 IPC 和现有日志布局，不承诺其他宿主兼容。

```bash
codex plugin marketplace add /absolute/path/to/codex-productivity --json
codex plugin add codex-continuity@codex-productivity --json
```

本包以 `.codex-plugin/plugin.json` 为唯一清单，兼容当前 CLI 的多组 Hook 加载；新版根清单在本机实测未加载第二组 Hook，故首版不使用。本地安装进入 `CODEX_HOME/plugins/cache/codex-productivity/codex-continuity/0.1.0/`。在原生 `/hooks` 或桌面 Settings > Hooks 审阅当前脚本；安装不代表已信任或当前会话已加载。脚本更新后重新审阅并按宿主要求刷新/重启，不复制信任配置。

日用应从已验收的固定候选安装。开发在独立 TEST worktree；改源码→两轮核对与必要验收→本地提交→用原生命令重新安装→核对缓存哈希和加载来源。`plugin add` 不保证覆盖已安装的 local 副本，更新时先在 TEST 演练 remove/add；remove 前确认没有在途 worker 使用该缓存。不要让日用直接执行不断变动的工作分支。

## 从旧全局 Hook 接回

先安装、审阅并验证新候选。保留原数据根，准备唯一备份目录：

```bash
python3 tools/migrate.py hash --installed /abs/installed/plugin
python3 tools/migrate.py apply --installed /abs/installed/plugin \
  --expected-hash HASH --backup /abs/private/backup
```

工具仅移除准确匹配旧三个入口的 Hook 注册，保留其他 Hook；旧五个运行文件及两个恢复兼容入口变为指向安装副本的兼容符号链接，原调用方无需批量修改。私有备份含旧脚本、注册与回执，不含公开包。切换前先检查没有相关在途 worker，切换后用原生 `hooks/list` 检查来源、状态与同功能唯一注册；不能仅凭磁盘文件判定当前宿主已加载。

回退顺序：先从原生插件配置禁用/移除插件，确认宿主不再加载其 Hook，再执行：

```bash
python3 tools/migrate.py rollback --backup /abs/private/backup
```

工具拒绝覆盖切换后变动的注册或兼容入口；发生漂移时先人工对账。卸载插件不等于恢复旧注册。回退或卸载均保留 `~/.codex/recovery`、`compact-after-loop`、新计划状态及第三方 Hook。原 worker 身份和 unknown 状态不可擅自重发。

## 两个独立模块

- `CODEX_CONTINUITY_LEGACY_ENABLED=0`：关闭插件旧能力 Hook，不影响计划命令。
- `CODEX_PLAN_ENABLED=0` 或 `~/.codex/continuity-plans/config.json` 的 `enabled:false`：关闭计划提醒，不改变旧能力。计划数据根可用 `CODEX_PLAN_ROOT` 指定。
- 完整用法见插件 `skills/codex-implementing-plan/SKILL.md`。计划正文留在原项目；无项目也可保存在私有任务目录。已有 checkpoint 只存计划引用和接续信息。

旧默认路径和数据格式不改。仅 `CODEX_HOME` 不足以隔离 TEST：旧脚本还有 `Path.home()` 下的 recovery、桌面 socket、IPC 与日志；测试必须逐个隔离，真实桌面验收只操作专用可丢弃线程。

## 已有兼容入口的限制

`hooks/codex-heartbeat` 原样保留，是历史 stdio 适配器；默认不设置 `CODEX_CLI_PATH`、不注册 LaunchAgent，也不启用它。它内置的旧 `/Applications/ChatGPT.app/Contents/Resources/codex` 路径在当前机器已不存在，因此不可直接启用；将来需要启用时，应另做明确的路径适配与真实验收，不作为本次迁移的算法修复。`heartbeat_transport.py` 的标准输入归一化与 Unix socket 双向桥接仍可独立使用。

## 验证与范围

```bash
python3 -B -m unittest discover -s plugins/codex-continuity/hooks -p 'test_*.py' -v
python3 -B plugins/codex-continuity/hooks/test_heartbeat_transport.py
python3 -B -m unittest discover -s tests -v
```

计划检查器校验阶段、候选、逐项证据哈希和修订历史；无法自动判断业务语义、伪造的授权或模型自报是否真实，最终裁定仍由 owner 根据实际结果完成。Hook 只提醒，不无限阻止合法结束。

公开前另行确认 LICENSE、作者和仓库地址；本次不 push、不发版。私人日志、凭据、聊天和任务验收证据不得加入公开文件。
