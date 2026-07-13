# Agent Runtime (MVP)

> 一个用于管理 AI CLI Worker 的轻量级 Runtime。
> Agent Runtime 不替代 AI CLI，而是管理 AI CLI。
> 第一阶段目标：
>
> **让 Codex 成为 Leader，Claude Code 成为真正可观察的 Worker。**

---

# 一、项目背景

目前 AI CLI（Codex CLI、Claude Code、Gemini CLI 等）都只能作为单独的 Agent 工作。

例如：

```
Codex
    ↓
规划
    ↓
人工打开 Claude
    ↓
复制 Prompt
    ↓
Claude Coding
    ↓
回到 Codex
```

整个流程需要人工切换。

希望能够实现：

```
Codex

↓

自动创建 Claude Worker

↓

Claude 自动开始工作

↓

Codex 等待

↓

Claude 完成

↓

Codex Review
```

整个 Worker 仍然保持真实 Terminal。

---

# 二、设计目标

## 必须满足

✅ 保留真实 Terminal

✅ 保留 Claude Code 原生体验

✅ 可以实时看到 Claude 的执行过程

✅ 可以随时人工接管

✅ 不修改 Claude Code

✅ 不修改 Codex CLI

✅ Windows 优先

---

# 三、整体架构

```
             User

               │

               ▼

          Codex CLI

               │

      Delegate Command

               │

               ▼

        Agent Runtime

               │

       Create Worker

               │

               ▼

      PowerShell 7

               │

               ▼

        Claude Code

               │

               ▼

        Real Terminal
```

---

# 四、第一阶段 MVP

仅支持：

```
Codex

↓

delegate.exe

↓

Claude Code
```

其它模型暂不支持。

---

# 五、工作流程

## Step1

Codex：

```
实现 JWT 登录
```

发现：

需要 Coding。

执行：

```
delegate.exe
```

---

## Step2

Runtime：

生成：

```
.agent/tasks/task-001.md
```

例如：

```
# Task

实现 JWT 登录

## Context

...

## Requirements

...

```

---

## Step3

Runtime：

启动：

```
pwsh
```

然后：

```
claude
```

---

## Step4

等待 Claude Ready

例如检测：

```
>
```

或者欢迎信息。

---

## Step5

自动输入：

```
请阅读：

.agent/tasks/task-001.md

完成后开始工作。
```

自动 Enter。

---

## Step6

Claude 开始工作。

整个 Terminal：

完全可见。

例如：

```
Reading...

Searching...

Editing...

Running Tests...
```

用户可以一直观看。

---

## Step7

Claude 完成。

Runtime：

等待退出。

返回：

```
ExitCode

Summary

Duration
```

---

# 六、为什么不用后台 Agent

后台 Agent：

```
Tool()

↓

Done
```

无法看到真实过程。

本项目：

保留：

真实 Terminal。

---

# 七、目录规划

MVP 采用平铺结构（根目录脚本 + `logs/` + `.agent/`），便于直接运行与调试。
未来多 Worker / 多模型阶段再按 `runtime/ worker/ task/ config/` 拆包。

```
agent-runtime/

    delegate.py          # 入口：接收任务 / 新开 WT 标签页 / 等待结果

    worker_manager.py    # Worker 管理与生命周期编排

    claude_worker.py     # ConPTY 真实终端 Worker

    task_manager.py      # 任务文件管理

    config.py            # 统一配置

    logger.py            # 统一日志 / Worker History / 结果落盘

    requirements.txt

    logs/                # 运行日志（PTY 原始输出）

    .agent/

        tasks/           # 登记后的 task-NNN.md

        history/         # 每次 Worker 执行的历史

```

---

# 八、Python 模块

## delegate.py

入口。

负责：

```
接收任务

新开 Windows Terminal 标签页（父进程）

子进程运行 Worker

父进程等待并回传 ExitCode / Summary / Duration

以 Claude 退出码退出
```

---

## worker_manager.py

负责：

```
根据任务创建 ClaudeWorker

编排 Worker 生命周期

通过 logger 写入历史
```

---

## claude_worker.py

负责：

```
通过 ConPTY 启动 PowerShell

启动 Claude

发送 Prompt

读取 stdout 并实时转发

等待完成 / 退出
```

---

## task_manager.py

负责：

```
生成 / 登记 task.md

生成注入提示语
```

---

## config.py

负责：

```
统一读取配置

Claude 路径

PowerShell 路径

工作目录

超时配置

终端尺寸 / 行为开关
```

---

## logger.py

负责：

```
运行日志（PTY 原始输出落盘）

Worker History

结果摘要落盘（父子进程结果文件 IPC）
```

---

# 九、任务文件

例如：

```
.agent/tasks/task-001.md
```

内容：

```
# Task

实现 JWT 登录

# Context

项目：

credit-bi-portal

# Files

...

# Requirements

...

完成后：

1. 总结修改
2. 提交结果
```

---

# 十、Worker 生命周期

```
Idle

↓

Starting

↓

Waiting Claude

↓

Inject Prompt

↓

Running

↓

Completed

↓

Exit
```

---

# 十一、未来支持

## 多 Worker

```
Codex

↓

Claude Backend

Claude Review

Claude Refactor
```

---

## 多模型

```
Backend

↓

Claude

Review

↓

DeepSeek

Frontend

↓

Gemini
```

---

## Agent Registry

例如：

```
backend:
    command: claude

review:
    command: deepseek

frontend:
    command: gemini
```

---

## Dashboard

后续可增加：

```
Workers

Claude #1

Running

Claude #2

Idle
```

---

# 十二、第二阶段

增加：

```
delegate(
    role,
    task
)
```

而不是：

```
delegate_claude()
```

方便以后扩展。

---

# 十三、第三阶段

增加：

HTTP API

例如：

```
POST /delegate
```

供：

MCP

VSCode

其它 IDE

统一调用。

---

# 十四、第四阶段

增加：

MCP Adapter。

结构：

```
Codex

↓

MCP

↓

Runtime

↓

Worker
```

MCP 仅负责 Adapter。

Runtime 才是真正核心。

---

# 十五、最终目标

最终形成：

```
                Leader

                Codex

                  │

                  ▼

           Agent Runtime

      ┌─────────┼─────────┐

      ▼         ▼         ▼

 Claude      Gemini    DeepSeek

      ▼         ▼         ▼

  Real Terminal

      ▼

  Human Observable
```

整个系统中：

Leader 负责规划。

Worker 负责 Coding。

用户负责监督。

所有 Worker 都是真实 Terminal。