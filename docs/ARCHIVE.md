# 双库留档与断网复播

`service.archive` 在既有 SQLite 快照工具之外，提供面向节目期号的双库留档：

- 一期节目（`episode_no` 期号 + `replay_date` 复播日期）的原稿是**有序片段**
  （segments）列表；片段按 SHA-256 内容寻址，同一内容只存一份，**各期所需片段
  可共用**。
- 两个留档库（默认 id `a`、`b`）各有独立的字节容量上限（`capacity_bytes`），
  也可另设期数上限（`capacity_episodes`）。
- 同一期号在一个库内**只计一次**：重复提交相同内容是幂等 no-op，备份指纹不变；
  同一期号提交不同内容返回 `episode_conflict`。
- 期指纹只覆盖期号、复播日期与有序片段摘要，与查询次数、审计时间、文件 mtime
  无关——同一期节目查多少次，指纹都不变。

## 磁盘布局

```text
<library-root>/
  archive.sqlite3        # 期号、片段位置、容量用量与清单索引（WAL）
  segments/<sha256>      # 内容寻址的片段载荷，文件名即指纹
```

库是目录而不是单个快照文件；`archive.sqlite3` 可随业务库一样用
`python3 -m service snapshot` 另行做整库一致性快照。

## 目录式配置

`archive config.json`：

```json
{
  "name": "海岸电台双库",
  "libraries": {
    "a": {"root": "/data/archive-a", "capacity_bytes": 20971520},
    "b": {"root": "/data/archive-b", "capacity_bytes": 10485760}
  }
}
```

也可以不用配置，直接给 `--root-a/--root-b/--capacity-a/--capacity-b`，
或设置 `ARCHIVE_CONFIG`、`ARCHIVE_A_ROOT`、`ARCHIVE_B_ROOT` 等环境变量。

## 节目目录格式

```json
{
  "episodes": [
    {
      "episode_no": 12,
      "replay_date": "2026-12-06",
      "title": "港湾之声 第12期",
      "segments": ["普通话开场片段", "西班牙语锚点片段", "结尾片段"]
    }
  ]
}
```

片段也可以是 `{"text": "..."}`、`{"data": "<utf-8 文本>"}`、
`{"base64": "..."}` 或 `{"sha256": "...", "length": 123}` 形式的引用。
同一摘要允许在一期的不同位置重复出现（如重复片头），存储只计一次，复播时按
位置逐段拼回。

## 两种存法与取舍

容量不足时，规划器在「片段并集字节成本」下选择保留集合，提供两种策略：

- `count`（查档席优先）：最大化完整可留的期数，精确分支限界求解，多个最优
  解中取占用字节最小者。
- `newest`（播出席优先）：按复播日期从新到旧贪心，先保证最新一期能整体落库，
  再依次纳入次新期。

`compare` 同时给出两套方案与明确的权衡指标：

```sh
python3 -m service archive compare \
  --input catalog.json --capacity-bytes 100
```

输出中的 `tradeoff` 含 `episode_gain_count_minus_newest`（count 多留几期）、
`replay_date_gain_newest_minus_count_days`（newest 新多少天）、
`count_retains_extra` / `newest_retains_extra` 与结论文字。典型夹具下
count 保留第 1、2 期（最新复播日期 2026-02-01），newest 只保留第 3 期
（2026-03-01）——**换存法若能多留一期，就得牺牲复播日期，反过来也一样**。

把某种存法真正落到某个库：

```sh
python3 -m service archive apply --config config.json --lib a \
  --input catalog.json --policy count
python3 -m service archive apply --config config.json --lib b \
  --input catalog.json --policy newest
```

`apply` 默认驱逐不在计划内的旧期并清理无引用片段（`--no-evict` 可关闭）。

## 断网与两个席位

任一库断网（目录/索引不可达，或显式 `mark_offline(True)`）时，清单接口把该库
列入 `offline`，只从 `survivors` 路由：

- 播出席恢复尽量新的一期：`archive latest --restore`（跨幸存库取
  `(replay_date, episode_no)` 最大且片段齐全的一期，逐段校验后拼回原稿）。
- 查档席要尽量多期原稿：`archive episodes`（默认选择完整期数最多的幸存库，
  返回全部期清单；`--lib a` 可指定）。

值班员按留档清单从幸存库按期号复播：

```sh
python3 -m service archive manifest --config config.json
python3 -m service archive restore --config config.json --lib a --episode 12
```

`restore` 返回每段的 `position/digest/ok` 与拼回的 `manuscript`；任一段缺失或
摘要不符分别返回 `segment_missing` / `segment_corrupt`（CLI 退出码 2，
结构化错误码）。跨库恢复时不传 `--lib`，会按顺序在幸存库中查找并在某库片段
损坏时尝试另一库。

其他常用命令：

```sh
python3 -m service archive init  --root /data/archive-a --capacity-bytes 20971520
python3 -m service archive add  --config config.json --lib a --input episode.json
python3 -m service archive add  --config config.json --both --input episode.json
python3 -m service archive plan --input catalog.json --capacity-bytes 20971520 --policy newest
python3 -m service archive serve --config config.json --host 127.0.0.1 --port 19920
```

所有 `archive <command>` 都有等价的扁平别名 `archive-<command>`
（如 `archive-manifest`、`archive-restore`），与既有 `snapshot` 风格一致。

## HTTP 接口

独立归档服务：`python3 -m service archive serve --config config.json`
（默认 127.0.0.1:19920）。也可以在主 API 上挂载：

```sh
python3 -m service --db state/service.sqlite3 serve --archive-config config.json
```

挂载后与业务接口同端口提供：

| 方法与路径 | 用途 |
| --- | --- |
| `GET /v1/archive/manifest[?library=a]` | 双库/单库留档清单（元数据，含清单指纹） |
| `GET /v1/archive/latest[?library=a&restore=1]` | 最新一期元数据或校验后恢复 |
| `GET /v1/archive/episodes[?library=a]` | 查档席期清单/最优幸存库 |
| `GET /v1/archive/episodes/<no>[?library=a&verify=1]` | 按期号逐段校验恢复原稿 |
| `POST /v1/archive/episodes[?library=a]` | 归档一期（body 为节目对象，或 `{"episode": {...}}`；不带 library 则双库复制） |
| `POST /v1/archive/plan` | `{"episodes":[...], "capacity_bytes":N, "policy":"count|newest"}` |
| `POST /v1/archive/compare` | 两种存法与权衡指标 |

清单查询只读 SQLite 索引并带进程内缓存（写入后失效），不做逐文件哈希；
四人并发查单的 p95 远低于 120ms（回归测试
`tests/test_dual_archive_feature.py` 以 4 线程 × 25 次断言 p95 < 120ms）。
逐段哈希只在 `restore`/`verify` 时执行。

## Python API

```python
from service.archive import DualArchive, compare_plans

dual = DualArchive.from_config("archive-config.json")
dual.archive_episode(episode)                 # 双库幂等留档
dual.manifest()                               # 留档清单（热路径）
dual.restore_newest()                         # 播出席：幸存库最新一期
dual.archive_desk_list()                     # 查档席：期数最多的幸存库
dual.restore_episode(12)                      # 值班员：按期号逐段对稿
report = compare_plans(catalog, capacity_bytes=100)
dual.apply_strategy("a", catalog, policy="count")
```

兼容导入路径：`service.dual_archive`（`DualArchive`、`ArchiveLibrary` 等）、
`service.dual_library`、`service.archive_store`。
