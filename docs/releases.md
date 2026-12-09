# 变更发布

导入采用按记录单调递增的序列号。同序列重放只允许内容完全相同。撤回使用 withdrawn=true。
把一页的 ceiling 和返回的 after 带到下一页，可以稳定遍历一次相同的草稿输入区间。

线上返回 generation、revision 和 snapshot，可复核实际使用的发布、策略和文档快照。
预览在同一事务上读取草稿输入和策略。发布可以比较 expected_high_water、expected_checksum 或 expected_preview_checksum。
同时指定 examples 和 require_match=true 时，发布要求每条业务样例命中预期首条结果。
发生写竞争时，先读当前发布，再由操作人决定是否重新提交。

回滚使用目标历史版本的成员范围，在里面使用现行记录和现行策略。已撤回的数据继续保持撤回。

可观察查询把命中结果挂到当时的 generation。回执只接受实际曝光的条目及同一身份，重复事件计一次。

## 月底承印商复盘

`/v1/vendor-review?generation=…`（命令行 `review`）返回该发布（本月）与其父发布（上月）两段口径一致的读数。每个承印商给出 `exposures`、`selections` 和 `selection_rate = selections / exposures`，本月、上月并列，无流量的承印商该比率为 null。

整体给两个数字，避免只看整批被流量结构误导：

- `equal_weight_selection_rate`：先算每家自己的选用率，再对有流量的承印商取简单平均。每家一票，曝光量相差十倍也不会让大厂盖过小厂，是和上月可比的整体口径，`rate_change` 给出环比差。
- `pooled_selection_rate`：总选用数除以总曝光数的流量加权口径，仅作对照并明确标注。各家全变差时它仍可能因流量向高选用率厂商集中而上升。

读数按 generation 读取不可变历史，发布切换失败时线上仍指向上一版，旧版读数保持不变。回执重试沿用 `(impression,item,event)` 去重，同一条回执重复提交只计一次。曝光在记录时同步写入规范化的 `exposures` 表，复盘走覆盖索引聚合，十万条曝光的回读在 250 毫秒内完成。

如果导入草稿或回滚后的在线成员范围与输入不一致，业务操作返回版本冲突。发布员明确发布后，业务操作才会继续。
