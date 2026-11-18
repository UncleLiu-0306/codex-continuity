---
name: codex-implementing-plan
description: 长程、跨轮或无项目开发的本地计划、开发后实现核对、测试及真实验收后结果核对，并在压缩恢复后接续同一计划。
metadata:
  version: 0.1.0
---

# 计划双核对

实现前保存目标、用户来源、范围、不做、稳定 Rxx 需求、可观察结果、依赖步骤、适用测试和真实入口。已有项目计划直接复用；没有项目时使用私有 `~/.codex/continuity-plans/<task>/plan.md`。简单问答不建开发计划。中途变成长任务可以补建，但如实记录已发生的工作。

本 Skill 和脚本可独立于压缩模块使用，不启动任何编排框架。命令中的 `PLUGIN` 指本 Skill 上两级的插件安装根；不要猜旧全局路径。

1. `python3 "$PLUGIN/scripts/plan.py" init --task TASK --plan /abs/plan.md --session SESSION`。需求用表格第一列 `R01` 或 `## R01: ...` 标题；需求正文只维护在原计划中。
2. 对每项执行 `scope --task TASK --requirement R01 --inputs /abs/relevant/source ... --environment '宿主/版本/配置身份' --checks test acceptance`。仅声明实际相关输入；必要配置、消费者、安装入口都纳入。只有测试足够的项可省 acceptance，但必须在计划中解释，不得为通过而降标。运行环境变化时更新 environment。缺失路径也会记录，之后出现时会使旧证据过期。
3. 开发后从每项需求核对实现、用户入口、调用方、必要配置/数据/运行接续和失败/清理路径。保存实际核对材料，用 `record --task TASK --requirement R01 --kind implementation --status passed|gap --reason '结论及缺口' --evidence /abs/report ...` 登记。缺项继续实现。`check --task TASK --stage implementation` 全部通过后才宣称实现齐全；开发期间可以正常自测。
4. 做适用测试和真实环境验收，分别登记 `--kind test`、`--kind acceptance`。证据必须是实际命令/事件/返回值/产物；模型自报成功不能替代。失败登记 gap 并补齐。mock 只证明它覆盖的边界。
5. 测试与验收后，再逐项核对原计划预期效果、交付物与实际结果，登记 `--kind result`。执行 `check --task TASK --stage complete`，当前 owner 读取实际证据后才能裁定完成。程序只检查结构、哈希与阶段，不证明业务语义正确。

脚本自动保存输入和证据哈希；相关输入变化会使该项旧记录失效，其他项可以保留。勿将不断追加的日志、检查记录或计划状态文件本身混入源码 scope。计划正文、运行环境、配置或安装候选变化后，重新核对受影响项。

计划修订先保存原因，执行 `revise --task TASK --reason '依据'`。删除或改写既有需求还须 `--authorization /abs/user-scope-authorization`，引用实际用户范围修订，不能自己编造授权文件或删失败项。旧快照和回执保留。程序不能判断授权的真实性，owner 必须核对用户原话。需求以外的验收标准、步骤变更也必须核对是否降标，不以脚本未拒绝作为允许缩水。

压缩或换轮前，在已有 checkpoint 文字字段保存任务 ID、计划路径、修订、当前阶段、缺口、在途原身份和下一步；不要修改旧 schema，不覆盖他人任务理解。恢复后先读 `show --task TASK` 和原计划，核对当前输入，再继续原工作，禁止重复提交未确认副作用。

协作时 `bind --task TASK --session CHILD --role child --assigned R01 R02` 仅绑定所分范围；子会话不裁定整个任务完成。owner 不明时先核实，不抢占。一个会话换任务先 `unbind --session SESSION`，不删除任务数据。

合法阻塞或用户停止时，如实报告未完成与下一步，不伪造完成。Hook 只做提醒与恢复引用，不无限阻止结束，不新增发布、外部写入或权限授权。

关闭计划提醒：私有 `CODEX_PLAN_ROOT/config.json` 写 `{"enabled": false}`，或设置 `CODEX_PLAN_ENABLED=0`。默认根是 `~/.codex/continuity-plans`。关闭旧连续性 Hook 可单独设置 `CODEX_CONTINUITY_LEGACY_ENABLED=0`；两者数据独立，直接计划命令不依赖 Hook。
