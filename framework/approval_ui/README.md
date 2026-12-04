# Hermes Desktop 的 Skill 补丁审批

打开 Hermes Desktop 左侧的「Skill 补丁审批」，页面读取当前 Profile 中已接入框架的提案。切换 Profile 后，页面显示该 Profile 的审批。

1. 第一次使用，在页面选择「绑定本机签名」，按 macOS 提示确认。公钥登记到当前 Profile。系统硬件保管私钥。
2. 打开待批准验证的提案，查看差异和验证计划，点「同意进入验证」并完成系统确认。历史及未来验证随现有调度进行。
3. 状态变为「待批准发布」后，打开各案例的检查、正式版和候选版证据。满意时点「批准发布」并完成系统确认。已批准或发布的状态会显示在原提案上。

任一审批阶段都可以拒绝。关闭或取消系统提示会保留原状态。页面打开时自动刷新，也可点「刷新」。现有的 CLI 公钥和审批仍可继续使用。如果 Profile 已绑定另一把公钥，页面会保留已有身份并提示从原入口审批。

同一页面也显示 Hermes 的原始建议。打开一条记录可看操作、原生编号和未导入原因。可以在页面退回原始提案，归档保留全文。已导入的记录在正式提案里显示来源编号，仍通过两次审批发布。

## 首次安装

使用当前 Hermes 已有的 Python。在 SmartResearch 根目录执行：

```sh
/path/to/hermes-python -IB framework/approval_ui/install.py \
  --profile "$HOME/.hermes/profiles/concept-blind" \
  --hermes-source "$HOME/.hermes/hermes-agent"
```

需要已接入的 Skill 发布框架、已有的 macOS 编译工具和支持 Secure Enclave 的本机。安装在当前 Profile 启用网关插件，并向 Hermes Desktop 注册侧栏页面。侧栏若未刷新，可从 ⌘K 运行 `Reload desktop plugins`。安装时不会登记签名身份。执行框架通用测试的命令见 [框架 README](../README.md#测试)。

源码由 `service.py`、`macos_signer.swift` 和 `hermes/` 组成。Hermes 专用界面和网关适配器在 `hermes/`。Swift 程序调用系统的用户确认，输出现有框架可验签的 SSH 签名。运行状态存放在目标 Profile 的 `skill-release/`。安装器可用于同一路径重新部署。只更新界面和路由时加 `--reuse-signer`，由现有签名程序继续提供本机确认。后端路由已在运行中的网关挂载过时，待会话空闲后用 Hermes 正常重启流程加载新路由。
