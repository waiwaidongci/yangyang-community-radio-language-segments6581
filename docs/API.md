# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 双库留档接口

以 `serve --archive-config config.json` 启动时，同一端口额外挂载 `/v1/archive/*`
（也可用 `python3 -m service archive serve` 独立启动，默认 19920）。清单查询为
元数据只读，四人并发 p95 低于 120ms；逐段哈希只在恢复/校验时执行。

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /v1/archive/manifest[?library=a] | 双库留档清单、幸存库与清单指纹 |
| GET | /v1/archive/latest[?library=a&restore=1] | 最新一期元数据，或校验后恢复原稿 |
| GET | /v1/archive/episodes[?library=a] | 查档席期清单 / 期数最多的幸存库 |
| GET | /v1/archive/episodes/{episode_no}[?library=a&verify=1] | 按期号逐段校验并拼回原稿 |
| POST | /v1/archive/episodes[?library=a] | 幂等归档一期；不带 library 时双库复制 |
| POST | /v1/archive/plan | 按 `count`/`newest` 策略规划留存 |
| POST | /v1/archive/compare | 两种存法及多留期/牺牲复播日期的权衡 |

字段、容量与断网语义见 [双库留档与断网复播](ARCHIVE.md)。
