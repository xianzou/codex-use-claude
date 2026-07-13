# Agent Runtime (MVP)

一个用于管理 AI CLI Worker 的轻量级 Runtime。当前保留的主方向是
**visible-only**：在真实 Windows Terminal 中直接运行 Claude。

> 详见 [docs/Architecture Design.md](docs/Architecture Design.md) 与 [docs/task.md](docs/task.md)

当前推荐主链路：

- `visible mode`：通过真实 Windows Terminal 直接运行 Claude，优先保证 TUI 清晰可读
- `wait-visible-session`：对已启动的 visible 会话按 `session_id/run_id` 做长期状态跟踪

## 文件结构

```
agent-runtime/
├── delegate.py          # 入口：hidden/visible 分流、新开 WT 标签页、等待并回传结果
├── worker_manager.py    # Worker 管理器：编排生命周期 + 通过 logger 写历史
├── claude_worker.py     # hidden mode 核心：ConPTY 启动 pwsh+claude，转发 IO，注入提示，完成判定
├── visible_worker.py    # visible mode 核心：真实终端直连 Claude，写 heartbeat/status/result
├── task_manager.py      # 任务文件管理：登记 .agent/tasks/task-NNN.md、生成注入提示
├── config.py            # 统一配置：路径/工作目录/超时/终端尺寸/行为开关
├── logger.py            # 统一日志：运行日志、Worker History、父子结果文件 IPC
├── requirements.txt     # 依赖（pywinpty）
├── logs/                # Worker 运行日志（PTY 原始输出，自动生成）
└── .agent/
    ├── tasks/           # 登记后的 task-NNN.md
    └── history/         # 每次 Worker 执行的历史记录（含清洗后的 Summary）
```

## 模块职责

| 模块 | 职责 |
|------|------|
| `delegate.py` | 入口；命令行解析；负责 visible 启动、session registry、wait/watch、followup 与完成收口 |
| `worker_manager.py` | hidden mode 下创建 `ClaudeWorker`、编排生命周期、通过 `logger` 写历史 |
| `claude_worker.py` | hidden mode：ConPTY 启动 pwsh+claude；PTY 输出实时转发到 stdout；stdin 转发实现接管；注入提示；完成判定；干净退出 |
| `visible_worker.py` | visible mode：在真实终端中直接启动 Claude，并写 heartbeat/status/result 供父进程感知 |
| `task_manager.py` | 登记任务文件、生成注入提示语 |
| `config.py` | 集中持有所有运行参数（Claude/PowerShell 路径、工作目录、超时、终端尺寸、行为开关、目录） |
| `logger.py` | 运行日志落盘、Worker History、父子进程结果文件 IPC |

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
pip install -r requirements.txt
```

## 完整运行示例

### 方式一：委派一个已有的 task.md（推荐，Codex 调用方式）

```powershell
python delegate.py --task .agent/tasks/example-task.md --project .
```

行为：
1. 打开一个新的 Windows Terminal 标签页（标题 `Claude Worker: Agent Runtime`）
2. 在新标签页中启动 PowerShell 7，进入 `--project` 目录
3. 启动 `claude`，等待就绪
4. 自动注入：`请阅读 <绝对路径>/task-NNN.md 后开始工作`
5. 实时显示 Claude 的 Reading / Searching / Editing 过程
6. Claude 完成后自动 `/exit`；任务确实完成且干净退出时父进程返回 `ExitCode 0`，
   否则（注入失败 / 卡欢迎页 / 长时间无响应）返回非 0

> 在新标签页中你可以随时直接键入内容接管 Claude（输入会转发到 PTY）。

### 方式二：直接委派一段任务描述

```powershell
python delegate.py --task "在项目根目录创建 hello.py，打印 Hello from Claude Worker" --project .
```

会自动生成 `.agent/tasks/task-NNN.md`。

> `--project` 必须指向**已存在**的目录，否则会在开新标签页时报 `0x8007010b 目录名无效`。
> 指向非本仓库的目录时，还需先解决 Claude 的 workspace trust（见下文「用到其它项目时」）。

### 方式三：不开新标签页（在当前终端直接运行，便于调试）

```powershell
python delegate.py --task .agent/tasks/example-task.md --project . --no-new-tab
```

### 方式四：visible mode（当前推荐）

```powershell
python delegate.py --task .agent/tasks/example-task.md --project . --mode visible
```

当前 visible mode 行为：

1. `delegate.py` 先登记任务文件
2. 打开新的 Windows Terminal 标签页
3. 在标签页里启动 `visible_worker.py`
4. `visible_worker.py` 直接启动真实 Claude
5. 自动注入首轮任务提示，并把当前 turn sidecar 路径一并下发
6. 默认等待策略是 `startup`：父进程只等待到会话稳定启动，然后尽快返回
7. 同项目再次调用 visible mode 时，不带 `--session-id` 默认新建会话；带 `--session-id` 时向指定会话 followup
8. 真正长期盯结果时，应改用独立的 `wait-visible-session` 命令，而不是继续阻塞启动命令

当前边界：

- 不自动退出 Claude
- 不自动关闭窗口
- 同一 `project_dir` 默认支持最多 `3` 个活动 visible 会话

### 方式五：wait-visible-session（长期盯结果）

```powershell
python delegate.py --project . --wait-visible-session --session-id visible-01
```

默认语义：

1. `--wait-until review`
2. 以 `status_file.state` 为主状态源
3. 以 `turn sidecar` 为完成证据
4. 只有当：
   - `status.state == WaitingNextInstruction`
   - 且对应 sidecar 通过校验
   才视为真正完成并返回

也支持：

```powershell
python delegate.py --project . --wait-visible-session --session-id visible-01 --wait-until approval
python delegate.py --project . --wait-visible-session --run-id 20260710-165147-22196 --wait-timeout 900
```

说明：

- `approval` / `input` 是中间可交接状态
- `review` 是默认最终完成状态
- `status_file` 决定“当前会话是否真的停下”
- `sidecar` 决定“本轮完成摘要是否可信”

接口约定见 [docs/2026-07-09-visible-mode-skill-plugin-interface.md](docs/2026-07-09-visible-mode-skill-plugin-interface.md)。

## Codex 集成

Codex 作为 Leader，在需要 Coding 时执行：

```
python delegate.exe --task "<task.md 路径>" --project "<项目目录>"
```

推荐拆成两步：

1. `delegate.py --mode visible` 启动并拿到 `session_id/run_id`
2. `delegate.py --wait-visible-session ...` 长期盯结果

这样更适合真实开发中的长任务、approval 停顿与多会话并行。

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

```
python delegate.py --help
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
| `--visible-wait` | `startup` | visible new-tab 启动命令的等待策略：`startup` 或 `handoff` |
| `--wait-visible-session` | off | 阻塞等待指定 visible 会话达到目标状态 |
| `--wait-until` | `review` | wait-visible-session 的目标状态：`review/approval/input/handoff/exit` |
| `--wait-timeout` | `0` | wait-visible-session 超时秒数；`0` 表示不设超时 |
| `--wait-poll-interval` | `2` | wait-visible-session 的轮询间隔秒数 |
| `--session-id` | none | visible 会话标识；可用于 followup 或 wait |
| `--run-id` | none | visible 运行标识；可用于 wait / 排查 |
| `--no-auto-exit` | off | 不自动退出，保持会话 |
| `--no-new-tab` | off | 不开新标签页 |
