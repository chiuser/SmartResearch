# Skill 补丁发布框架

模型提交补丁，人批准进入验证。程序比较正式版与候选版，先回放已知案例，再等待候选冻结后才可用的新样本。第二次人工批准后，程序把经过验证的候选提交发布到指定 Git 引用。

[方案、详细设计和验收矩阵](DESIGN.md) · [Hermes Desktop 审批页](approval_ui/README.md)

## 运行方式

需要 Python 3.11 或以上、Git、支持 `ssh-keygen -Y` 的 OpenSSH，以及 POSIX 文件锁。框架使用 Python 标准库。进入本目录后使用 `python3 -B -m skill_release --config /绝对路径/config.json`，后接下表命令。

| 命令 | 用途 |
| --- | --- |
| `propose SKILL --base COMMIT --patch change.diff --reason TEXT --evidence REF` | 提交针对当前版本的统一 diff。可以重复传 `--evidence`。 |
| `list`、`show ID` | 查看待审提案、具体 diff、验收证据和发布收据。 |
| `request ID candidate approve --reviewer PRINCIPAL` | 输出第一次批准所需签名的原始载荷。 |
| `decide ID candidate approve --reviewer PRINCIPAL --signature FILE` | 验签并登记候选。可以用签过名的 `reject` 结束提案。 |
| `tick [--proposal ID]` | 推进一步。处理一个历史样本、一个已就绪的新样本或一个获批发布。 |
| `request ID release approve --reviewer PRINCIPAL` | 输出绑定到这次验收报告的第二次审批载荷。 |
| `decide ID release approve --reviewer PRINCIPAL --signature FILE` | 验签并允许随后提交。 |
| `publish ID` | 立即执行第二次批准后的 Git 发布，重复执行可读回原收据。 |

用指定身份的 SSH 私钥签署载荷，例如先把 `request` 的标准输出原样保存为 `approval.json`，再执行 `ssh-keygen -Y sign -f /path/to/reviewer-key -n skill-release approval.json`。把生成的 `approval.json.sig` 交给 `decide`。评审人签署前可用 `show ID` 核对差异和证据。签署后的任何载荷字节变化都会使验签失败。

## 接入配置

管理者准备一个已存在正式分支的 bare Git 仓库和 OpenSSH allowed-signers 文件，里面记录评审身份和公钥。下面的样本数、观察时长与超时演示配置格式，实际值由接入方根据验证条件设置。仓库、状态库和公钥文件的相对路径以配置文件目录为准。

```json
{
  "name": "skill-review",
  "repository": "skills.git",
  "release_ref": "refs/heads/skills",
  "database": "state.sqlite",
  "allowed_signers": "allowed-signers",
  "skills": {
    "example": {
      "path": "skills/example",
      "adapter": ["/path/to/python3", "/path/to/evaluator.py"],
      "timeout_seconds": 90,
      "historical": [{"id": "regression-01", "input": {"snapshot": "fixture-01"}}],
      "future_minimum": 2,
      "future_window_seconds": 604800
    }
  }
}
```

## 验证程序接口

框架在 `adapter` 的参数末尾增加操作名，通过标准输入传入一个 JSON 值，从标准输出读取一个 JSON 值；诊断信息请写标准错误。

- `discover` 收到提案、Skill 名、验证起点、当前时刻、截止时间以及已使用的样本 ID。返回 `null` 表示等待。找到样本就返回含 `id`、`available_at` 和 `input` 的对象。样本 ID 应稳定，`available_at` 应来自数据实际发布记录并带时区。可将样本的来源、数据版本、截至时间及输入指针放在 `input` 中。
- `evaluate` 收到阶段、案例、提案以及 `baseline`、`candidate` 两份由 Git 导出的独立目录与版本。用同一个案例运行两份 Skill，验证实际加载的内容，并返回对应版本、可追溯证据和比较检查。检查状态是 `pass`、`fail` 或 `inconclusive`。有失败即结束候选，证据不足留待重试。评估器应在自己的运行目录保存结果，两个 Skill 快照供读取。

评估器输出形状如下。示例版本和证据引用用实际值填写。

```json
{
  "baseline": {"revision": "BASE_COMMIT", "evidence": "baseline-run-id"},
  "candidate": {"revision": "CANDIDATE_COMMIT", "evidence": "candidate-run-id"},
  "checks": [
    {"id": "existing-behavior", "status": "pass", "evidence": "comparison-record"}
  ]
}
```

同一个受信评估器负责取证和判定。它应从实际运行得到加载版本和判定依据，尤其要防止模型评错版本，或直接用候选 Skill 的文字生成自我评价。框架核对返回的版本与冻结版本、检测导出文件被改写，并把证据绑定到第二次批准。

## 调度和权限

把 `tick` 接到 Hermes Cron 或系统调度器。每次调用推进一个样本或一次已批准的发布。工作目录、配置路径和评估器路径用绝对路径，状态与候选版本随重启保留。模型可以通过受控命令提交补丁、查看状态和推进任务；评审人持有私钥。

将控制程序、配置、公钥清单、状态库和正式 Git 仓库放在模型通用文件工具无权写入的身份下。使用独立身份或受控服务提供上述动作。若模型与控制程序共享任意本机写权限，模型可以直接改变那些文件，签名门禁的保护边界随之失效。

Git 发布收据证明正式引用已切到哪个提交。使用 Hermes 时，部署端应根据收据安装或导出该提交，并另行读回 Hermes 的实际加载版本。

## 测试

从 `framework/` 目录运行。

```sh
TMPDIR=/private/tmp python3 -B -m unittest discover -s tests -v
```

测试在隔离目录中创建真实 Git 仓库和临时评审密钥。两种不同任务都通过相同 CLI 完成审批、双版本执行和 Git 发布。测试适配器读取导出的文件，按各自的规则产生可独立核对的结果。
