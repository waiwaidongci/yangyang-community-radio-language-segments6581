# 社区广播节目巡回录播文本的语种片段的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`find-aligned-radio-excerpts` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `open-evidence-shelf` | `clock` |
| 2 | `register-audience` | `epoch` |
| 3 | `stage-radio-segment-edition` | `accepted`、`rejected` |
| 4 | `stage-radio-segment-edition` | `replayed` |
| 5 | `publish-radio-segment-edition` | `generation` |
| 6 | `find-aligned-radio-excerpts` | `decision`、`edition` |
| 7 | `open-radio-alignment-question` | `turn`、`decision` |
| 8 | `prepare-evidence-copy` | `status` |
| 9 | `issue-evidence-copy` | `status` |
| 10 | `stage-radio-segment-edition` | `accepted` |
| 11 | `find-aligned-radio-excerpts` | `decision`、`generation` |
| 12 | `publish-radio-segment-edition` | `generation` |
| 13 | `read-current-evidence` | `changed`、`decision` |
| 14 | `issue-evidence-copy` | HTTP 410 |
| 15 | `diagnose-radio-anchor-timing` | `diagnostic`、`issuable` |
| 16 | `record-evidence-diagnostic` | `diagnostic`、`issuable` |
| 17 | `stage-radio-segment-edition` | `accepted` |
| 18 | `publish-radio-segment-edition` | `generation` |
| 19 | `record-evidence-diagnostic` | `diagnostic`、`issuable` |
| 20 | `diagnostic-run-history` | `runs` |
| 21 | `refine-evidence-question` | `turn`、`decision` |
| 22 | `prepare-evidence-copy` | `status` |
| 23 | `issue-evidence-copy` | `status`、`edition` |
| 24 | `revoke-audience` | `epoch` |
| 25 | `read-current-evidence` | HTTP 403 |
