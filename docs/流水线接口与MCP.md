# 流水线接口与 MCP

本文记录流水线对外的三个接口层，以及为支持它们在内核里新增的状态约定。
Web 控制台可以直接按本文档实现，不需要再改内核。

## 三层结构

```
入口层   Web 控制台 / Agent(MCP) / CLI
   ↓
服务层   HTTP API（待建） / MCP server（已建）
   ↓
内核层   run_book.py（已有，唯一实现）
   ↓
TTS worker · 产物目录 · 断点状态
```

内核是唯一实现，上面两层都只做「启动 + 读状态 + 列产物」，不含任何音频逻辑。
这样后续加 Web 端不必重写，也不会出现两套行为不一致。

## 内核状态约定

### `outputs/_state/<书名>.json`

断点续跑只看 `chapters[*].status`。下面三个字段是给外部消费者看的，
它们回答的是「现在在干什么」，而不是「哪些做完了」：

| 字段 | 内容 | 为什么要它 |
|---|---|---|
| `run` | `pid` / `started` / `status` / `job_id` / `mode` / `range` / `targets` / `finished` | 没有它，外部无法区分「上次跑了一半的残留状态」和「正在跑」 |
| `current` | `num` / `title` / `since` / `stage` | 前端要知道「当前第几章」，而不是只知道总数 |
| `worker` | `alive` / `restarts` / `pid` | 合成进程挂了但调度器还在，会表现为进度长时间不动，需要能看出来 |

`run.status` 取值：`running` / `finished` / `stopped`（有致命错误）/ `nothing_to_do`。
进程被强杀时 `finally` 不执行，`status` 会停在 `running`，此时用 `pid` 存活与否校正。

`run.targets` 是**本次要跑的章号**，不是全书章节。进度必须按它算，
否则补跑 3 章会显示成 `3/461`。

### `outputs/_state/<书名>.events.jsonl`

一行一个 JSON，追加写，崩溃安全。前端按 `ts` 过滤出本次运行即可。

| kind | 关键字段 |
|---|---|
| `run_start` | `book` `targets` `selected` `mode` `tempo` `pid` |
| `chapter_begin` | `chapter` `title` `stage`（synth / annotate） |
| `chapter_start` | `chapter` `segments`（worker 开始合成，已知总段数） |
| `segment` | `chapter` `done` `total` `role` `dur` `cached` `failed` |
| `phase` | `chapter` `phase`（concat：进入拼接） |
| `chapter_done` | `chapter` `duration` `segments` `elapsed` |
| `chapter_failed` | `chapter` `reason`（failed / needs_cast） `detail` `failed_segments` |
| `chapter_skipped` | `chapter` `reason` `detail`（音色闸门拦截） |
| `fatal` | `chapter` `detail`（LLM 欠费/鉴权，整批停止） |
| `run_end` | `status` `ok` `failed` `needs_cast` `fatal` |

启动时会裁到最近 6000 行，避免 461 章的书把文件写到十几万行。

**为什么不用日志正则**：`progress.py` 靠 `[合成] 第N章` 这种措辞解析，
日志改一个字就失效，且拿不到段级进度。事件流是稳定的机器格式。

## MCP 工具

启动方式（stdio，一行一个 JSON-RPC 消息）：

```
envs\qwen3tts\Scripts\python.exe tools\mcp_server.py
```

配置到 `~/.workbuddy/mcp.json`（已写入）：

```json
"audiobook": {
  "type": "stdio",
  "command": "D:\\path\\to\\Book2Audio\\envs\\qwen3tts\\Scripts\\python.exe",
  "args": ["D:\\path\\to\\Book2Audio\\tools\\mcp_server.py"],
  "env": { "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8" }
}
```

| 工具 | 作用 |
|---|---|
| `list_books` | 列出所有书：总章数、已完成、成品 mp3 数、待处理章节、未完成章号 |
| `start_job` | 启动跑批，立刻返回 `job_id`，任务在后台独立进程 |
| `job_status` | 进度、当前章段、失败原因、进程存活、日志尾部；不传 id 列最近 5 个 |
| `list_outputs` | 列成品 mp3 / srt / lrc |
| `stop_job` | 终止进程树，已完成章节保留，下次自动断点续跑 |

`start_job` 参数：`book`（必填）、`chapters`（`1-10` / `3,7,9` / `2-4,8`）、
`tempo`（0.7–1.3）、`force`、`annotate_only`、`skip_annotate`。

任务记录落在 `outputs/_jobs/<job_id>.json`，日志在 `logs/jobs/<job_id>.log`。

## 实现上的三个坑

**1. 必须用项目自己的解释器。**
`torch` / `numpy` 只装在 `envs/qwen3tts`。MCP 客户端可能用系统 Python 拉起本服务，
若直接 `sys.executable` 派生 run_book，worker 会在 `import numpy` 就崩，
报错却是 `write failed: Invalid argument`——因为管道另一端早就死了，
这个错误信息完全指不到真原因。现在按 `AUDIOBOOK_PYTHON` → `envs/qwen3tts` → `sys.executable`
的顺序解析。

**2. 关联任务不能用 pid。**
`envs/qwen3tts/Scripts/python.exe` 是 uv 的启动器（46 KB），它再创建真实解释器。
`Popen` 返回的 pid 与 `run_book` 里 `os.getpid()` 差一个进程。早期用 pid 匹配，
任务跑完了仍被判成 `exited_early`，`stop_job` 也杀错了对象。
现在任务与状态通过 `--job-id` 关联。

**3. 进程隔离做不到彻底。**
`DETACHED_PROCESS` 只脱离控制台，进程仍是父进程 job object 的成员。
`CREATE_BREAKAWAY_FROM_JOB` 才能真正脱离，但要求宿主允许，多数环境直接
`WinError 5`。实际得到哪一级隔离记在 job 的 `isolation` 字段里：
`breakaway` 表示客户端退出也不影响，`detached` 表示客户端整个退出时可能被一并终止
（进度不丢，重新 `start_job` 会断点续跑）。

## 未做的部分

- HTTP API 层与 Web 前端：按上面的状态约定，接口只需 `POST /jobs`、
  `GET /jobs/{id}`（返回 `job_progress` 同样结构）、`GET /jobs/{id}/events`（SSE 读事件流）、
  `GET /files/*`（静态产物）。
- 配乐（BGM）：仍走独立的 `tools/batch_bgm.py`，不在跑批主链路里，
  因为它需要人耳确认混音比例，不适合无人值守自动跑。
- 多用户与鉴权：当前定位是单机自用。
