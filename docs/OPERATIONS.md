# 运维说明

CLI 及 HTTP 使用同一 SQLite 文件。SEARCH_DB 可配置路径，SEARCH_HOST
和 SEARCH_PORT 可配置 HTTP 监听。默认绑定 127.0.0.1:8080。服务面向可信操作人员，
对外部署时由调用方提供认证、网络访问控制和 TLS。

连接开启外键校验，WAL 允许读取已提交快照。动作、审计及可选回执在同一写事务内
提交。业务拒绝会完整回滚当前动作。只读审计可以和业务动作并行。

维护时用 SQLite 的备份接口创建一致备份。恢复前停止进程并确认目标路径；
重启后运行 `python3 -m service.probe` 检查状态。容器重建时保留 Compose 卷。

节目双库留档（期号指纹、片段共用、两库容量、断网幸存复播与 count/newest
存法权衡）见 [双库留档与断网复播](ARCHIVE.md)：CLI 入口为
`python3 -m service archive ...`（含 `archive-manifest` 等扁平别名），
也可用 `archive serve` 或 `serve --archive-config` 暴露 `/v1/archive/*` 接口。
