# Book2Audio

把一本小说（epub / txt）自动做成**分角色有声书**：旁白 + 各个角色分别配音，带情绪与语气标注，输出响度标准化的 mp3。

> **本仓库不包含书籍、模型权重和音频成品。** 模型（12.7 GB）与 Python 环境（7.7 GB）都要自行准备，书籍另有版权限制。

> ⚠️ **前端尚处于开发阶段，还不完善。** 网页控制台目前只覆盖常用的查看与辅助操作，功能不全、交互和稳定性都可能随时变动，不建议作为唯一入口。
> 更推荐通过 **WorkBuddy 等 Agent 工具（MCP）** 来驱动整条流水线——解析、标注、合成、后期都能用工具调起来，前端更多是给你看进度、验结果的窗口。MCP 接口说明见 `docs/流水线接口与MCP.md`。



---

## 为什么值得用

**① 真·分角色，不是把书念一遍**

普通 TTS 全书共用一把嗓子，多人对话全靠听众猜是谁在说。这里是**同一章内按角色切换音色**：旁白用沉稳中性嗓，14 岁少年、42 岁汽修厂老板、72 岁老太太各自独立。一本 460 章的书可以配 34 个音色。

**② 说话人归因交给 LLM，不靠正则猜**

「他说」这类线索在小说里经常缺席，正则覆盖率很低。这里用 LLM 逐章标注每句话的说话人和语气，书中实测归因准确率 100%，代价只有约 50 秒/章。

**③ 音色闸门：宁可停下，不糊弄**

标注时若发现未知角色超过阈值，该章**直接不合成**并列入待补清单。这是为了避免「所有男性角色都由旁白念」这种灾难——返工要重跑全部已合成章节，一次错就是几十小时 GPU 时间。

**④ 8 GB 显存能跑完一整本书**

1.7B 模型单章显存峰值 4.06 GB（RTX 4060 Ti 实测）。重点不是「能加载」，而是能连续跑上百小时不 OOM：合成进程常驻，省掉每章约 60 秒的模型冷启动。

**⑤ 100 小时的活，中断不白干**

按章写盘，进程被杀、断电、关浏览器都不影响——重新启动自动跳过已完成章节。任务跑在独立后台进程里，关掉控制台照样继续。

**⑥ 出片直接能发**

全片响度标准化到 -16 LUFS、真峰值 -1.5 dBTP，实测偏差 0.2 LU 以内。拖进剪辑软件不需要再手动拉音量。

成品格式是 **24 kHz 单声道 mp3（LAME VBR `-q:a 2`，实测约 63–65 kbps）**——这是 Qwen3-TTS 的原生采样率，不做升采样。有声书是人声单声道，这个规格足够，平均 7:40 一章约 3.5 MB。

**⑦ 标注与合成自动并行**

标注走网络、合成吃 GPU，两条流水线重叠执行：合成第 N 章时已经在标注第 N+1 章。几百章规模下，约 6.5 小时的标注时间被完全隐藏。

**⑧ 有可视化，不用翻日志**

数百章的状态用一张网格铺开，一眼看出哪些完成、哪些失败、哪一章缺音色。点开任意章节能看剧本片段与合成记录，任务页能直接看被清洗过的运行日志。

**⑨ 失败不会静默降级**

外部 LLM 欠费或 Key 失效时立刻停止派发新任务，而不是降级继续跑；单章失败不影响其它章节，失败原因写进状态文件并在界面上聚合展示。

> 成本是真实的：**单章约 15 分钟（其中 13 分钟是纯 GPU 合成）**，数百章约 100 小时。  
> 这不是一个「点一下等五分钟」的工具，它的价值在于把 100 小时的重复劳动变成一条可中断、可续跑、可视化的流水线。

---

## 环境要求

| 项目     | 要求                 | 说明                                     |
| ------ | ------------------ | -------------------------------------- |
| 系统     | Windows 10 / 11    | 启动脚本、`nvidia-smi` 查询、路径处理都按 Windows 写的 |
| GPU    | NVIDIA，≥8 GB 显存    | 实测 RTX 4060 Ti 8GB，单章峰值 4.06 GB        |
| 磁盘     | ≥35 GB             | 模型 12.7 GB + 环境 7.7 GB + 中间产物         |
| Python | 3.10（项目自带 3.10.22） | 不需要预装，`python\` 目录里有                   |
| LLM    | 任意 OpenAI 兼容接口     | 用于剧本标注，需自备 API Key                     |

**没有 GPU 跑不起来。** 不是慢一点的问题，Qwen3-TTS 的部分算子要求 CUDA。

---

## 快速开始

### 1. 下载模型（三个，合计 12.7 GB）

| 模型 | 体积 | 用途 | 下载地址 |
|---|---|---|---|
| **Qwen3-TTS-12Hz-1.7B-Base** | 4.23 GB | 音色克隆，主力引擎 | [ModelScope](https://modelscope.cn/models/Qwen/Qwen3-TTS-12Hz-1.7B-Base) · [HuggingFace](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-Base) |
| **Qwen3-TTS-12Hz-1.7B-VoiceDesign** | 4.21 GB | 用文字描述造新音色 | [ModelScope](https://modelscope.cn/models/Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign) · [HuggingFace](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign) |
| **Qwen3-TTS-12Hz-1.7B-CustomVoice** | 4.21 GB | 预置音色 | [ModelScope](https://modelscope.cn/models/Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice) · [HuggingFace](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice) |

官方合集页（后续出新版本会挂在这里）：

- ModelScope：<https://modelscope.cn/collections/Qwen/Qwen3-TTS>
- HuggingFace：<https://huggingface.co/collections/Qwen/qwen3-tts>

**目录必须落成这样**，代码里按此路径硬编码读取：

```
models/Qwen3-TTS/
├── Qwen3-TTS-12Hz-1.7B-Base/
│   ├── config.json
│   ├── model.safetensors      （分片的话所有分片都要在）
│   └── ...
├── Qwen3-TTS-12Hz-1.7B-VoiceDesign/
└── Qwen3-TTS-12Hz-1.7B-CustomVoice/
```

#### 方式 A：在 Web 设置页点下载（推荐）

启动 `启动Web控制台.bat` → 进「设置」→「模型权重」，三个模型会显示当前状态（就绪 / 缺失 / 下载中）和实时进度，缺哪个点哪个的「下载」即可。

下载走 ModelScope 的 HTTP 接口，不需要额外装 `modelscope` 包。已下载且大小一致的文件会自动跳过，所以中断后重新点会接着下，不会从头再来。

#### 方式 B：浏览器手动下载

点上面的 ModelScope 链接 → 「模型文件」→ 下载全部。国内直连，速度正常。

#### 方式 C：huggingface_hub 命令行

项目环境已内置 `hf`（huggingface_hub 的 CLI）：

```bat
set HF_ENDPOINT=https://hf-mirror.com
envs\qwen3tts\Scripts\hf.exe download Qwen/Qwen3-TTS-12Hz-1.7B-Base ^
  --local-dir models\Qwen3-TTS\Qwen3-TTS-12Hz-1.7B-Base
```

> ⚠️ **不要用 `git clone` 拉模型**。这些仓库走 Git LFS，clone 下来只有几百字节的指针文件，模型加载时会报权重缺失，排查起来很费时间。

> **模型权重的许可独立于本项目代码**（Python 包 `qwen-tts` 本身是 Apache-2.0），商用前请自行确认模型方条款。本项目不对其授权做任何声明。

### 2. 重建 Python 环境

> ⚠️ **从 Git / 压缩包分发的项目不含 `envs/`、`python/`、`models/` 这三个大目录**（均已写进 `.gitignore`，合计几十 GB）。所以**光点「修复环境」是不够的**：`修复环境.bat` 只在「已经有可用的 `envs/`、只是项目目录改了名/搬了家」时修路径，它**不会创建环境、不会装依赖、也不会下载模型**。

**一键安装（推荐）：双击项目根目录的 `首次安装.bat`。** 它会自动完成：

1. 找项目自带的 Python（若分发版不含 `python/`，则用 uv 现拉 CPython 3.10）；
2. 创建 `envs\qwen3tts`；
3. 安装 `requirements.txt`（含 CUDA 12.8 索引源）；
4. 关键依赖导入自检，并提示后续步骤。

脚本可反复运行，已就绪的环节会自动跳过。

**或手动执行**（在项目根目录）：

```bat
tools\uv.exe venv --python 3.10 envs\qwen3tts
tools\uv.exe pip install -r requirements.txt --python envs\qwen3tts\Scripts\python.exe
```

`--python 3.10` 会让 uv 自动获取 CPython 3.10；若你的分发版包含 `python\cpython-3.10.22-...\python.exe`，可把第一条命令改为指向该文件，省一次下载。

`requirements.txt` 已带好 CUDA 12.8 的索引源。若版本冲突，改用 `requirements.lock.txt` 复现整套 92 个包。

> 模型权重（12.7 GB，见第 1 步）**不在这里下载**：装完环境后到 Web「设置」页点下载即可，避免大文件把安装脚本卡死。

### 3. 放一本书并解析分章

```bat
envs\qwen3tts\Scripts\python.exe tools\parse_novel.py --input D:\books\某书.epub --out data\books\某书
```

会生成 `chapters.json`（分章正文）、`fulltext.txt`（检索用）、`characters.json`（人物提及次数排序）。

### 4. 启动

双击 **`启动Web控制台.bat`**，浏览器自动打开 `http://127.0.0.1:8788/`。

首次使用先进「设置」页填 LLM 的 Base URL / 模型 / API Key，点「测试连接」确认能通。

---

## 工作流

前六步是零件，日常只跑第 7 步（`run_book.py` 会把它们串成流水线）。

| # | 环节       | 命令                     | 单章耗时      | 自动？              |
| - | -------- | ---------------------- | --------- | ---------------- |
| 1 | 解析分章     | `parse_novel.py`       | —         | 全自动，10 秒/本       |
| 2 | **人物确认** | Web「选角」页            | —         | **人工，约 20 分钟/本** |
| 3 | 音色分配     | Web「选角」页生成 / `build_cast.py` | 1–2 分钟/人  | 半自动，一次性          |
| 4 | 剧本标注     | `annotate_llm.py`      | 约 50 秒    | 全自动（LLM）         |
| 5 | 合成       | `qwen3_audiobook.py`   | **13 分钟** | 全自动（GPU）         |
| 6 | 后期       | `postprocess_audio.py` | 约 1 分钟    | 全自动              |
| 7 | 批量调度     | `run_book.py`          | —         | 串起 4→5→6，断点续跑    |

### 第 2 步为什么必须人工

`characters.json` 只给提及次数，不给性别年龄。**念错性别在成品里是灾难性的，返工要重跑全部已合成章节。**

排序原则是按提及次数，不是出场顺序。前两章出场的人可能是龙套，全书只出现一次的「方医生」「方奶奶」不值得单独配音色。

Web「选角」页把这一步做成了界面：左侧按**剧本里真实台词数**排序（比提及次数更可信），右侧填性别/年龄/身份并保存到 `data/books/<书>/cast_plan.json`；缺音色的角色会直接列出来，填好描述就能一键生成。

### 关于音色描述的三条硬规则

写 `data/cast.json` 的 `instruct` 时踩过的坑：

1. **必须给具体身份锚点**，不要只用形容词。  
   ❌「十五岁清亮」→ 实测落到 270-312 Hz，是女声区  
   ✅「像普通的初中男生」→ 186 Hz，少年区
2. **年轻男声要格外小心**。模型对「青年男声」有系统性上漂，反复调描述无效时直接用预置音色 `dylan`（北京青年男声，186 Hz，确定性输出）。
3. **必须多 take 择优**。同一描述多次生成基频会大幅漂移（同一句实测过 186/218/245/293 Hz），用 `--takes 6` 让脚本按目标区间自动挑。

`target_f0` 参考区间：成年男 90–140，少年男 170–215，女声 190–300，老年男 82–125。

---

## Web 控制台

本机自用，无鉴权，默认只监听 `127.0.0.1`。

> ⚠️ **前端仍在迭代，尚未完善。** 各页面可用但功能不完整、细节会变。日常批量流程更推荐用 WorkBuddy 等 Agent 工具（MCP）驱动，Web 端主要用来查看状态、检查日志和验收成品。

| 页面  | 内容                                |
| --- | --------------------------------- |
| 总览  | 各书进度、最近任务、单章耗时基准                 |
| 书目  | 章节级状态网格（完成/合成中/失败/缺音色），点击看剧本片段    |
| 任务  | 进度、阶段条、运行日志（读真实 job 日志并清洗噪音）、断点续跑 |
| 音色库 | 角色卡，F0 区间可视化                      |
| 选角  | 人物确认（性别/年龄/身份）、音色设计与生成、缺音色清单     |
| 成品库 | mp3 列表，可在浏览器内直接试听（支持 Range 拖动）    |
| 设置  | LLM 配置（DPAPI 加密）与连通性测试、模型权重检测与下载、告警记录、GPU/磁盘状态 |

数据全部来自磁盘上的真实状态文件（`outputs/_state/*.json`、`outputs/_jobs/*.json`），不是前端假数据。直接用浏览器打开 `index.html` 会退化为内置示例并标注「演示数据」。

---

## 目录结构

```
Book2Audio/
├── data/
│   ├── books/<书名>/        解析后的章节与人物、cast_plan.json 人工确认结果（不提交）
│   ├── cast.json            角色音色配方（本机私有，不提交）
│   ├── cast.example.json    音色配方模板（提交）；首次使用复制为 cast.json，或在页面里设计音色
│   ├── llm.json             标注服务配置；Key 为 DPAPI 密文（不提交）
│   └── voices/              音色库索引（library.json 本机私有，不提交；附 library.example.json 模板）
├── docs/                    流水线与接口设计说明
├── envs/qwen3tts/           Python 环境（不提交）
├── models/Qwen3-TTS/        模型权重（不提交）
├── outputs/
│   ├── _state/<书名>.json   章节状态、断点信息
│   ├── _jobs/*.json         任务记录
│   ├── cast/<角色>.wav      合成实际使用的参考音色（不提交）
│   ├── qwen_audiobook/      中间 wav
│   └── final/<书名>/        成品 mp3
├── scripts/<书名>/          剧本（标注产物，不提交）
├── tools/                   内核脚本（llm_config.py 配置层、doctor.py 环境自检、install_env.py 首次安装、selftest.py 系统体检）
├── web/                     Web 控制台（server.py + index.html）
├── requirements.txt         直接依赖（torch 带 cu128 索引）
├── requirements.lock.txt    92 个包的完整快照
├── 首次安装.bat             首次部署：建 venv、装依赖、自检（可反复运行）
├── 启动Web控制台.bat        起服务并打开浏览器
└── 修复环境.bat             目录改名后修复 venv 路径
```

> 角色音色配方 `data/cast.json` 与音色库索引 `data/voices/library.json` 属于**本机私有数据**，不随仓库分发。
> 首次使用请把 `data/cast.example.json` 复制为 `data/cast.json`（或直接进 Web「音色库」设计/克隆音色）；
> 音色库索引同理，可参考 `data/voices/library.example.json`。

---

## 配置

### LLM 标注服务

**解析顺序只在一处定义**（`tools/llm_config.py`）：

```
环境变量 LLM_API_KEY
  > data/llm.json 的 api_key_dpapi（DPAPI 密文）
  > data/llm.json 的 api_key（旧版明文）
```

Web 界面、Agent（MCP）、命令行三个入口调的是同一个函数，所以**在设置页配好之后，让 Agent 启动任务不需要再设任何环境变量**。

> 这里踩过坑：早期三个入口各自读配置。设置页把 Key 加密写进 `llm.json` 后，Web 显示「已配置」，Agent 侧却报「没有 LLM_API_KEY」——两边都在说实话，只是看的不是同一个地方。现在收敛成单一入口。

- **推荐**：Web「设置」页填写，Key 用 Windows DPAPI 加密后存 `data/llm.json`，改完点「测试连接」当场验证
- 环境变量仍可用且**优先级最高**（适合 CI 或临时覆盖）

DPAPI 密文绑定当前 Windows 账户：换机器、换用户都解不开，`llm.json` 即使被误提交到公开仓库也拿不到明文。

⚠️ 如果系统里已经设了 `LLM_API_KEY` 环境变量，它会盖过页面配置。想让页面上的 Key 生效，需要先删掉该环境变量并重启服务——设置页会明确提示这一点。

接口有速率限制，`batching.delay_seconds` 低于 3 秒会大量 429。

### 后期响度

写死在 `tools/postprocess_audio.py`：目标 -16 LUFS、真峰值上限 -1.5 dBTP、LRA 11。

Web 设置页只做展示不提供修改 —— 因为没有把这几个参数从 `run_book` 透传到后期脚本，做成可编辑会变成「界面显示 -14、实际仍按 -16 出片」的假配置。

### 自检与验收

三个脚本，都不用装额外依赖：

```bat
envs\qwen3tts\Scripts\python.exe tools\selftest.py            :: 系统体检，50 项
envs\qwen3tts\Scripts\python.exe tools\eval_audio.py 1 2 3    :: 成品客观指标
envs\qwen3tts\Scripts\python.exe tools\eval_acoustic.py 2     :: 声学验证（按角色比 F0）
```

- **`selftest.py`**：需要 Web 服务已启动。覆盖 21 个 HTTP 接口（含错误路径、Range 与路径穿越）、10 个内核脚本可执行性、MCP 工具列表、前端按钮绑定、state 文件与接口一致性。跑完给出 `通过 N / 失败 M`，失败项会列出来。改完代码先跑这个，比手点页面快。
- **`eval_audio.py`**：用 ffmpeg 实测每一章的时长、码率、声道、积分响度、真峰值、静音秒数，再统计剧本的段数/字数/角色分布。
- **`eval_acoustic.py`**：逐段估基频（自相关法），按角色聚合。能回答两个问题：不同角色是不是真的换了嗓音；有没有段落被截断（语速离群检测）。

实测基线（RTX 4060 Ti，几本已跑过的书）：-16.2 LUFS、真峰值 -2.1~-2.2 dBFS、零静音段、语速 4.0 字/秒、段级 RMS 98% 落在 ±6 dB 内。

---

## 常见问题

**启动报 `uv trampoline failed to spawn Python child process` 或 `No Python at '...'`**

项目目录被改名或搬动过，venv 里记录的 base python 绝对路径失效了。双击 **`修复环境.bat`** 自动修好，不需要重装环境。

> 注意区分：**`修复环境.bat` 只能修「已有 envs 的路径」**。如果是全新机器、根本没有 `envs/`（例如刚 `git clone` 或解压分发包），请改用 **`首次安装.bat`** 建环境和装依赖——修复环境在这种情况下建不出环境，只会提示「目录必需」。

**`hf` / `pip` / `torchrun` 这类命令报同样的 trampoline 错误**

`修复环境.bat` 修的是 `python.exe`。`Scripts\` 下其它入口脚本（`hf.exe`、`tokenizers` 等）各自也内嵌了路径，需要单独重装对应包：

```bat
tools\uv.exe pip install --reinstall-package huggingface_hub huggingface_hub ^
  --python envs\qwen3tts\Scripts\python.exe
```

把包名换成报错的那个命令所属的包即可（`hf` 属于 `huggingface_hub`）。

**bat 双击后满屏「'xxx' 不是内部或外部命令」**

`.bat` 文件里混入了非 ASCII 字符。cmd.exe 按控制台代码页（中文系统 936）解码批处理文件，UTF-8 中文字符会吞掉换行，把整个脚本切碎。本项目所有 bat 都是纯 ASCII 内容，中文提示由 Python 输出——自行修改时请保持这一点。

**标注大量 429**

调大 `data/llm.json` 里 `batching.delay_seconds`，默认 3 秒。

**合成时报显存不足**

8 GB 同时只能驻留一个 1.7B 模型。合成前关掉其它占显存的进程（浏览器硬件加速、其它推理服务），或降低并发。

**任务中途断了**

进度按章写盘，重新启动会自动跳过已完成章节。UI 里点「从此章续跑」也行。

**同一本书能不能开两个任务**

不能。会互相覆盖剧本和状态文件，启动时脚本会直接拒绝。

---

## 已知限制

- 仅支持 Windows
- 前端仍处于开发阶段、不够完善，推荐用 WorkBuddy 等 Agent 工具（MCP）驱动，Web 端主要用于查看与验收
- 必须人工确认人物性别年龄，暂无自动化方案
- 无 GPU 无法运行
- 音色生成存在基频漂移，需要多 take 挑选
- 仅支持单机单任务串行，无分布式调度

---

## 许可

**PolyForm Noncommercial License 1.0.0** —— 见 [LICENSE](LICENSE)。

允许：个人学习、研究、业余创作、宗教用途；慈善机构、教育机构、公共研究机构、政府机构使用。

**禁止任何商业用途。** 包括但不限于：拿去做付费有声书、SaaS 服务、打包销售、商业项目内使用。需要商用请联系作者单独授权。

需要说明：**这个许可不符合 OSI 的「开源」定义**（OSI 要求不得限制使用领域），准确说法是 **source-available（源码可见）**。之所以选它，是因为项目本身建立在大量实测调参和踩坑之上，作者不希望被别人直接拿去变现。

另外，**模型权重（Qwen3-TTS）的许可独立于本项目的代码许可**，商用前请自行确认模型方的条款。

---

## 致谢

- **Qwen3-TTS**（阿里巴巴通义千问 TTS，12Hz 1.7B）—— Base 做音色克隆，VoiceDesign 造新音色
- 剧本标注走任意 OpenAI 兼容接口
- 音频处理依赖 ffmpeg / SoX（SoX 缺失时会回退到纯 PyTorch 实现）
