# use-claude

`use-claude` 是一个给 Codex / 主会话使用的 skill，用来把真实项目任务委派给
Claude 的可见会话执行。它默认走 **visible session + execute-first** 工作流：
先把任务转成可执行 payload，立即启动 Claude visible 会话；只有启动失败或等待异常时，
才回头做诊断。

> 详见 [docs/Architecture Design.md](docs/Architecture Design.md) 与 [docs/task.md](docs/task.md)

它由两部分组成：

- `SKILL.md`：定义何时命中 `use-claude`、如何从自然语言转成委派动作
- `runtime/`：真正执行 `start visible / wait visible / followup / list` 的本地 runtime

当前推荐主链路：

- `start visible`：通过真实 Windows Terminal 启动 Claude visible 会话
- `wait-visible-session`：对已启动会话按 `session_id/run_id` 做长期状态跟踪
- `followup visible`：向既有会话继续补充任务，而不是反复新开窗口

适合场景：

- 你希望“使用 claude 执行”某个真实项目任务
- 任务较长，可能暂停在 `approval` / `input`
- 你希望保留可见终端，并在必要时人工接管
- 你希望主会话只负责派发、等待、验收，而不是同步卡住整个过程

## 文件结构

```text
use-claude/
├── SKILL.md              # skill 入口：触发条件、推荐工作流、输出要求
├── README.md             # 面向使用者的说明
├── PROJECT_INTRO.md      # 项目定位与背景介绍
├── runtime/
│   ├── delegate.py       # runtime 入口：start/wait/followup/list
│   ├── visible_worker.py # visible mode 核心：真实终端直连 Claude
│   ├── claude_worker.py  # hidden mode 核心：ConPTY 自动化
│   ├── task_manager.py   # task 文本 / task 文件登记与注入提示生成
│   ├── visible_protocol.py
│   ├── config.py
│   ├── logger.py
│   └── worker_manager.py
├── tests/                # wait-visible-session / sidecar / session reuse 测试
├── docs/                 # 设计文档与审计记录
├── logs/                 # 运行日志（自动生成）
└── .agent/history/       # 历史执行记录与摘要（自动生成）
```

## 核心工作流

| 动作 | 说明 |
|------|------|
| `start visible` | 启动一个新的 Claude visible 会话，或按 `session_id` 复用现有会话 |
| `wait visible` | 长时间等待某个会话到达 `review/approval/input/handoff/exit` |
| `followup visible` | 向指定会话追加验收反馈或补充任务 |
| `list visible` | 查看当前项目下有哪些活动中的 visible 会话 |

## runtime 主要模块

| 模块 | 职责 |
|------|------|
| `runtime/delegate.py` | 入口；命令行解析；负责 visible 启动、session registry、wait/watch、followup 与完成收口 |
| `runtime/worker_manager.py` | hidden mode 下创建 `ClaudeWorker`、编排生命周期、通过 `logger` 写历史 |
| `runtime/claude_worker.py` | hidden mode：ConPTY 启动 pwsh+claude；PTY 输出实时转发到 stdout；stdin 转发实现接管；注入提示；完成判定；干净退出 |
| `runtime/visible_worker.py` | visible mode：在真实终端中直接启动 Claude，并写 heartbeat/status/result 供父进程感知 |
| `runtime/task_manager.py` | 登记任务文件、生成注入提示语 |
| `runtime/visible_protocol.py` | visible 会话状态、sidecar 与 registry 协议相关逻辑 |
| `runtime/config.py` | 集中持有所有运行参数（Claude/PowerShell 路径、工作目录、超时、终端尺寸、行为开关、目录） |
| `runtime/logger.py` | 运行日志落盘、Worker History、父子进程结果文件 IPC |

## Summary / History / 结果文件 的当前行为

- **Summary**：`claude_worker` 从 PTY 缓冲里提取 Claude 最后一条自然语言总结——
  先 `strip_ansi`（含 OSC/BEL/CSI 私有模式）→ 去 spinner/box 装饰字符 → 截掉空闲提示符、
  pwsh 提示符、`exit` 回显、turn 汇总行之后的内容 → 取最后一段可读正文。不再直接截尾巴。
- **History**：每次执行写 `.agent/history/task-NNN-<ts>.md`，含 `exit_code / duration / state`
  和清洗后的 Summary。
- **结果文件**：父子进程通过临时 JSON 文件回传 `exit_code / duration / task_id / task_path /
  state / summary`，父进程据此打印最终块（`ExitCode / Duration / TaskId / Summary / State / TaskPath`）。
- **退出码语义**：Claude 干净退出 + 任务确实完成 → `0`；干净退出但任务未完成（注入失败 /
  卡欢迎页 / 长时间无响应）→ `1`；非干净退出（强杀）→ 保留 PTY 退出码（通常非 0）。

## 依赖

- Python 3.12
- PowerShell 7（`pwsh`）
- Claude Code（`claude`，已登录）
- Windows Terminal（`wt.exe`）
- `pywinpty`（提供 ConPTY）

```powershell
pip install pywinpty
```

如果你是从**别的项目目录**调用这个 skill 附带的 runtime，推荐总是使用
`runtime/delegate.py` 的绝对路径，并把目标仓库通过 `--project` 传入。

## 完整运行示例（runtime 层）

### 方式一：启动一个新的 visible 会话（推荐）

```powershell
python runtime/delegate.py --task .agent/tasks/example-task.md --project . --mode visible
```

行为：
1. 打开一个新的 Windows Terminal 标签页（标题 `Claude Worker: Agent Runtime`）
2. 在新标签页中启动 PowerShell 7，进入 `--project` 目录
3. 在标签页里启动 `visible_worker.py`
4. `visible_worker.py` 直接启动真实 Claude
5. 自动注入首轮任务提示，并把当前 turn sidecar 路径一并下发
6. 默认等待策略是 `startup`：父进程只等待到会话稳定启动，然后尽快返回

> 这一步的重点是“把会话成功交接出去”，不是同步等它最终完成。

### 方式二：直接委派一段自然语言任务

```powershell
python runtime/delegate.py --task "在项目根目录创建 hello.py，打印 Hello from Claude Worker" --project . --mode visible
```

会自动生成 `.agent/tasks/task-NNN.md`。

> `--project` 必须指向**已存在**的目录，否则会在开新标签页时报 `0x8007010b 目录名无效`。

#### 工作区信任与首次注入

visible mode 新建会话时，runtime **只读**检查 `%USERPROFILE%\.claude.json`（设置 `CLAUDE_CONFIG_DIR` 时读取其中的 `.claude.json`）：

1. 已存在 `hasTrustDialogAccepted: true`：维持原行为，等待 `--visible-startup-delay`（默认 8 秒）后注入任务。
2. 新项目、未信任项目或状态文件无法读取：不写入、不创建备份，也不修改 `.claude.json`；启动 Claude 后轮询当前终端。
3. 轮询同时识别 `Accessing workspace`、`Quick safety check` 和 `Yes, I trust this folder` 时，状态显示为 `WaitingWorkspaceTrust` 并弹出“请先信任工作区”通知。
4. 用户选择信任后，只有检测到正常 Claude 输入框才自动注入首轮任务一次；选择退出或 Claude 关闭则不会注入。
5. 复用已有 visible 会话发送 followup 时不处理 workspace trust。

#### 默认权限与 effort

新建 visible 会话会合并更新 Claude 官方用户级配置 `%USERPROFILE%\.claude\settings.json`（或 `CLAUDE_CONFIG_DIR\settings.json`），不会改写 `.claude.json`：

1. `permissions.defaultMode` 设为 `auto`，常规读取、编辑、构建和测试尽量不打扰。
2. 启用 `autoMode.classifyAllShell`；删除命令与会改变 Git 暂存区、工作区、历史或远端的常见 Git 命令仍放入 `permissions.ask`，会要求确认。
3. 原有未知设置和既有 `permissions.ask` 项会保留；JSON 格式异常或并发变化时不覆盖文件。
4. 新会话根据任务文本确定性选择 `low`、`medium`、`high` 或 `xhigh` effort（自动选择永不使用 `max`）。用 `--claude-effort low|medium|high|xhigh|max` 可显式覆盖；已有 visible 会话的 followup 不会改变 effort。

### 方式三：wait-visible-session（长期盯结果）

```powershell
python runtime/delegate.py --project . --wait-visible-session --session-id visible-01
```

默认语义：

1. `--wait-until review`
2. 以当前 turn 的 `turn sidecar` 为完成证据
3. 只有当 sidecar 已由 worker 提升为 `completed_waiting_review`，才视为真正完成并返回
4. 终端尾屏后来刷新为 `Running` 不会撤销已确认完成的 turn；显式 followup 会创建下一轮，再等待其自己的 sidecar

也支持：

```powershell
python runtime/delegate.py --project . --wait-visible-session --session-id visible-01 --wait-until approval
python runtime/delegate.py --project . --wait-visible-session --run-id 20260710-165147-22196 --wait-timeout 900
```

说明：

- `approval` / `input` 是中间可交接状态
- `review` 是默认最终完成状态
- `status_file` 决定“当前会话是否真的停下”
- `sidecar` 决定“本轮完成摘要是否可信”

接口约定见 [docs/2026-07-09-visible-mode-skill-plugin-interface.md](docs/2026-07-09-visible-mode-skill-plugin-interface.md)。

### 方式四：向已有 visible 会话追加 followup

```powershell
python runtime/delegate.py --task "根据验收意见修复 sidecar 收口问题" --project . --mode visible --session-id visible-01
```

适合：第二轮返修、补充说明、继续未完成任务。

### 方式五：列出当前项目可复用的 visible 会话

```powershell
python runtime/delegate.py --project . --list-visible-sessions
```

适合：忘了 `session_id`，或要先判断应该 followup 还是重新启动。

### 方式六：不开新标签页（调试 / 本地排查）

```powershell
python runtime/delegate.py --task .agent/tasks/example-task.md --project . --no-new-tab
```

## Codex 集成

在 Codex 里，推荐把它当成一个“自然语言触发的 skill”，而不是让用户手写 runtime
命令。只要用户明确表达类似：

- `使用 claude 执行这个任务`
- `用 claude 跑一下`
- `交给 claude 做`
- `继续让 claude 处理 visible-01 这个会话`

Codex 就应该把请求转换成 `start visible / wait visible / followup / list visible` 之一。

底层等价命令通常是：

```powershell
python runtime/delegate.py --task "<task.md 路径或任务文本>" --project "<项目目录>" --mode visible
```

推荐拆成两步：

1. `runtime/delegate.py --mode visible` 启动并拿到 `session_id/run_id`
2. `runtime/delegate.py --wait-visible-session ...` 长期盯结果

这样更适合真实开发中的长任务、approval 停顿与多会话并行。

### 在 Codex 中自然语言使用示例

下面这些示例是**直接对 Codex 说的话**，不是 shell 命令。命中 `use-claude`
skill 后，Codex 会把自然语言任务转换成 `runtime/delegate.py` 的启动 / 等待 /
followup / list 调用。

#### 1. 直接启动一个新的 Claude visible 会话

```text
使用 claude 执行这个任务：检查当前项目里 wait-visible-session 的实现和 README 是否一致，
如果不一致就修正文档。请先启动 visible 会话，把 session_id 和 run_id 返回给我。
```

适合：长任务、文档修订、代码实现这类不想阻塞当前会话的工作。

#### 2. 启动后立刻进入长期等待

```text
用 claude 跑一下这个任务：修复 visible mode 的一个 bug，工作目录就是当前仓库。
启动后帮我持续等待到 review 完成，再把最终 summary、session_id、run_id 和状态告诉我。
```

适合：希望 Codex 自动完成 `start visible -> wait visible -> 汇报结果` 的场景。

#### 3. 对已有会话追加 followup

```text
继续让 claude 处理 visible-01 这个会话：根据我刚才的验收意见，补上 README 里
“在 Codex 中自然语言使用”的示例，并保持现有文档风格。
```

适合：同一个任务做第二轮返修、补充需求或继续未完成工作。

#### 4. 只等待指定会话，不新开窗口

```text
帮我等待 visible-01 这个 Claude 会话，直到 review 完成为止。完成后把最终状态和摘要告诉我。
```

适合：你已经有 `session_id`，只想让 Codex 代为跟踪结果。

#### 5. 先查看当前有哪些可复用会话

```text
帮我看看当前项目有哪些可复用的 Claude visible 会话；如果只有一个，顺便告诉我它的
session_id、run_id 和当前状态。
```

适合：忘了会话编号，或者想判断应该 followup 还是重新启动。

#### 推荐说法

- 新任务尽量说清楚：目标、作用目录、是否要自动等待完成
- 返修任务尽量带上：`session_id` 和新的验收要求
- 如果任务可能暂停在人工确认，明确告诉 Codex：需要在 `approval` 或 `input`
  状态时及时回报

## 关键设计点

| 要求 | 实现 |
|------|------|
| 保留真实 Terminal | 使用 ConPTY (pywinpty)，非后台 subprocess |
| 用户可见完整过程 | PTY 输出实时转发到 stdout |
| 不使用键盘模拟 | 直接 `pty.write()` 写 PTY 输入流，不调用 SendInput/keybd_event |
| 随时人工接管 | stdin 转发线程把用户输入送入 PTY |
| 自动注入提示 | 检测 Claude 就绪后写入提示 + `\r` |
| Windows 优先 | wt.exe / pwsh / ConPTY 全链路 Windows 原生 |

## 参数说明

```powershell
python runtime/delegate.py --help
```

| 参数 | 默认 | 说明 |
|------|------|------|
| `--task` | （必填） | task.md 路径或任务描述 |
| `--project` | `.` | Worker 工作目录 |
| `--mode` | `hidden` | `hidden`=ConPTY 自动化；`visible`=真实终端直连 Claude |
| `--pwsh` | `pwsh` | PowerShell 7 可执行 |
| `--claude` | `claude` | Claude Code 命令 |
| `--ready-timeout` | `60` | 等待 Claude 就绪秒数 |
| `--completion-idle` | `12` | 判定完成的输出静默秒数 |
| `--visible-startup-delay` | `8.0` | 已信任项目下，visible mode 等待 Claude 输入框稳定后再注入任务的秒数 |
| `--visible-detect-window` | `20.0` | visible mode 在启动关键阶段保留状态检测的秒数 |
| `--visible-wait` | `startup` | visible new-tab 启动命令的等待策略：`startup` 或 `handoff` |
| `--claude-effort` | 自动判定 | 新 visible 会话 Claude 推理等级：`low/medium/high/xhigh/max`；显式值优先 |
| `--confirm-visible-complete` | off | 手动把当前 visible 会话标记为等待验收 |
| `--list-visible-sessions` | off | 列出当前 `project` 下活动中的 visible 会话 |
| `--wait-visible-session` | off | 阻塞等待指定 visible 会话达到目标状态 |
| `--wait-until` | `review` | wait-visible-session 的目标状态：`review/approval/input/handoff/exit` |
| `--wait-timeout` | `0` | wait-visible-session 超时秒数；`0` 表示不设超时 |
| `--wait-poll-interval` | `2` | wait-visible-session 的轮询间隔秒数 |
| `--session-id` | none | visible 会话标识；可用于 followup 或 wait |
| `--run-id` | none | visible 运行标识；可用于 wait / 排查 |
| `--no-auto-exit` | off | 不自动退出，保持会话 |
| `--no-new-tab` | off | 不开新标签页 |
