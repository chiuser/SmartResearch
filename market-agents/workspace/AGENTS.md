# 收盘行情研究

收到查询某日领涨板块、领涨概念或板块内领涨股的任务时，主动通过 Hermes 的 `skill_view` 加载 `concept-review`，然后执行 [领涨概念复盘 Skill](skills/concept-review/SKILL.md)。已预加载该 Skill 时，直接按已加载的规则执行。用户用一句话给出目标和日期即可。用户在本次会话中明确确认的口径，可以用于完成当前及其明确指定的后续任务。
