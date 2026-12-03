# 值班操作

管养仓配员可在终端用 `PYTHONPATH=src python3 -m coverwatch demo --dirty` 复核登记册变更。

1. 查看 `initial` 下的业务结果及其版本。`changes.feed.rejected` 列出应退回的数据行。
2. 使用 `current.binding` 核对新目录、词典、限制和观测世代。`signals.reason` 告知某个建议所用的兜底来源。
3. 使用新的请求编号重试被版本变化拦下的回读。若需要恢复目录内容，先通过 `versions` 取当前世代，再用 `load restore` 提交恢复请求。

`sample_data/working_register.json` 是值班开始时的登记。`sample_data/operational_changes.json` 给出来源重发、冲突条目、过期时段及迟到的观测。运行目录 `state/` 存放 SQLite 持久化数据。启用多进程查询时只共享数据库卷，避免运行中复制 WAL 文件。

供方更正与撤回通过 `load observations` 提交：观测行带 `record_id` 与 `corrects` 表示更正估时，`operation: withdraw` 加 `origin` 与 `retracts` 表示撤回。被拒行以 `record_retracted`、`conflicting_observation` 等原因列入 `rejected`；同一 `record_id` 重发不会重复生效。
