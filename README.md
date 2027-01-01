# AI Agent Harness

基于 Python 的本地 AI Agent 运行框架，支持通过 Web 工作台或命令行提交任务，让模型在受控工具、运行预算和结果检查下完成工作。

```text
任务 → 模型决策 → 工具执行 → 结果反馈 → 后续决策 → 最终答复与检查
```

## 先看一次历史实测

输入两批订单的件数 47 和 58、单价 3。Agent 先调用加法，再把结果交给乘法工具，生成 [order.json](examples/order/order.json)。执行器独立读取工作副本，检查 JSON 指针 `/total` 对应的值是否为数字 `315`。

| 观察项 | 本次 Web 实测 |
| --- | --- |
| 模型及请求 | qwen3.8-flash，5 次请求，上限 6 次 |
| 工具执行 | 8 次，7 次成功，1 次计划更新因参数不完整被拒 |
| 供应商用量 | 15,781 输入 + 1,775 输出 = 17,556 tokens，5 次均有报告 |
| 运行耗时 | 24.672 秒，包含工具执行和本地持久化 |
| 验收 | 第 5 轮首次提交，`/total` 检查通过，计划仍有一步未标为完成 |

[逐次调用与验收摘要](examples/order/run-summary.json) 只保留这次实测的任务、预算、计量和判定字段。模型补齐计划参数后继续执行，之前成功的写文件操作没有重复。这里的 `completed` 只覆盖金额检查。件数和单价可在产物中核对，单个样例不能用于推断成功率或平均延迟。

### 演示路线

1. 按下方步骤启动工作台。在“选项”中填写已有空目录的路径，点击“完成”，选择“汇总订单数据”。在“验收”中查看件数、单价和总金额三个数字字段的检查条件，关闭弹窗后点击发送箭头。示例会调用配置的真实模型。
2. 点击“运行详情”查看计划、日志与工具轨迹。结束后在“产物”预览并取回文件，在“运行分析”核对各轮验收、重试、输入输出用量和工具耗时。
3. 有第二次已结束的模型运行时，在“运行分析”底部选择基准。先看任务、材料指纹、模型、会话历史组数、验收条件等有哪些变化，再解释差值。不要把不同任务的耗时差当作性能收益。
4. 不调用模型时，可以查看上面的样例文件，或用“审批演练”体验一次性批准、拒绝和取消。演练不执行真实命令，不能参加模型对比。

## 架构与责任边界

```mermaid
flowchart LR
    UI[原生 Web 工作台] --> API[FastAPI / RunManager]
    API --> Runner
    CLI --> Runner
    Runner --> Calls[ModelCalls 请求预算与用量]
    Calls --> Provider[Chat Completions]
    Runner --> Tools[工具与工作副本]
    Tools --> Sandbox[离线 Docker]
    Runner --> Checks[独立验收]
    Checks -->|失败证据| Runner
    Runner --> Redis[Redis 会话]
    Runner --> SQLite[SQLite 长期记忆]
    Runner --> Store[运行快照与事件]
    Store --> Reports[只读报告]
    Reports --> UI
    Reports --> CLI
```

- [Runner](harness/runner.py) 管理任务轮次、取消和终态选择。[ModelInput](harness/model_input.py) 组装请求并压缩历史，[ToolDispatcher](harness/dispatch.py) 管理工具预算与派发，[RunReport](harness/finalization.py) 在终态核对文件并发布报告。
- [ModelCalls](harness/model_calls.py) 让普通请求、摘要和重试共享调用上限，每次请求单独计时。协议错误携带的合法 usage 仍计入，业务层拒绝重复工具 ID 也不会抹掉已发生的消耗。
- [验收模块](harness/verification.py) 从工作副本读取事实。命令检查先执行，文件断言随后读取最终内容。每批检查单独记录，避免修正通过后覆盖早先的失败原因。
- [报告模块](harness/reports.py) 只读运行目录。历史列表读取元数据和终态，按文件更新时间、大小及文件标识缓存摘要，不加载每次任务的规则、记忆和网页正文。终态事件读完后页面停止轮询该任务详情，历史列表仍独立刷新。

### 历史列表读取实测

在 Windows 本机同一目录的 36 个已结束任务上，先预热，再交替执行 7 轮。逐项核对任务 ID、状态和前 160 个字符，结果一致。对照路径按修改时间排序、逐个调用 `RunManager.snapshot` 再提取三项，耗时中位数 53.42 ms。调用 `recent_runs` 读取已缓存摘要的中位数为 19.88 ms。这里只计本地 Python 读取与字段提取，未包含 HTTP、浏览器渲染或模型推理，首次加载仍需读取报告。

## 功能

- **任务执行**：接入 OpenAI 兼容的 Chat Completions 接口，支持工具调用、有限重试、超时和取消。
- **上下文管理**：加载工作目录根部的 `AGENTS.md`，维护可调整计划、带来源的任务记忆和近期交互历史。
- **会话记忆**：Web 使用 Redis 保存完整交互和状态，同会话的新任务可使用近期历史；过期、容量和存储故障明确反馈。
- **任务澄清**：Web 任务缺少必要信息时可提问，用户回答后在同一任务中继续，不重放工具或重置预算。
- **文件操作**：读写工作目录内的 UTF-8 文本，以文件哈希检测写入冲突，保留已有编码与换行风格。
- **隔离命令**：Web 中的 Shell 在离线 Docker 容器执行；限定只读命令自动放行，其余允许的命令逐条审批，支持超时、取消及容器清理。
- **联网读取**：可选 Tavily 搜索与网页正文提取，支持长文分段续读和来源追溯。
- **检查与追踪**：配置结果检查，失败后反馈模型修正；保存完整事件、工具反馈和最终报告。

技术栈：Python 3.12、asyncio、FastAPI、HTTPX、原生 HTML/CSS/JavaScript。Python 后端同时提供页面和 API。

## 快速开始

以下命令在仓库根目录的 PowerShell 中执行。先安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)，确保 `uv --version` 可用；无需激活环境。

### 1. 安装环境

```powershell
uv sync --locked
```

首次执行会创建 `.venv` 并安装 `uv.lock` 锁定的依赖，Python 限定为 3.12，`.python-version` 固定使用 3.12.13；项目直接从源码运行，不打包安装。后续同步仍用 `uv sync --locked`。修改依赖使用 `uv add` / `uv remove`，同时提交 `pyproject.toml` 与 `uv.lock`。不要使用 `--active` 指向其他环境。

### 2. 配置模型

首次使用时复制配置模板，已有 `.env` 请保留：

```powershell
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

在本机 `.env` 中填写：

```dotenv
HARNESS_PROVIDER=openai_compatible
HARNESS_BASE_URL=你的 API 基础地址
HARNESS_MODEL=服务实际支持的模型标识
HARNESS_API_KEY=你的 API 密钥
```

### 3. 准备本地 Redis

先启动 Docker Desktop 的 Linux 引擎，再执行：

```powershell
uv run --locked python redis/setup.py
docker compose -f redis/compose.yaml up -d
```

首次准备会为本项目生成独立凭据：应用密码追加到本机 `.env`，Redis ACL 和管理凭据保存在被忽略的 `.redis/`；已有模型配置保留，凭据不打印。再次执行保留现有凭据；不匹配时明确报错，需手动核对。Redis 使用固定镜像摘要，绑定 `127.0.0.1:16379`，与其他项目实例分开，数据保存在 Docker 命名卷 `harness-sessions_data`。

Redis 启用 AOF 每秒同步、256 MiB 数据内存上限和 `noeviction`；异常掉电可能丢失约一秒数据。容器内存上限 512 MiB，留出运行开销。停止时保留数据：

```powershell
docker compose -f redis/compose.yaml stop
```

不要使用删除数据卷的命令清理日常服务。应用不会自动启动 Redis，Redis 故障也不会转用 JSON 或内存保存会话。

### 4. 启动 Web 工作台

```powershell
uv run --locked python -m harness serve --env-file .env --config config.example.json
```

打开终端给出的地址，默认是 `http://127.0.0.1:8765`。输入问题，点击发送箭头或按 `Ctrl + Enter`，首次发送时自动创建会话。点击“添加文件”从本机多选文件，或将文件拖到输入框。发送前可在附件上点击 × 移除。工作空间和检查条件分别在“选项”和“验收”中设置。点击回答旁的“运行详情”查看产物、计划、工具轨迹和运行分析。可用 `--port 8766` 更换端口，请使用输出的精确地址，`localhost` 别名会被 Host 校验拒绝。

在侧边栏点击“添加工作空间”，或在“选项”里点击“选择本地文件夹”，逐层浏览或粘贴绝对路径，工作空间沿用目录名。点击“新建工作空间”只需填写名称，服务会在用户主目录的 `Harness Workspaces` 下创建独立文件夹，同名时不会覆盖。点击“切换”可返回默认目录或最近使用的工作空间。服务在运行目录的 `.navigation.json` 中保存工作空间和自定义对话名。“选项”展示最近 10 个选择，侧边栏展示所有已添加的工作空间及已有会话。切换后会开启新对话，按新目录加载规范和长期记忆，保留问题草稿与本地附件。如果已填写相对路径，确认切换后会清空这些路径。

刷新页面可恢复运行记录；关闭页面不会取消任务，请使用“取消运行”。停止服务使用 Ctrl+C，并等待活动任务及命令进程清理结束。

每个 `runs_dir` 同时只允许一个 Web 服务或 CLI 任务持有。Web 从初始化到关闭清理完成持续持有目录锁，CLI 在整次执行及清理期间持有；即使端口不同，第二个使用相同目录的实例也会以 `run_root_in_use` 拒绝启动，不扫描或清理容器。锁由操作系统管理，进程退出后释放；目录内固定的 `.owner.lock` 文件会保留，不以文件是否存在判断占用，请勿删除或替换它。

## 命令行使用

运行任务：

```powershell
uv run --locked python -m harness run --env-file .env --config config.example.json --task "先用工具计算47+58，再将返回值乘以3，报告结果。"
```

文件任务添加 `--workspace "原始材料目录" --input-file input.txt`；多个文件重复 `--input-file`。仅复制列出的相对路径，根 `AGENTS.md` 自动纳入。文件工具和检查均操作 `runs/<run-id>/workspace`，不自动修改原目录。Web 附件在发送时复制到本次工作副本根目录，保留文件名，不覆盖原件。同名文件不能同时添加。需要保留子目录时，可在“选项”中展开“从工作文件夹保留子目录结构”，逐行填写相对路径。所有输入连同根 `AGENTS.md` 合计最多 1000 个、64 MiB。选中附件后，模型可通过工具读取其内容。内置文本工具支持 UTF-8，单次读取大小受 `max_file_bytes` 限制。命令行支持文件和可选联网工具，Shell 命令及 Shell 检查仅在 Web 开放，并应用同一命令策略。

验证真实模型的工具调用闭环：

```powershell
uv run --locked python -m harness live-check --env-file .env --config config.example.json
```

成功时输出 `live_check_passed: true`。此命令调用真实模型，会产生 API 用量；配置缺失时明确报错。

固定诊断场景与事件证据检查位于 [`diagnostics.py`](harness/diagnostics.py)，CLI 负责调用和展示，普通任务不会自动运行诊断。计算工具实现位于 [`arithmetic.py`](harness/arithmetic.py)，通用工具反馈长度限制位于 [`tool_results.py`](harness/tool_results.py)。

## Docker CLI 位置

后端仍运行在 Windows 宿主。当前机器的固定 Docker CLI 是 `C:\Program Files\Docker\Docker\resources\bin\docker.exe`；在启动项目的同一 PowerShell 中设置：

```powershell
$env:Path = "$env:USERPROFILE\.local\bin;C:\Program Files\Docker\Docker\resources\bin;$env:Path"
uv --version
uv run --locked docker --version
```

本机 uv 位于 `C:\Users\Dell\.local\bin\uv.exe`。PATH 设置仅作用于当前终端及其子进程；程序不自动搜索其他安装路径。首次使用 Shell 前，启动 Docker Desktop 的 Linux 引擎，在仓库根目录执行：

```powershell
docker build --tag harness-sandbox:1 --file sandbox/Dockerfile sandbox
```

镜像固定为 Python 3.12.13，仅提供标准库；Dockerfile 固定官方基础镜像摘要。任务中不拉取镜像或安装依赖。缺少镜像、Docker 不可达或限制不匹配时明确失败。每条命令使用独立非 root 容器、无网络、只读根目录、1 CPU、512 MiB 内存、64 个进程和 64 MiB 临时目录。工作副本的容量检查不是磁盘硬配额。

## 配置

运行参数见 [config.example.json](config.example.json)，通过 `--config` 指定。模型连接信息优先使用已有进程环境，其次为显式加载的 `.env`、JSON 和默认值；不会自动寻找父目录的 `.env`。直接修改启动配置文件后需重启服务。

### Web 模型配置

点击右上角“模型配置”或输入框内的模型名。可添加、编辑、切换和删除兼容 OpenAI Chat Completions 的配置，也可以调整上下文窗口、最大输出、输出参数名及请求超时。接口地址填写 API 根地址，服务会追加 `/chat/completions`。“测试连接”会发送简短的真实请求，可能产生费用。保存或切换会影响同一 Web 服务后续的提问，不修改 CLI 配置或历史快照。

启动配置始终保留。相同地址可沿用启动密钥，变更地址需重新填写。自定义模型参数和选中项保存在运行根目录的 `.models.json`，新密钥通过 `keyring` 保存在系统凭据库，接口不返回密钥。服务重启后请使用同一系统账户。

### 对话与历史搜索

侧边栏按工作空间组织对话。点击目录旁的 ＋ 新建对话，点击对话名继续追问，点击 ··· 可改名或删除整段对话。删除对话会清除会话上下文、全部对应运行记录和工作副本，操作前会列出数量并要求确认。原始文件和长期记忆保留。

点击侧边栏的“搜索对话”查看最近对话。同一会话只显示一次，未关联会话的历史任务可展开“独立运行记录”查看，搜索时也会直接显示匹配项。可搜索标题、问题摘要、工作空间、模型或运行编号，点击筛选图标可按工作空间、时间及状态缩小范围。点击结果回到对应问答，每轮回答旁的“运行详情”可查看用量、执行轨迹及产物。

在搜索窗口点击“清理记录”，可按单次运行勾选要删除的记录。确认后永久删除对应运行目录，包括回答、日志、附件副本和生成文件，保留编号占位。请先取回所需产物。运行中或容器清理未确认的记录不能删除。原始输入、长期记忆和 Redis 中的会话上下文不随记录删除。

### 常用默认值

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `max_turns` | 8 | 最后一轮保留给最终答复，不派发模型工具调用 |
| `request_timeout_seconds` | 90 | 单次模型请求时限，单位秒 |
| `total_timeout_seconds` | 360 | 任务总时限，包含工具、审批及重试等待 |
| `approval_timeout_seconds` / `shell_timeout_seconds` | 60 / 60 | 审批等待和单条命令执行上限，单位秒 |
| `redis_port` | 16379 | Redis 固定连接本机 127.0.0.1，应用账号 harness |
| `session_ttl_seconds` | 604800 | 最后一次成功更新后 7 天过期，读取不续期 |
| `max_session_groups` / `max_session_bytes` | 100 / 1048576 | 完整交互组数和序列化 UTF-8 字节上限 |
| `memory_db_path` | `.memory/entries.sqlite3` | 宿主 SQLite 长期条目及用户操作审计 |
| `memory_retrieval_limit` / `max_memory_chars` | 5 / 6000 | 检索条数与条目 JSON 注入字符上限 |
| `user_wait_timeout_seconds` | 120 | 单次用户澄清等待上限，同时受剩余总时限约束 |
| `recent_history_turns` | 6 | 摘要时保留的近期完整交互组数 |
| `model_context_window` | 1000000 | 当前 Qwen3.8-Flash 的 token 窗口；更换模型须显式核对 |
| `auto_compact_token_limit` | 128000 | 取配置值与模型窗口 70% 的较小值，null 表示仅按窗口的 70% 触发 |
| `max_input_chars` | 1024000 | 单次请求中序列化消息和工具声明的字符上限，摘要请求也受此限制 |
| `tokenizer_encoding` | o200k_base | 请求前对消息及工具声明做 token 估算；供应商实际 usage 单独记录 |
| `max_summary_chars` | 2000 | 累计摘要 JSON 的字符上限，与 token 阈值独立 |
| `max_completion_tokens` / `max_output_chars` | 4096 / 16000 | 单次生成 token 上限与输出字符上限，分别约束 |
| `checks` | `[]` | 默认不配置结果检查 |
| `network_enabled` | `false` | 默认关闭联网 |

若模型服务要求 `max_completion_tokens` 参数，将 `completion_token_parameter` 改为 `"max_completion_tokens"`；生成上限数值由 `max_completion_tokens` 配置项控制。

供应商以 `length` 结束响应时，执行器将其识别为生成截断；如尚有轮数，会在原预算内尝试一次精简答复，不重放工具或自动提高配置上限。仍被截断时明确报告预算耗尽。较高的生成上限允许更多输出，也可能增加耗时与用量；已有自定义配置需自行调整并重启服务。

### SQLite 长期记忆

点击右上角“长期记忆”。“默认问答”下的记忆只用于默认工作文件夹。若在“选项”中更改了工作文件夹，页面显示“当前文件夹”和对应路径。点击“新增记忆”，填写主题、类型、内容及来源后点击“保存记忆”。修改或删除只针对所选条目的标识、作用范围及版本。相同范围内的同名主题会提示冲突，旧版本提交被拒绝，需刷新核对。“通用偏好”适用于所有文件夹，管理前需勾选授权。

提问时按关键词检索同一文件夹的记忆及通用偏好，默认最多 5 条、JSON 合计 6000 字符，不截断条目；没有关键词命中就不注入。中文使用相邻双字关键词，英文使用单词匹配；不提供语义向量检索。可指定失效时间，过期、删除或旧版本不进入后续输入。本次实际注入的内容、版本与来源见“运行详情 → 上下文 → 本次长期记忆与版本引用”。CLI 也读取同一个配置数据库；管理入口仅在页面。

运行期间禁止修改条目。后续 Run 会核对直接和继承的版本依赖，剔除失效 Run 的派生历史及任务状态，并原子清除受影响摘要后重新组装输入；原始 Redis 组与运行审计保留。摘要重新生成仍使用原有预算与失败规则。SQLite 故障明确停止，不读旧缓存。长期条目只有 SQLite 一份可编辑事实，Redis 仅保存版本依赖。

页面操作受同源和请求令牌校验；模型、网页及文件文字不能授权写库，没有模型长期记忆写入工具。禁止保存已知配置凭据及可识别的密钥、密码等内容；检测不能保证识别任意秘密，请勿提交凭据。默认 `.memory` 不进入版本控制或任务材料，数据库不挂入 Docker。删除退出检索但保留 SQLite 操作审计，不是清除所有历史记录。首版最多 500 个有效条目，每条内容最多 2000 字符，每条操作审计最多 65536 字符，达到限额明确拒绝写入。

阶段 5 会话协议升级为 v2，记录 Run 的记忆依赖；旧 v1 Redis 会话明确拒绝继续，请从页面新建会话。原始运行记录仍可查看，不自动迁移、删除或恢复旧命令。设计和验收见 [长期记忆设计](docs/STAGE_FIVE_MEMORY_DESIGN.md)、[验收记录](docs/STAGE_FIVE_MEMORY_ACCEPTANCE.md)。

### 联网搜索与网页读取

程序默认关闭联网；当前 `config.example.json` 显式设置 `network_enabled=true`。使用该示例即选择启用联网，须在本机 `.env` 中填写 `TAVILY_API_KEY`；不需要联网时将此项设为 `false`。修改后重启。启用后，模型可在预算内调用 `web_search` 和 `read_webpage`；搜索词和待读网址会发送给 Tavily，并产生相应 API 用量。

长正文按文档编号续读，不重复抓取。来源、保存正文和已读区间会落盘；提取成功或读完保存内容不保证原网页完整，引用编号存在也不等于事实已核实。登录、验证码、浏览器交互及 PDF 不在支持保证范围内。

### 结果检查

Web 可以为每个任务追加文件检查。服务启动配置中的固定检查不可被移除或覆盖。两者合计最多 20 条，ID 必须唯一。修改任务、提交的材料路径列表或有效检查后复用原 `request_id` 会被拒绝。

请在任务中写明交付要求。模型只收到检查类型、目标路径、JSON 指针和失败原因码。检查 ID、预期值、验收命令和命令输出保留在本地记录中，供操作者复核。任务、项目规范和普通输入材料对模型可见，不要将标准答案或配置文件作为普通材料提交。

启动配置中的 `checks` 以及模型任务 `POST /api/runs` 的可选 `checks` 字段均支持以下文件条件。

```json
{
  "checks": [
    {"id": "quantity", "type": "json_value", "path": "order.json", "pointer": "/quantity", "text": "105"},
    {"id": "price", "type": "json_value", "path": "order.json", "pointer": "/unit_price", "text": "3"},
    {"id": "total", "type": "json_value", "path": "order.json", "pointer": "/total", "text": "315"}
  ]
}
```

- `file_contains` 在 UTF-8 文件内查找指定文本。只需 `id`、`type`、`path` 和 `text`，文件路径使用正斜杠相对路径。
- `json_value` 用 JSON Pointer 定位单个值，例如 `/items/0/price`。空指针表示根，字段中的 `/` 和 `~` 分别转义为 `~1` 和 `~0`。文本框输入 `315` 表示数字，输入 `"315"` 表示字符串。支持字符串、数字、布尔和 null，拒绝重复键、非法常量和缺失路径。
- `shell` 只能在服务配置中定义，命令在 Web 任务中执行。需要审批的命令每次执行都要重新授权。

#### 固定验收脚本

以 [资料摘要示例](examples/stage_six/) 为例，按上文准备好 Redis 和沙箱镜像后，使用 `examples/stage_six/config.json` 启动 Web。选择 `examples/stage_six` 作为工作目录，点击“添加文件”选中 `input.txt` 和 `verify.py`，将 `task.txt` 的内容填入任务。提交最终答复后，由执行器发起 `python verify.py` 的审批。

验收脚本必须显式列入材料，每个至多 1 MiB。运行开始时，脚本单独保存到运行目录下的 `verifiers/`，普通文件工具和任务容器看不到脚本。执行器核对脚本指纹，仅在对应的验收容器内将脚本只读挂载为 `/harness-check`。请从当前工作目录 `/workspace` 读取产物。编写脚本时只使用可信代码，不要执行产物中的代码或把标准答案写回工作副本。

固定命令支持 `python 文件.py`、`python3 文件.py`、`sh 文件.sh` 和字面量参数。Python 使用隔离模式。也可直接调用 `pwd`、`ls`、`cat`、`head`、`wc`、`test`、`echo`、`true`、`false`、`grep`、`diff`、`cmp`。不支持动态脚本路径、内联解释器、管道和重定向。复杂检查请放入独立脚本。此限制仅适用于验收命令。

模型给出最终答复后触发验收。可修正的失败会在剩余预算内反馈给模型。在“运行分析”展开条件，可以核对每一轮的检查目标、结果与中断原因。

未配置检查时，正常结束为 `unverified`。全部配置检查通过且最终产物核对成功，才会标记 `completed`。检查失败且无法再尝试时为 `verification_failed`。检查结论仅覆盖已配置的条件。

### 执行可靠性

| 场景 | 执行器行为 | 核对位置 |
| --- | --- | --- |
| 剩余额度只够执行部分工具 | 派发前检查整批工具和每轮验收命令各自需要的额度。预算不足时，该批一项也不执行。已经开始的批次遇到运行时故障不会自动回滚。 | `tool_dispatch_blocked` 事件中的 `requested` 和 `remaining` |
| 模型暂时不可用 | 安排退避前先检查剩余请求次数。摘要重试仍须为最终回答留一次请求。 | `model_requests` 和重试事件 |
| 写入后没有拿到确定结果 | 阻止再次写入同一路径，直到成功读回完整文件和哈希。被截断的预览不能解除保护。 | `operations` 和 `unresolved` |
| 验收命令超时、容器内存耗尽、执行结果未知或审批被拒绝 | 本次运行不再重放同一命令。明确非零退出的检查允许修正后重新走命令策略和审批。 | `verification_history`、审批记录和 `sandbox.json` |
| 验收后文件被替换或删除 | 将文件断言的 SHA-256 和字节数与最终扫描结果逐项比对，包括未修改的输入文件。差异或扫描不完整都会阻止成功。 | `verified_file_changed` 或 `workspace_collection_incomplete` |
| 会话或结果写入中断 | 核对待处理调用与返回组的 ID、工具名和顺序。先同步临时报告，再提交会话终态并原子发布 `result.json`，最后发送 `run_finished`。 | `result.json`、`events.jsonl`、会话的 `last_run` |

清理容器时，即使日志无法写入，也会先核对容器归属，再尝试删除并复查。退出或审计记录无法确认时，工作台阻止新任务。排除磁盘或 Docker 故障后重启服务，启动时会检查遗留容器。

Redis 与本地文件系统之间没有跨存储事务。进程在提交会话后、发布报告前崩溃时，两边可能短暂或持续不一致。没有正式报告的历史运行在工作台显示为中断。核对事件和工作副本后再决定是否发起新任务，避免重复执行已有副作用的命令。

### 运行中回答问题

Web 模型任务提供 `ask_user`：缺少必要信息时，页面显示“需要补充信息”和回答框；提交文本后沿用原 Run、计划、记忆和工具结果继续执行。信息充分时无需提问。每次只有一个文本问题和一个回答，问题最多 2000 字符，回答最多 4000 字符；序列化后的回答还须符合工具输出上限，超过时明确拒绝，不静默截断。

单次等待默认最多 120 秒，计入任务总时限。等待期间不请求模型，刷新恢复同一个问题；重复回答、问题标识不符、过期、取消或终态后提交均拒绝。等待超时以 `budget_exceeded` 结束，原因是 `user_wait_timeout` 或 `total_timeout`。回答不批准 Shell、不改变配置检查，也不重新开始预算。CLI 不声明此工具。

提问必须是该轮唯一工具，混合批次在执行前整批拒绝。问题及回答写入 `question.json` 和事件日志，`user_answer_received` 记录接收，`user_answer_used` 关联回答首次进入的后续模型请求。服务重启后未完成 Run 显示中断，不恢复等待或旧操作。验收与复现见 [阶段 2 交付记录](docs/STAGE_TWO_CLARIFICATION_ACCEPTANCE.md)。

## Redis 会话与继续执行

从侧边栏选择对话，页面按时间展示该会话的历次问答。每轮可单独打开运行详情、工具和产物。刷新、摘要压缩或 Redis 过期不会清除磁盘中的问答，过期后需要新建会话。在“继续追问”输入框中填写新问题，按需添加文件和验收条件后发送。没有会话标识的旧记录只能独立提问。新 Run 重新加载当前项目根规范、重新建立计划和预算，在新工作副本操作；旧计划及任务记忆仅作为历史资料。历史产物不会自动复制到新工作副本，如需使用，先明确取回并列入新任务材料。

一个会话最多保存 100 个完整交互组，序列化总量最多 1 MiB，包含状态和运行关联。一个组由模型回复及其全部工具反馈组成，不等于一次 Run。超过限额明确停止追加，不偷偷删除早期内容；7 天没有成功更新的会话仍会自然过期。Redis 总容量不足时拒绝新增写入，不提前淘汰尚未过期的会话。

追问时保留此前的问题、回答及工具调用配对。历史搜索结果逐条保留来源、标题、链接和最多 120 字的片段，已读取的网页每段保留前 480 字，缩短时标注摘录。当前运行的工具反馈保持原样。完整反馈可以在对应轮次的工具调用中查看。

达到自动压缩阈值后，使用当前模型压缩较早的完整组，保留最近 `recent_history_turns` 组，工具调用与反馈不会拆开。Redis 原始组不删除，摘要内容、版本和覆盖序号一次原子提交。新用户指令优先于摘要；摘要是历史资料，不是权限或检查通过证明，也不会写入长期记忆。

当前模型窗口为 1,000,000 tokens，默认显式压缩阈值为 128,000 tokens，有效阈值不超过模型窗口的 70%；输入和输出预留合计不得超过窗口的 95%。请求前使用配置的 tokenizer 对序列化消息、规范、状态、摘要及工具声明计数，明确记为估算；供应商返回的实际 token 用量另行记录，缺失时为未知。字符上限独立生效，设置更大的 Token 阈值时也需要留意 `max_input_chars`。Qwen 官方提供的请求前估算编码为 `o200k_base`，换模型时必须同时核对窗口和编码。

首次使用 tiktoken 编码可能需要下载其编码数据，可在服务启动前运行 `uv run --locked python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"` 准备缓存。编码不可用时明确失败，不改用字符比例估算。

摘要及其重试占用原模型调用次数、生成上限和总时限，每次请求前至少预留一次最终回答调用。摘要格式、来源、长度、存储或预算失败时停止，未确认提交前不推进覆盖；不裁掉必要信息或继续使用旧摘要执行。近期组本身已占满时不会拆组强行缩减，超过硬输入限制则明确结束。Web 的“运行详情 → 上下文”可查看摘要版本、覆盖范围和 token 估算，轨迹保存压缩前后字符数、token 估算、实际 usage 和耗时。详细设计与验收见 [阶段 4](docs/STAGE_FOUR_CONTEXT_ACCEPTANCE.md)。

会话不会恢复旧命令、审批或待回答问题。被取消或中断的半组不进入模型协议历史；可能已经发生的操作以只读的“结果未知”说明保留。重启应用后可以读取仍存在的 Redis 会话并明确发起新 Run，旧 Run 仍为中断。Redis 不可达、鉴权失败、数据损坏、会话不存在或过期分别反馈，不静默创建替代会话。

在“模型配置”中可以为每个模型设置自动压缩阈值，留空时按窗口的 70% 计算。输入框旁的圆环显示本次任务最近一次模型请求的估算窗口占用。达到有效阈值的 75% 时提示即将压缩，默认从 96,000 Token 开始提示。达到阈值且有可压缩的完整交互时才会请求摘要。点击可查看自动压缩阈值，以及当前会话历史单独占用的估算 Token。空闲会话可点“立即压缩”，用当前模型请求一次累计摘要，可能产生费用。默认保留最近 6 组交互，较早的完整交互可压缩。历史记录仍保留，下一次追问会使用新摘要。摘要未缩短、校验不通过或会话版本冲突时不会提交。手动压缩不会改变先前请求的计量。

Web API：`POST /api/sessions` 接收 `{"workspace":"项目目录"}`，`GET /api/sessions/{session_id}` 读取会话信息。模型任务 `POST /api/runs` 必须带 `session_id` 和新生成的 32 位十六进制 `request_id`；同一会话内已登记的相同请求返回原 Run。工作目录仍存在时，即使材料已移除或自动加载的 `AGENTS.md` 有变化，也按提交时的路径列表识别重试。要按最新文件重新执行，请发起新请求。页面会在当前页面内保留结果未确认时的请求 ID。原 `/api/session` 仍只负责同源访问令牌。

CLI `run` 保持独立单次任务，不读写 Redis 会话。命令容器不接收 Redis 凭据。JSON/JSONL 和 `session.json` 是只读执行证据，不是备用会话数据库。设计及验收见 [阶段 3 记录](docs/STAGE_THREE_SESSIONS_ACCEPTANCE.md)。

## 运行记录

每次任务保存在 `runs/<run-id>/`，包含配置和规范快照、最新计划与记忆、完整事件 `events.jsonl` 及最终报告 `result.json`，以及 `workspace/` 工作副本、`sandbox.json` 容器归属/清理记录和 `workspace_manifest.json` 文件差异。产物页标明新增、修改、删除及采集完整性，允许取回校验通过且未变化的普通文件。联网启用时还保存来源索引和提取正文。

在回答中展开“写入文件”可查看该次写入的逐行变化。任务结束后，展开“文件变更”可核对从输入基线到最终副本的差异。普通输入文件在 256 KiB 以内时，会在运行目录的 `originals/` 另存一份原文，私有验收脚本除外。任一版本超过 256 KiB 或 3,000 行、二进制、非 UTF-8、旧记录缺少原文或版本校验失败时无法预览逐行差异。

工作台按运行开始时间从新到旧列出可读取的记录，支持搜索任务摘要、模型、编号或状态。工具轮次和执行耗时取自运行报告，缺失时显示“未记录”。不超过 64 KiB 的 UTF-8 文本可按需预览，预览和下载都核对终态清单、字节数与哈希。可在 Web 查看历史，或将下方示例编号替换为实际任务 ID：

```powershell
uv run --locked python -m harness inspect 20261016001 --events
```

比较两个已结束的模型任务，参数顺序为基准、本次。下方为示例 ID，请替换为本地真实编号。

```powershell
uv run --locked python -m harness compare 20261016001 20261016002
```

对应接口为 `GET /api/runs/{current}/compare/{baseline}`。差值取本次减去基准。供应商实际用量按字段记录覆盖请求数，覆盖不全时不计算总 token 差值。输入估算仅用于上下文预算。完整扫描缺失时文件变化数量未知。历史信息无法核对的条件单独列出，比较不会重跑任务或加载 Redis 会话。

自定义记录目录时添加 `--runs-dir "记录目录"`。历史记录用于查看；中断任务不自动续跑，也不复用旧审批。

## 开发与测试

```powershell
uv run --locked python -m unittest discover -s tests -v
node tests/test_web_ui.js
uv pip check --python .venv/Scripts/python.exe
```

Python 测试使用 `unittest`，页面脚本测试需要 Node.js。Web/会话检查需要先按上文启动本项目 Redis 并生成凭据；它们使用真实 Redis。应用账号受 ACL 限制。容量测试使用项目镜像和只读 ACL 启动临时 Redis 容器，单独分配端口和数据卷，结束后自动删除，不修改现有实例的内存上限。这些检查不调用外部模型；Shell/HTTP 集成检查需要上述 Docker 镜像和运行中的 Linux 引擎，测试会清理其创建的服务及容器。依赖检查命令中的解释器路径对应 Windows 项目环境；Node.js 需单独安装。真实模型与完整样例的复现方式见 [交付与复现指南](docs/MVP_DELIVERY.md)。

## 使用边界

- 面向可信本地项目，单用户、单活动任务；服务仅监听 `127.0.0.1`，不支持远程公开部署或多 worker。
- Shell 使用固定 Docker 权限，审批不能开放宿主资源、网络或特权模式；容器不构成对任意恶意代码的绝对隔离。每条命令结束即清理容器，不支持常驻服务。
- 文件工具默认处理不超过 64 KiB 的 UTF-8 文本；哈希和文件锁不能提供恶意外部修改下的完整事务保证。
- Web Redis 会话支持多次 Run 的近期上下文及累计摘要，SQLite 保存用户明确管理的长期条目；不支持自动长期记忆提取、断点续跑、嵌套规范和多 Agent。
- Web 任务使用 Chat Completions 流式响应，模型端需支持 `stream_options.include_usage` 和 SSE 结束标记 `[DONE]`。对话中同步展示公开文本和工具事件，完整接收并校验后才派发工具。中断时不执行残缺调用。CLI、摘要和连接测试仍使用非流式响应。默认 HTTP 响应上限为 4 MiB，计入流式分片的元数据。轮数、时限及输入输出限制仍生效。

输入最多 1000 个文件、合计 64 MiB；禁止链接及默认排除的凭据/环境目录。结束扫描最多 10000 项、深度 32、256 MiB、10 秒；不完整时不推断未确认的删除。中断任务不重放命令，服务启动时只清理归属记录与完整标签匹配的遗留容器，清理未确认时阻止新任务。

## 本地补充文档

下列旧版开发记录保存在本机被 Git 忽略的 `docs/` 目录。独立检出仓库时可使用本文中的运行步骤与 `examples/order/` 样例。

- [学习与源码对照指南](docs/GEN1_LEARNING_GUIDE.md)：架构、源码入口、练习与自测。
- [交付与复现指南](docs/MVP_DELIVERY.md)：完整样例、运行方法和验收记录入口。
- [设计与验收文档](docs/)：详细设计、开发记录及验证证据。
