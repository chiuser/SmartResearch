# 将 DG 数据工具接入 Hermes

SmartResearch 在这里保存 DG 的连接模板和安装步骤。Goldenshare 的 `lake_console/hermes/` 维护 MCP 服务、公开数据集目录，以及字段说明 Skill `biz_dg_market_data`。字段文档按 DG 资产定义生成。研究会话调用 MCP 时，可以用 `describe_dataset` 核对服务实际提供的字段。

## 准备 Goldenshare

使用本机已有的 Goldenshare、DG 数据环境和 Node.js。DG MCP 默认使用 Goldenshare 中 `lake_console/orchestrator/.venv/bin/python`。如果实际 Python 环境在别处，可在连接的 `env` 中设置 `DG_HERMES_DG_PYTHON` 为该解释器的绝对路径。

在获得本机依赖安装授权后，从 Goldenshare 的服务目录安装其 `package.json` 声明的依赖。下面的路径用本机 Goldenshare 的位置替换。

```sh
GOLDENSHARE_DIR=/absolute/path/to/goldenshare
npm --prefix "$GOLDENSHARE_DIR/lake_console/hermes" install
```

安装后的依赖位于 `lake_console/hermes/node_modules/`。连接使用 Node.js 的项目依赖查找规则。

## 配置 Hermes Profile

1. 复制 [MCP 连接模板](mcp.example.json)，把 `command` 换成本机 Node.js 的绝对路径，将 `args` 里的脚本换成本机 Goldenshare 的 `lake_console/hermes/server.cjs`。在 Hermes Desktop 的 **Capabilities → Connectors** 导入该配置。如果 Profile 已有名为 `dg` 的连接，编辑现有连接。
2. 在同一个 Profile 的 `config.yaml` 中，把 Goldenshare 的技能目录加入现有的 `skills.external_dirs` 列表。路径指向 `skills/` 这一层，Hermes 会由此加载完整的 `biz_dg_market_data` 及其引用。现有 Profile 若安装了同名 Skill，可通过 `skill_view` 核对实际加载的来源，避免旧副本优先。

```yaml
skills:
  external_dirs:
    - /absolute/path/to/goldenshare/lake_console/hermes/skills
```

需要技术指标时，在 `dg` 的 `env` 里加 `DG_HERMES_INDICATOR_COMMIT`，填写 Goldenshare 中已验证的完整 Git 提交号。指标 Python 解释器需要另行指定时，使用 `DG_HERMES_INDICATOR_PYTHON`。两个设置的默认值和运行要求以 Goldenshare 的 `lake_console/hermes/README.md` 为准。

## 连接验收

在使用该 Profile 的新会话中，先用 `skill_view` 查 `biz_dg_market_data`，确认其来源。然后调用 `search_datasets` 搜索「交易日历」，并以返回的 `trade_cal` 调用 `describe_dataset`。连接成功时可看到数据集字段和日期范围参数。启用了指标时，用 `list_indicators` 确认清单和结果里的 `source_commit`。

## 本地契约测试

改动目录、查询接口或 Skill 指引后，在 Goldenshare 根目录运行。以下命令使用已安装的 DG Python、Node.js 和 MCP 依赖。

```sh
lake_console/orchestrator/.venv/bin/python -B lake_console/hermes/render_dataset_docs.py --check
lake_console/orchestrator/.venv/bin/python -B -m pytest -p no:cacheprovider lake_console/hermes/test_data_tools.py
node --test lake_console/hermes/test_mcp.cjs
```

文档校验覆盖整个数据集目录。Python 测试用小样本核对读数、过滤、日期和错误分支。Node.js 测试由 MCP SDK 启动本机服务，读取模型可见的工具定义，核对真实详情和错误响应。参数、返回字段、单位或数据日期发生过偏差时，增加能复现原问题的样本。新增开放数据集时，再用已知正式分区做最小只读验收。

[Hermes MCP 配置参考](https://hermes-agent.nousresearch.com/docs/reference/mcp-config-reference) · [外部 Skill 目录与加载优先级](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills#external-skill-directories)
