# Hermes 接入 Skill 补丁发布框架

## 接入方案

用 Hermes 的原生待审队列收集修改建议，用 SmartResearch 框架掌管两次批准、验证、提交和安装。新安装使用 `biz_concept_review`。已有发布流程以 Profile 的登记名称为准，按下面的迁移顺序切换。框架继续接受任意 Skill 和评估器，领涨概念的样本与判定写在 `market-agents/evals/`。

1. 在目标 Profile 设置 `skills.write_approval: true`。会话和后台复盘调用 `skill_manage` 时，Hermes 将操作保存到 `pending/skills/`。由接入脚本转成候选。操作者从框架审批入口签名。Hermes 的原生 `/skills approve` 会直接写入 Skill，这条命令不用于受管候选。
2. Hermes Cron 使用本地脚本任务扫描队列并推进框架的 `tick`。每次最多导入一个新建议和推进一个验证或发布步骤。无工作时静默，结果留在本地。当前自动触发以 Hermes 的分钟级本地调度为依据。
3. 首次签名确认候选与验证计划。用两个独立的 Hermes 一次性会话执行同一份案例，分别提供冻结的正式版和候选版。历史评估使用接入方提供并写入验证计划的案例，按同一输入检查排名和个股。未来样本由可信的样本发布方按相同接口提供，必须在候选批准后才可用。
4. 第二次签名确认经过验证的提交。框架发布专用 Git 仓库的引用。接入脚本验证回执，将发布的 `SKILL.md` 安装到当前 Profile 的实际加载路径。

## 安装和操作

代码位于 SmartResearch。运行状态位于目标 Profile 下的 `skill-release/`，包括 `control.json`、`workflow.json`、独立 Git 仓库、SQLite、导入的原始提案和发布回执。本机运行状态不进入 SmartResearch Git。Cron 启动脚本应放在目标 Profile 的 `scripts/` 下。

新安装从现用 Skill 创建初始 Git 快照，并用 `--historical-cases` 读取独立的历史案例文件。用现有 Hermes Python 在 SmartResearch 根目录运行。

```sh
/path/to/hermes-python -IB connectors/hermes/install.py \
  --profile "$HOME/.hermes/profiles/concept-blind" \
  --hermes-source "$HOME/.hermes/hermes-agent" \
  --historical-cases /path/to/historical-cases.json
```

接入先将 Skill 写入转为待审，保留现用 Skill 内容。使用 Hermes 安装中已有的 Python 和 DeepSeek 凭据。已有 `skill-release/workflow.json` 时可省略 `--historical-cases`，安装程序沿用现有计划。

在 SmartResearch 根目录运行以下查看命令。

```sh
PROFILE="$HOME/.hermes/profiles/concept-blind"
PYTHONPATH=framework python3 -B -m skill_release --config "$PROFILE/skill-release/workflow.json" list
PYTHONPATH=framework python3 -B -m skill_release --config "$PROFILE/skill-release/workflow.json" show PROPOSAL_ID
```

框架通过签名确认操作者批准的是哪份补丁和验证结果。由操作者在控制目录的 `allowed-signers` 写入一行 `operator ssh-ed25519 公钥内容`，实际公钥类型和内容从自己的 SSH 公钥文件读取。私钥留在操作者控制的环境。公钥暂未登记时，只能收集和查看提案。

管理员先用 `show` 检查补丁和冻结计划，再签第一次审批。以下例子假设已登记公钥，并填写要评审的提案 ID 和签名密钥文件路径。

```sh
PROPOSAL=填写提案ID
SIGNING_KEY=/path/to/your/local-signing-key
CONTROL="$PROFILE/skill-release/workflow.json"
APPROVAL_DIR="$(mktemp -d)"
PYTHONPATH=framework python3 -B -m skill_release --config "$CONTROL" request \
  "$PROPOSAL" candidate approve --reviewer operator > "$APPROVAL_DIR/candidate.json"
ssh-keygen -Y sign -f "$SIGNING_KEY" -n skill-release "$APPROVAL_DIR/candidate.json"
PYTHONPATH=framework python3 -B -m skill_release --config "$CONTROL" decide \
  "$PROPOSAL" candidate approve --reviewer operator --signature "$APPROVAL_DIR/candidate.json.sig"
```

当状态成为 `awaiting_release`，先查看 `show` 中的评估记录，再用同样的三步签新的 `release approve` 载荷。两次都可以改签 `reject` 并结束提案。第二次批准后由 Cron 发布和安装。框架详细命令见 [框架 README](../../framework/README.md#运行方式)。

## 已接入 Profile 的名称迁移

已签名或待审提案绑定原 Skill 名、基线和路径。先在原发布流程审批将退役工具和错误说明清除的补丁，等它通过验证并发布。随后登记同一内容的新名称，核对安装目录、Git 基线、评估器和新提案入口前，再停用旧名称的运行入口。历史提案以及签名继续用原名查询。可从当前 Profile 的 Skill 补丁审批页看两次审批状态。

## 日常研究与复盘记录

日常报告通过 DG 取数。SmartResearch 的 `market-agents/tools/review-records.cjs` 提供 `save_review_record`，接入为 Hermes 的 `review` MCP。它接收有效的 `YYYY-MM-DD` 日期，包括事实包原先未覆盖的日期。记录存到 `MARKET_REVIEW_RECORD_DIR` 指定的目录，默认是 `market-agents/records/`。初稿、证据、结论或待决问题及状态沿用原格式。相同输入重复保存会取回同一个记录 ID。运行失败或证据不足时可以保存 `partial`，记录不会发布 Skill 或变成已通过的验证样本。

迁移只替换目标 Profile 的记录工具，停止提供旧的回放查询入口并删除仓库里的旧事实包。保留历史会话、以往复盘记录和已经写进审批计划的历史评估案例。新安装从指定文件读取历史案例，文件是由评估方准备的 JSON 数组，每项包含唯一的 `id`、`input.facts` 和 `input.expected`。这些评估输入供审批用。日常任务工具只开放 DG 查询与复盘记录。迁移保留现用 Skill 的审批要求，引用清理可以作为单独的候选评审。

验证使用相同的本机 MCP 启动方式。正向检查旧范围之外的有效日期可以落盘、相同输入重复保存只得到一条记录，反向检查无效日历日期被拒绝。切换后读回 Hermes 的工具清单并保存 12 月 3 日的补录。一次保存只写一份 JSON，重试可读回同一条。切换期间保留原配置内容，可以用已有 Git 版本还原退役入口。迁移不重跑模型或行情，只使用已知会话和文件完成验收。

## 提供新的验证样本

目前 `future-cases/` 由可信的样本发布方供给。确认实际可用时间和预期结果后，把完整 JSON 一次性移入该目录。字段包括唯一的 `id`，带时区的 `available_at`，以及 `input.facts` 和 `input.expected`。`facts` 使用已冻结的同结构数据，包含 `report_date`、`previous_date` 和 `candidate_boards`。`expected` 按榜单顺序列出对象，每个对象包含板块 `code` 和按涨幅排序的股票代码数组 `stocks`。保留实际数据来源和版本。样本可用时间须晚于第一次批准。当前未配置自动生成新样本或发外部审批通知。

## 详细设计与边界

| 环节 | 实现与保护 |
| --- | --- |
| 候选入口 | 读取原生队列中的单次修改和有序批次。每批以同一已发布快照生成一个 Git diff，保留原生 ID 和内容摘要。可导入的提案自动进入第一次审批。 |
| 双版本评估 | `market-agents/evals/hermes_concept_evaluator.py` 按框架接口运行。隔离会话只收到自己的冻结 Skill 文本和同一份事实输入。报告中保留实际送入的 Skill 内容摘要、输出与检查结果。用现有计划中冻结或新安装时显式提供的历史案例核对榜单及板块内个股。未来样本使用只读的 `future-cases/` 队列，需要真实的样本可用时间、事实输入及已确认的预期。缺样本保持等待。 |
| 运行预算 | 每次只执行一个对照案例，由正式版和候选版各执行一次。单版本沿用现有工具 300 秒的调用上限作为初始运行预算，样本实测另行记录。成对执行总预算为两次单版运行合计 600 秒，小于 Hermes 本地脚本任务默认的 3600 秒。中断时复用框架已经持久化的样本，发行验收还要比较 Profile 文件和 Git 发布的文件。首轮配置采用框架 README 的一周示例窗口，待签署的计划列明未来样本下限。 |
| 发布和恢复 | 发布后比对 Git 父版和当前 Profile 文件。只替换登记的 `SKILL.md`，遇到外部手工改动停止安装。使用同目录原子替换，保留旧版摘要与收据，重复运行可以补齐记录。新会话读回实际版本。 |
| 权限范围 | 本地试接验证 Hermes 原生 Skill 写入会进入队列，审批仍需真实评审人私钥。运行身份与模型共用本机用户时，其他具备通用写入能力的工具仍需要独立进程权限或工具限制；这次接入不把 Profile 目录描述为系统级沙箱。 |

### Hermes 原生批量提案

现有发布框架负责两次批准、历史及未来验证和 Git 发布。Hermes 接入负责把原生操作转换成同一 Skill 目录内的文本差异。首批接入范围是对正文及参考 Markdown 的精确替换，以及新增参考 Markdown。替换必须命中一次。批次必须只涉及当前已登记 Skill，且安装内容与正式 Git 快照一致。以操作顺序更新内存快照，验证名称、正文和本地引用后才提交完整差异。创建、改名、删除或覆盖整份文件等操作保留待人工处理。

审批页同时列出已转换提案和待处理的原始记录。待处理记录显示原生 ID、操作及未导入原因。“退回原始提案”会核对页面读到的内容摘要，把原记录移到控制目录的退回归档。两条已人工发现业务口径错误的旧记录在当前 Profile 按内容摘要登记为待人工处理。后续原生提案带原始证据进入原有签名流程。不同原生 ID 独立处理。

安装前核对完整目录属于上一版或已发布版本。多文件发布在同一文件系统暂存完整候选目录，再原子交换目录。单个正文继续使用原子文件替换。安装收据写在验证目录读回后；如果交换成功而收据未写，下一轮读回一致后补记收据。原生记录须在候选持久化并核对原始字节后才归档。导入和退回使用同一个锁，重复扫描凭原生 ID 与内容摘要读取已有提案。

本地验收使用安装中相同的 Hermes Python 和独立 Profile，使用测试签名和确定性评估器。每个原生记录只读其文件和登记 Skill 的 Git 快照；安装前后各核对一次完整 Skill 目录。领涨评估器将每版的参考文档与对应正文一起装入隔离会话，并把整份快照的摘要写进证据。无需启动行情查询、模型或真实审批。异常测试覆盖重复扫描、批次中间出错、路径越界、引用缺失、已安装文件漂移和收据中断。

## 验收与恢复

1. 在隔离 Profile 核对实际 `skill_manage` 的暂存、桥接导入及重复导入。未批准的候选应保留 `proposed` 状态，原 Skill 和正式引用保持原版。
2. 用一次性测试密钥在隔离环境复验两次签名、历史样本、等待和恢复、对照结果核对及发布回读。真实未来样本和正式人的批准从运行状态独立读取，不用演示样本冒充。
3. 上线后回读当前有效配置、Cron 任务与 Profile 中的 Skill 版本。保留启用前配置快照。如需退出接入，用 `hermes --profile concept-blind cron pause 任务ID` 暂停该任务。保留待审记录和已签候选，再参考 `config.before.yaml` 恢复 `skills.write_approval` 原值。

[Hermes 签审队列说明](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills#gating-agent-skill-writes-skillswrite_approval) · [脚本调度](https://hermes-agent.nousresearch.com/docs/user-guide/features/cron#no-agent-mode-script-only-jobs)

在 SmartResearch 根目录用已有 Hermes Python 跑接入测试。该测试复用框架的隔离 Git、签名和案例夹具。

```sh
HERMES_SOURCE="$HOME/.hermes/hermes-agent" PYTHONPATH="$PWD:$PWD/framework:$PWD/framework/tests" \
  /path/to/hermes-python -B -m unittest discover -s connectors/hermes/tests
```
