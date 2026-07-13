# Visible Mode 长会话深度审计 v2（2026-07-10）

> 本文是 task-106 的产物。相对 task-105 的首版审计（`docs/2026-07-10-visible-mode-long-session-audit.md`），本轮做了更深的等待模型对比、真实使用场景推演，并在当前代码上重新实测了关键结论。阅读范围覆盖任务列出的全部 11 个文件，并附带 5 条真实验证命令的观察结果。
>
> 阅读节奏：第一阶段系统阅读与笔记 → 第二阶段代码与测试交叉验证 → 第三阶段整理文档 → 第四阶段回看补结论。本文按此节奏组织，每节都给出明确结论与建议，而非罗列。

## 0. 审计范围与方法

本轮交叉比对的文件：

- 设计 / 进展 / 交接文档：`docs/2026-07-10-visible-mode-next-session-handoff.md`、`docs/2026-07-10-visible-mode-current-progress.md`、`docs/2026-07-10-visible-mode-multi-session-design.md`
- 入口与协议：`README.md`、`delegate.py`、`visible_worker.py`、`visible_protocol.py`、`task_manager.py`、`logger.py`
- 测试：`tests/test_delegate_visible_handoff.py`、`tests/test_visible_completion_sidecar.py`、`tests/test_visible_session_reuse.py`
- 前序结论：task-105 审计记忆（`visible-mode-audit-105`）

方法上，本文不重复 task-105 已坐实的事实，而是：(1) 在当前代码上复测这些事实是否仍然成立；(2) 把审计重点放到 task-105 未充分展开的「三种等待模型的返回点差异」「长任务/卡住场景下的真实行为」「exit code 语义过载」这三条主线上。

**一句话总结论**：visible-only 主链路在功能层面已经稳定，多会话 registry、完成感知、状态检测都可用且被测试覆盖；当前真正尚未收敛的不是「完成感知断裂」（那已被修复），而是「exit code 0 的语义在 startup 等待模型下被过载为『已启动』而非『已完成』」「长任务下默认等待模型不再阻塞但调用方语义没跟上」「hidden mode 代码与默认值仍与 visible-only 方向矛盾」这三件事。

## 1. 当前 visible-only 模型总览

### 1.1 运行模型

当前 runtime 的核心身份模型是三层结构：

```
project_dir  ->  session_id  ->  turn_index
```

- `project_dir`：项目归组，不再承担「单活动 visible 会话」锁语义。
- `session_id`：标识一个独立的 visible Claude 窗口，默认形如 `visible-01/02/03`，同项目下可并存，硬上限 `_DEFAULT_MAX_VISIBLE_SESSIONS = 3`。
- `turn_index`：区分同一会话中的首轮执行、followup 返修轮次，从 1 开始递增。

每个会话有独立的 `run_id`（格式 `YYYYMMDD-HHMMSS-<pid>`）、独立的 `run_dir`（`<project_dir>/.agent/runs/<run_id>`）、独立的 `status_file` / `result_file` / `command_file`（均在系统 tempdir，按 pid+时间戳命名，天然不串）。

### 1.2 进程拓扑

一次「新开标签页」的 visible 启动涉及两个进程：

- **父进程**：`delegate.py main()` → `launch_visible_mode()` → `subprocess.Popen(wt new-tab ...)` 拉起一个真实 Windows Terminal 标签页，随后进入某个等待函数阻塞，直到满足返回条件后以 exit code 退出。
- **子进程（visible worker）**：在 wt 标签页里运行 `visible_worker.py`，直接 `subprocess.Popen(claude)` 启动真实 Claude，并维护心跳、状态、状态检测、followup 注入、turn sidecar 提升。

父子之间**不通过管道通信**，而是通过 tempdir 里的 JSON 文件做 IPC（`logger.write_result` 是原子 `os.replace` 写）。这是整个模型的关键设计决策：父进程完全靠轮询磁盘文件感知子进程，子进程不依赖父进程存活即可继续工作。

### 1.3 完成感知链路（复测：仍然成立）

task-105 已坐实「完成感知链路断裂已修复」，本轮在当前代码上再次复测，结论不变：

- `delegate._read_valid_active_turn_sidecar()` 调用 `validate_turn_sidecar()`，其 `allowed_phases={SIDECAR_PHASE_CANDIDATE, SIDECAR_PHASE_COMPLETED}`，即 **`candidate_completed` 与 `completed_waiting_review` 两种 phase 都被接受**。
- 实测：写入一个 `phase=candidate_completed, waiting_for=review, summary 非空, written_at>0` 的 turn sidecar 后，`_sidecar_completion_ready(status)` 返回 `True`，`_read_valid_active_turn_sidecar` 返回的 phase 正是 `candidate_completed`。
- 因此只要 Claude 在会话里写出候选 sidecar（这正是任务注入提示里要求的），父进程在下一个 0.5s 轮询周期就会命中并早返回 0，**即便此时 worker 的 `state` 字段仍是 `Running`**。这是「完成感知」能工作的根本机制。

对应代码：`delegate.py:370-390`（`_sidecar_completion_ready` / `_read_valid_active_turn_sidecar`）、`visible_protocol.py:102-162`（`validate_turn_sidecar`）。

### 1.4 状态机

`visible_worker.py` 把控制台尾屏文本分类成以下状态（`_classify_console_state`，`visible_worker.py:302-324`）：

| 状态 | 含义 | 是否触发通知 | 是否阻塞 followup |
|------|------|--------------|-------------------|
| `Running` | Claude 正在工作 / 无法判定为停住态 | 否（60s 无尾屏变化才预警） | 否 |
| `WaitingUserApproval` | 停在 `Do you want to proceed?` / `1. Yes 2. No` 等授权菜单 | 是（含系统提示音） | **是** |
| `WaitingUserInput` | 停在开放式反问 / 选项式问题 | 是 | 否（但语义上应先回答） |
| `WaitingNextInstruction` | 本轮已完成，停在会话等验收 / followup | 是（标题「Claude 已完成，等待验收」） | 否（这是可注入 followup 的前提） |
| `WaitingLogin` / `WaitingStartupConfirm` | 卡登录 / 卡启动确认 | 是 | 是 |

注意 `_VISIBLE_HANDOFF_STATES = {WaitingNextInstruction, WaitingUserInput, WaitingUserApproval}`（`delegate.py:145-149`）——这三个状态都会让父进程的等待函数提前返回 0（见第 2 节）。而 `_VISIBLE_REUSE_BLOCKING_STATES = {WaitingUserApproval, WaitingLogin, WaitingStartupConfirm}`（`delegate.py:140-144`）——这三个状态会拒绝排队新 followup。两者交集是 `WaitingUserApproval`：它既会让父进程交接返回，又会阻止复用注入，语义自洽。

## 2. startup / handoff / wait-visible-session 三种等待模型对比

这是本轮审计的重点。`delegate.py` 里其实有三套截然不同的「等待」逻辑，分别对应三种使用姿态，它们的返回点、deadline、exit code 语义完全不同，混淆它们是大多数误判的根源。

### 2.1 模型 A：startup 等待（默认）

- **触发**：`--mode visible` 且 `--visible-wait startup`（这是默认值）。
- **函数**：`_wait_for_visible_session_ready()`（`delegate.py:908-1013`）。
- **deadline**：`_CHILD_STARTUP_GRACE = 20s`。
- **返回 0 的条件**（满足任一）：
  1. result_file 已写出（子进程直接结束）；
  2. `_sidecar_completion_ready(status)` 为真（Claude 已写候选/完成 sidecar）；
  3. `state in _VISIBLE_HANDOFF_STATES`（进入可交接态）；
  4. **`state not in _VISIBLE_STARTUP_TRANSIENT_STATES and claude_pid > 0`** —— 即 worker 已把状态从 `Starting/LaunchingClaude` 推进到 `Running`（或 `InjectingPrompt`）且 Claude 进程已拉起。
- **返回 1**：子进程在启动阶段退出 / 心跳中断 / 20s 内未完成启动交接。
- **典型返回时机**：worker 在 `subprocess.Popen(claude)` 之后立即 `_update_state(Running)` 并设置 `claude_pid`（`visible_worker.py:995-997`），父进程下一个 0.5s 轮询即命中条件 4，**通常在 1～2 秒内返回 0**。

**关键结论（重要风险）**：条件 4 命中的时刻，worker 还没有完成首轮任务提示的注入。`visible_worker.run()` 的顺序是：Popen → 设 Running/claude_pid → 启动 watch 线程 → `_update_state("InjectingPrompt")` → `_inject_prompt(initial_prompt, startup_delay)`，而 `_inject_prompt` 内部先 `time.sleep(startup_delay)`（默认 8s）才真正写提示（`visible_worker.py:908-913`）。也就是说，**父进程在 startup 模式下返回 exit code 0 时，任务提示很可能还没被注入 Claude**。

这意味着 startup 模式的 exit code 0 语义是「会话已稳定启动并交接」，**不是**「任务已完成」。任何把 `delegate` 当同步调用、用 exit code 判断「做完了」的外层调用方（subagent / Codex），在 startup 模式下都会得到一个**过早的成功信号**。这是「完成了但父进程没返回」的反面——现在是「父进程返回了但任务还没开始」。

### 2.2 模型 B：handoff 等待

- **触发**：`--mode visible` 且 `--visible-wait handoff`。
- **函数**：`_wait_for_worker_result()`（`delegate.py:820-905`）。
- **deadline**：`6 * 3600 = 21600s`（6 小时）。
- **返回 0 的条件**：result_file 写出 / sidecar 完成 / 进入 handoff 状态。
- **返回 1**：子进程退出 / 心跳中断 / 启动阶段（20s）未见到 status。
- **返回 3**：6 小时超时。
- **典型返回时机**：等到 Claude 真正完成本轮（写出候选 sidecar 或进入 `WaitingNextInstruction`）才返回。

handoff 模式才是「同步等到完成」的语义，它的 exit code 0 确实代表「本轮已完成、等待验收」。但它的代价是父进程会阻塞到 Claude 完成为止——**这正是 handoff 文档所描述的 124s 外层超时会咬人的场景**：如果外层 shell/subagent 自身有约 124s 的同步等待上限，而任务本身需要更久，外层会先超时截断，即便 delegate 内部 deadline 是 6h。

### 2.3 模型 C：wait-visible-session（独立跟踪命令）

- **触发**：`delegate.py --wait-visible-session [--session-id X | --run-id Y] [--wait-until ...] [--wait-timeout N]`，是一个独立命令，不启动新会话，只盯一个**已存在**的会话。
- **函数**：`_wait_for_visible_session()`（`delegate.py:1073-1221`）。
- **deadline**：`--wait-timeout` 默认 `0.0`，即 **不设超时（deadline=None，无限等待）**。
- **`--wait-until` 目标**（`delegate.py:1056-1070`）：
  - `review`（默认）：sidecar 完成（候选或完成态）即返回 0；
  - `approval`：进入 `WaitingUserApproval` 即返回 0；
  - `input`：进入 `WaitingUserInput` 即返回 0；
  - `handoff`：sidecar 完成或进入任一 handoff 状态即返回 0；
  - `exit`：会话退出（`Exit/Aborted/Failed`）即返回，exit code 取会话 exit code。
- **返回 1**：目标会话状态文件不可读 / 子进程已退出但未见到完成 sidecar / 心跳中断。
- **返回 3**：`--wait-timeout` 到期。
- **关键特性**：它只在开始时解析一次目标（`_resolve_visible_wait_target`，`delegate.py:1032-1053`），之后一直轮询该会话的 `status_file`。会话存活但长期卡在 `Running`（心跳正常、Claude 假死）时，**默认无超时，会无限阻塞**——这是「subagent 长期盯结果」场景的主要风险点（见第 4.5 节）。

### 2.4 三模型对比表

| 维度 | startup（默认） | handoff | wait-visible-session |
|------|-----------------|---------|----------------------|
| 函数 | `_wait_for_visible_session_ready` | `_wait_for_worker_result` | `_wait_for_visible_session` |
| 触发方式 | `--mode visible`（默认） | `--visible-wait handoff` | `--wait-visible-session` 独立命令 |
| 内部 deadline | 20s | 6h | 默认无（`--wait-timeout=0`） |
| 典型返回时机 | 会话稳定启动（~1-2s） | 本轮完成 / 交接 | 目标状态命中 |
| exit 0 语义 | **已启动并交接**（非完成） | 本轮已完成、待验收 | 目标状态已达成 |
| 是否适合长任务 | 是（早返回，靠跟踪续接） | **否**（外层 124s 会截断） | 是（但需设 timeout） |
| 是否需要外层再跟踪 | **必须** | 不需要 | 本身就是跟踪 |

**结论与建议**：

1. 三种模型各有定位，没有一种是「万能」的。当前默认选 startup 是正确的——它让长任务不再被 124s 截断。但 startup 的 exit 0 语义必须被外层正确理解，否则会把「已启动」误读成「已完成」。
2. handoff 模式只适合「确信能在 124s 内完成的短任务 + 想要同步拿到完成结果」的场景，不适合真实开发任务。
3. wait-visible-session 是长任务跟踪的主力，但**默认无超时是个陷阱**——建议调用方永远显式带 `--wait-timeout`，否则一旦 Claude 假死且心跳未断，subagent 会无限挂起。

## 3. session registry / session_id / run_id / sidecar / status_file 的协作关系

### 3.1 各对象职责

- **session registry**：项目级会话注册表，文件路径 `<tempdir>/agent-runtime-visible-<sha1(project_dir.lower())[:12]>.json`（`delegate.py:157-159`）。内容是 `{project_dir, sessions:[...], updated_at}`。所有「列会话 / 新建会话 / 复用会话 / 上限判定」都先读写它，且通过 `_acquire_visible_registry_lock`（msvcrt 文件锁，`delegate.py:167-182`）做跨进程互斥。
- **session_id**：会话身份，registry 里每条 session 的主键。`_reserve_visible_session`（`delegate.py:579-624`）负责原子预占：带 `--session-id` 时若已存在则返回 None（让上层走 followup 或报上限）；不带时从 `visible-01..03` 里挑第一个空闲槽。
- **run_id**：一次 run 的唯一标识，`<时间>-<pid>`。绑定 `run_dir = <project>/.agent/runs/<run_id>`。一个 session 在其生命周期里通常只有一个 run_id（followup 复用同一 run_dir，turn_index 递增）。
- **status_file**：worker 的心跳 + 当前状态，tempdir 里 `agent-runtime-status-<sid>.json`。心跳线程每 3s 写一次（`_HEARTBEAT_INTERVAL=3.0`），状态变化时立即写。父进程和 wait 命令都靠轮询它感知进度。staleness 阈值 `_HEARTBEAT_STALE_TIMEOUT=15s`。
- **result_file**：worker 退出时写的最终结果（exit_code/duration/summary/state）。normal 退出路径才写；visible 会话通常不 normal 退出（保持打开），所以 visible 链路里 result_file 经常缺席，父进程靠 status_file + sidecar 判断。
- **command_file**：复用通道。主会话要向已有会话追加 followup 时，`_queue_visible_followup`（`delegate.py:745-773`）把 followup 命令写进 command_file；worker 的 `_command_watch_loop`（`visible_worker.py:759-827`）每 1s 轮询消费。
- **turn sidecar**：`<run_dir>/turn-<NNN>.status.json`。每轮完成的权威信号，由 Claude 自己写（候选态 `candidate_completed`），worker 检测到 `WaitingNextInstruction` 时把它**提升**为 `completed_waiting_review`（`_write_turn_completion_sidecar`，`visible_worker.py:717-756`）。父进程靠它判定「真的完成了」。

### 3.2 协作时序（首轮新会话）

```
delegate.launch_visible_mode
  ├─ _read_visible_sessions          # 看现有会话，决定复用还是新建
  ├─ _reserve_visible_session        # 原子预占 session_id，写 registry
  ├─ _create_visible_run_context     # 建 run_dir + meta.json
  ├─ Popen(wt new-tab -> visible_worker.py ...)
  └─ _wait_for_visible_session_ready # 轮询 status_file
        ├─ 见 Running+claude_pid -> 返回 0（startup 交接）
        └─ 或见 sidecar/handoff -> 返回 0

visible_worker.run
  ├─ 写初始 status(state=Starting)
  ├─ 心跳线程（3s）
  ├─ Popen(claude) -> state=Running, claude_pid
  ├─ 状态检测线程（1.5s 轮询尾屏 -> 分类状态 -> 写 status / 写 sidecar / 通知）
  ├─ 命令监听线程（1s 轮询 command_file -> 注入 followup）
  └─ _inject_prompt(首轮提示, startup_delay=8s)
```

### 3.3 协作时序（followup 复用）

```
delegate.launch_visible_mode --session-id visible-02
  ├─ _read_visible_sessions -> 命中 visible-02
  ├─ _queue_visible_followup
  │     ├─ 读 status_file 判 state（在阻塞态则拒绝）
  │     ├─ turn_index = active_turn_index + 1
  │     ├─ 构造 followup command（含新 turn 的 completion_status_file）
  │     └─ 写 command_file
  └─ 返回 0（不等 Claude 消费）

visible_worker._command_watch_loop
  ├─ 读到 command_file
  ├─ 判 _can_inject_reuse_prompt（必须已是 WaitingNextInstruction）
  ├─ 注入 followup 提示
  ├─ 更新 meta(active_task_id/active_turn_index/active_turn_status_file)
  └─ 删 command_file，state 回 Running
```

**结论与建议**：

1. 这套 registry + 文件 IPC 的协作整体是自洽的，跨进程互斥、原子写、心跳/pid 双重存活判定都到位。
2. 但 registry 的清理是**惰性**的：只有当有人调用 `_read_visible_sessions` 时，才会扫描各 session 的 status_file，把心跳过期或 pid 已死的会话剔除（`delegate.py:466-543`）。没有后台 reaper。因此手动关掉 visible 窗口后，在下一次 `_read_visible_sessions` 之前，该死会话仍占着 3 个槽位之一，可能导致新建会话被误判「达到上限」。建议补一个轻量后台清理或在上限判定时强制刷新一次（见第 7 节）。
3. `run_id` 在 followup 命令构造时是从 `Path(completion_status_file).parent.name` 反推的（`delegate.py:738`），依赖 `run_dir 名 == run_id` 这个命名约定。当前成立，但属隐式耦合，若 run_dir 结构变更会静默出错。

## 4. 真实使用场景分析

### 4.1 approval 长时间卡住

**场景**：Claude 执行中触发 `Do you want to proceed?` / `Read file` / `Create file` 等授权菜单，用户没及时发现。

**当前行为**：

- worker 状态检测把尾屏分类为 `WaitingUserApproval`（`_looks_like_waiting_for_approval`，`visible_worker.py:327-349`），覆盖了 `1. Yes / 2. No` 菜单、`Do you want to create ...?`、`Read file`/`Create file` 等动作型授权。
- 首次进入该状态弹右下角通知 + 系统提示音（`_notify_state` → `_show_notice`，`visible_worker.py:573-615`）。
- 持续 30s 未处理触发「Claude 仍在等待批准」二次预警（`_WAITING_APPROVAL_REMINDER_SECONDS=30`），同类预警 60s 内不重复（`_REMINDER_THROTTLE_SECONDS=60`）。
- 若父进程用 startup 等待：因为 `WaitingUserApproval ∈ _VISIBLE_HANDOFF_STATES`，父进程在 approval 出现时即返回 0（交接给人工）。这是合理的——approval 本就该交给人。
- 若父进程用 handoff 等待：同样在 approval 出现时返回 0，不会傻等。
- 主会话想追加 followup：`_queue_visible_followup` 检测到 `WaitingUserApproval ∈ _VISIBLE_REUSE_BLOCKING_STATES`，**拒绝排队**并提示「请先在 Claude 窗口处理后再追加返修指令」。正确。

**风险**：approval 长时间卡住时，`--wait-visible-session --wait-until review`（默认目标）会一直阻塞——因为 review 目标要求 sidecar 完成，而 approval 不写 sidecar。只有 `--wait-until approval` 才会在 approval 出现时返回。调用方若不清楚这点，会以为「review 一直没到 = 出问题了」，实际只是卡在 approval。建议在 wait 命令的进度日志里把当前 state 打清楚（当前 `_print_visible_wait_progress` 已打印 state，这点已做到，尚可）。

**结论**：approval 场景当前处理得当，通知、预警、阻塞复用、父进程交接四条都自洽。唯一需要外层理解的是：`--wait-until review` 在 approval 期间不会返回，需要改用 `approval` 或 `handoff` 目标。

### 4.2 user input 长时间卡住

**场景**：Claude 停下来反问，例如「请问这次你希望我修改哪个文件？」，用户没及时回复。

**当前行为**：

- `_looks_like_waiting_for_user_input`（`visible_worker.py:385-413`）覆盖：开放式中文/英文反问、`Which/What/How` 疑问句结构、交互式菜单（`Enter to select`）、确认式问句（`请确认是否继续`）。
- 首次进入弹通知（标题「Claude 等待回复」），持续 45s 触发二次预警（`_WAITING_USER_INPUT_REMINDER_SECONDS=45`）。
- `WaitingUserInput ∈ _VISIBLE_HANDOFF_STATES`，父进程 startup/handoff 等待都会在此返回 0。
- `WaitingUserInput ∉ _VISIBLE_REUSE_BLOCKING_STATES`，所以理论上可以排队 followup——但语义上该会话正在等用户回答当前问题，再排队一条新 followup 会和未回答的问题搅在一起。当前 `_queue_visible_followup` 不阻止这种情况，**这是个潜在边界**：用户 input 卡住时，主会话仍能排队新 followup，worker 的 `_command_watch_loop` 只在 `WaitingNextInstruction` 才注入（`_can_inject_reuse_prompt` 严格等于 `_looks_like_waiting_for_next_instruction`），所以新 followup 会**积压在 command_file 里不被消费**，直到用户先回答完当前问题、会话回到 `WaitingNextInstruction`。行为上不会丢指令，但会让人误以为「followup 排进去了却没执行」。

**结论**：user input 场景的检测和通知到位；但 `WaitingUserInput` 不在阻塞复用集合里，会让 followup 静默积压。建议要么把 `WaitingUserInput` 也加入 `_VISIBLE_REUSE_BLOCKING_STATES`（更安全，强制先回答当前问题），要么在排队时明确提示「当前会话正在等待用户回复，followup 将在当前问题回答后执行」。

### 4.3 长任务执行 5 到 20 分钟

**场景**：真实开发任务，Claude 持续工作 5～20 分钟才完成。

**当前行为**（startup 模式，默认）：

- 父进程在 ~1-2s 内返回 0（会话稳定启动），**远早于 124s 外层超时**。这是当前模型对长任务最大的改善——不再同步阻塞外层。
- worker 持续心跳（3s），状态检测线程持续运行（`_state_watch_loop` 是无限循环 daemon 线程，`detect_window` 只约束 login/startup 状态的降级时机，不影响 Running/approval/input/next-instruction 的长期检测，`visible_worker.py:840-860`）。
- Claude 长时间「思考」无尾屏变化时，60s 触发「Claude 可能已停滞」预警（`_RUNNING_STALL_WARNING_SECONDS=60`），但**只是通知，不杀进程、不改变等待**。心跳由独立线程维护，不受尾屏变化影响，所以长思考不会误判心跳中断。正确。
- 任务真正完成、Claude 写出候选 sidecar 后，**没有任何父进程在等它**（startup 模式父进程早就返回了）。完成信号只能由外层主动调用 `--wait-visible-session` 或 `--list-visible-sessions` 来获取。

**风险**：

1. **完成信号被动**：startup 模式下，完成后不会主动通知外层（worker 只在 visible 窗口弹通知，不会回调外层进程）。外层必须主动轮询/等待。如果外层是 subagent 且已经「以为任务在跑」就去做别的事，可能错过完成时机。
2. **`--wait-visible-session` 默认无超时**：外层若用 `--wait-visible-session --session-id X`（不带 `--wait-timeout`）盯长任务，会一直阻塞到完成或会话死亡。对 5～20 分钟任务这通常 OK（会话活着、心跳正常），但若 Claude 假死（心跳还在、尾屏不动），`--wait-until review` 会无限等。建议长任务盯结果时务必带 `--wait-timeout` 兜底。
3. **handoff 模式完全不适合长任务**：若误用 `--visible-wait handoff`，父进程同步等完成，124s 外层超时必咬。

**结论**：长任务在 startup 模式下是可工作的，但前提是外层理解「启动即交接、后续靠主动跟踪」的模型，并主动用 `--wait-visible-session`（带 timeout）盯完成。这是当前模型对长任务的核心支持方式，也是 handoff 文档里「问题 B」的正确解法。

### 4.4 主会话派发 Claude

**场景**：主会话（如 Codex / 另一个 Claude）需要把一个编码任务派发给 visible Claude worker。

**当前姿态**：

```powershell
python delegate.py --task <task.md> --project <dir> --mode visible
# 默认 startup 等待，~1-2s 返回 exit 0
```

**当前行为**：

- 主会话拿到 exit 0 后，**不能**据此判断任务完成（exit 0 = 已启动）。
- 要拿完成结果，主会话需续接：
  ```powershell
  python delegate.py --project <dir> --wait-visible-session --wait-until review --wait-timeout 1200
  ```
- 或主动轮询：
  ```powershell
  python delegate.py --project <dir> --list-visible-sessions
  ```
- 完成后若要返修：
  ```powershell
  python delegate.py --task <new.md> --project <dir> --mode visible --session-id visible-01
  ```

**风险**：

1. **exit code 语义过载是主会话派发场景的最大陷阱**。主会话如果按「exit 0 = 完成」的常识处理，会立即进入验收/下一步，实际任务还没开始。当前唯一的缓解是 stdout 打印的 summary 文本（startup 模式会打印「visible 会话已稳定启动，主会话先行交接返回；后续请通过 --list-visible-sessions 跟踪进度」），但靠人读文本不靠谱，靠 exit code 的自动化主会话会踩坑。
2. **无「派发即等待完成」的一体化命令**：主会话要自己拼「startup 启动 + wait 跟踪」两步。对自动化调用方不友好。

**结论与建议**：

1. 强烈建议为启动模式增加一个明确的退出码区分，或增加一个 `--visible-wait until-review`（= startup 启动后自动续接 wait review，带可配 timeout）的一体化模式，让主会话能一步到位拿到「完成」语义，同时不受 124s 截断（内部用 startup 早返回 + 后台 wait，或显式声明长等待）。
2. 在 README / 接口文档里**显式声明 startup 模式 exit 0 的语义**，避免调用方误读。当前 README 仍写「方式四：visible mode（当前推荐）」并描述旧的单会话复用语义，未覆盖 startup/handoff/wait 三模型的区别，需更新（见第 6 节）。

### 4.5 subagent 长期盯结果

**场景**：一个 subagent 被派去「盯着这个 visible 会话，完成了就回报」。

**当前姿态**：

```powershell
python delegate.py --project <dir> --wait-visible-session --session-id visible-01 --wait-until review
```

**当前行为**：

- `_wait_for_visible_session` 解析目标后，每 `--wait-poll-interval`（默认 2s）轮询 status_file。
- 命中 review（sidecar 完成）→ 返回 0。
- 会话 pid 死 / 心跳 15s 中断 / status_file 不可读 → 返回 1。
- `--wait-timeout` 到期 → 返回 3。
- 进度变化时打印 `[delegate] watch : session=... state=... elapsed=... target=...`（`_print_visible_wait_progress`，`delegate.py:1016-1029`）。

**风险**：

1. **默认无超时 + Claude 假死 = 无限挂起**：若 Claude 进程活着、心跳正常，但实际假死（尾屏不动、不写 sidecar），`--wait-until review` 永远等不到，subagent 无限阻塞。worker 的 `RunningStalled` 预警只弹通知，**不会让 wait 命令返回**。这是 subagent 长盯场景最现实的坑。
2. **目标解析只做一次**：`_resolve_visible_wait_target` 在开头解析一次 session，之后只盯它的 status_file。若该会话被清理或 status_file 路径变化（例如 worker 重启换了 run），wait 会盯到一个不再更新的文件。当前靠「status_file 不可读 → 返回 1」兜底，但若文件还在只是不再更新（worker 死了但文件残留），会一直等到心跳判定（15s）才返回 1，尚可接受。
3. **多会话时必须指定 --session-id / --run-id**：`_resolve_visible_wait_target` 在多于 1 个活动会话且未指定选择器时，返回错误「当前项目存在多个活动 visible 会话，请通过 --session-id 或 --run-id 指定目标」（`delegate.py:1051-1052`）。正确，但调用方需知道。

**结论与建议**：

1. subagent 长盯**必须带 `--wait-timeout`**，没有例外。建议在文档里把「不带 timeout 的 wait」标为危险用法。
2. 建议给 `--wait-visible-session` 增加一个「RunningStalled 超过 N 秒即返回非 0」的选项，让假死能被 wait 命令感知，而不只是弹通知。否则 subagent 永远不知道会话假死了。
3. 当前进度日志已打印 state，subagent 可据此判断「卡在 approval/input」并主动退出，这点体验尚可。

## 5. 当前实现已经解决的问题

汇总本轮审计确认**确实已闭环**的能力（不只看文档，而是结合代码与测试确认）：

1. **完成感知链路**：`candidate_completed` 与 `completed_waiting_review` 两种 sidecar phase 都被父进程接受；Claude 一写候选 sidecar，父进程下个轮询周期即早返回 0。实测通过（见第 8 节验证 5）。对应测试：`test_wait_for_worker_result_accepts_candidate_sidecar_with_iso_written_at`、`test_wait_for_worker_result_prefers_turn_sidecar_completion`、`test_visible_worker_promotes_valid_candidate_sidecar`。
2. **多会话 registry 与原子预占**：`_reserve_visible_session` 在 msvcrt 文件锁保护下分配 session_id，避免两个并发启动抢同一个 `visible-01`。`_upsert_visible_session` 并发安全有测试覆盖（`test_upsert_visible_session_is_safe_under_parallel_processes` 用两个真实子进程并发写，断言两条都在）。
3. **跨项目路径隔离**：registry 文件按 `sha1(project_dir.lower())` 隔离；task 路径、run_dir、status/result/command 文件均按项目+pid 隔离；`--project` 传给 worker 的是绝对路径。测试 `test_visible_registry_file_is_isolated_by_project_dir`、`test_launch_visible_mode_passes_absolute_task_file_for_other_project`、`test_launch_visible_mode_passes_resolved_project_to_worker` 覆盖。
4. **三种停住态检测**：`WaitingUserApproval` / `WaitingUserInput` / `WaitingNextInstruction` 的识别覆盖了真实尾屏样本（带 `❯`/`›` 光标、`accept edits on` 底栏、装饰线 `continue` 提示、交互式菜单、中英文开放式反问）。`test_visible_session_reuse.py` 里有 15+ 个基于真实尾屏快照的检测用例。
5. **完成态误判防护**：注入提示的回显（`_PROMPT_ECHO_PATTERNS`）不会被误判为完成；带 live activity 标记（`Searching…`/`Cultivating`）的尾屏不会被误判为 `WaitingNextInstruction`。`test_in_progress_prompt_echo_with_work_markers_is_not_misclassified_complete`、`test_prompt_echo_with_completion_marker_but_without_real_completion_is_not_complete` 覆盖。
6. **长时间停滞预警**：Running 60s 无变化、approval 30s、input 45s 三类预警，同类 60s 节流，followup 注入后重置计时器。`test_running_stall_triggers_warning_after_60_seconds`、`test_waiting_approval_rewarns_after_30_seconds`、`test_warning_is_throttled_within_60_seconds_for_same_state` 覆盖。
7. **approval 阻塞复用**：`WaitingUserApproval ∈ _VISIBLE_REUSE_BLOCKING_STATES`，卡授权时拒绝排队新 followup，不开第二个窗口，不把新任务注入当前 approval 会话。
8. **复用注入不污染输入区**：`_command_watch_loop` 注入 followup 时不再打印 `[visible] ...` 到 Claude 控制台。`test_reuse_injection_does_not_print_runtime_line_into_claude_console` 覆盖。
9. **手动确认完成**：`--confirm-visible-complete` 可把当前会话强制标记为 `completed_waiting_review`，作为 Claude 没写 sidecar 时的兜底。`test_manual_confirm_marks_current_visible_turn_complete` 覆盖。
10. **长任务不再被 124s 截断（启动路径）**：startup 等待默认在 ~1-2s 返回，外层 124s 不再咬启动路径。这是相对早期「同步等到完成」模型的根本改善。

## 6. 当前实现仍存在的风险与边界

按严重度从高到低：

### 6.1 【高】startup 模式 exit code 0 语义过载

如第 2.1、4.4 节所述，startup 模式（默认）在任务提示**尚未注入**时就返回 0。exit 0 在不同模型下含义不同（startup=已启动，handoff=已完成，wait review=目标达成），但都用同一个 0。自动化主会话/subagent 按「0=成功完成」处理会踩坑。

**建议**：为 startup 模式引入区分性退出码（如 0=完成、10=已启动待跟踪），或增加 `--visible-wait until-review` 一体化模式。这是本轮审计发现的最重要风险。

### 6.2 【高】`--mode` 默认仍是 `hidden`，与 visible-only 方向矛盾

`build_parser` 里 `--mode` 默认 `hidden`（`delegate.py:62-67`）。但项目方向已明确 visible-only、hidden 待移除（multi-session-design.md 第 11 节、current-progress.md 第 1 节）。这意味着「不带 --mode 的调用」仍走 hidden 链路，与方向不符。task-105 已指出，本轮确认仍未修。

**建议**：把默认改为 `visible`，或在 `--mode hidden` 时打印废弃警告。配合 hidden 代码移除一并做。

### 6.3 【高】hidden mode 代码与 README 仍以双轨描述

`claude_worker.py`（31KB）、`worker_manager.py`、`delegate.run_as_child` / `relaunch_in_new_tab`（hidden 路径）仍在。README 开头仍写「双模式运行」「hidden mode 继续使用 ConPTY」，且「方式四：visible mode」一节的描述停留在旧的单会话复用语义（「同项目再次调用 visible mode 时，优先复用当前会话」——与当前「默认新建、--session-id 才复用」的语义不符），边界还写着「同一 project_dir 同时只支持一个活动 visible 会话」（与多会话上限 3 矛盾）。

**建议**：README 需同步到 visible-only 多会话模型；hidden 代码移除列入后续计划（见第 7 节）。task-105 已指出文档滞后，本轮确认 README 滞后最严重。

### 6.4 【中】`--wait-visible-session` 默认无超时

如第 2.3、4.5 节所述，`--wait-timeout` 默认 0 = 无限等待。Claude 假死（心跳正常、不写 sidecar）时 subagent 无限阻塞，且 `RunningStalled` 预警不会让 wait 返回。

**建议**：(1) 文档显式标注「不带 timeout 危险」；(2) 增加「停滞超 N 秒即返回非 0」的感知能力，把 RunningStalled 从「只通知」升级为「可让 wait 退出」。

### 6.5 【中】registry 惰性清理，死会话短暂占槽

如第 3.2 节所述，手动关 visible 窗口后，死会话在下次 `_read_visible_sessions` 前仍占 3 槽之一，可能误触上限。`_CHILD_STARTUP_GRACE=20s` 内的 Starting 会话有保留期保护，但已死的心跳过期会话只在被读到时才清。

**建议**：在 `launch_visible_mode` 上限判定路径里强制再刷一次 registry（已部分这么做：reserve 失败后会 `_read_visible_sessions` 再读一次打印 active 列表，但判定本身用的是开头的 `sessions`），或加一个轻量后台 reaper。

### 6.6 【中】`WaitingUserInput` 不阻塞 followup，导致 followup 静默积压

如第 4.2 节所述，user input 卡住时主会话仍能排队 followup，worker 只在 `WaitingNextInstruction` 才消费，新 followup 会积压在 command_file。不丢指令，但易误判。

**建议**：把 `WaitingUserInput` 加入 `_VISIBLE_REUSE_BLOCKING_STATES`，或排队时显式提示「将在当前问题回答后执行」。

### 6.7 【低】测试名 `test_wait_for_worker_result_does_not_accept_candidate_sidecar` 误导

该测试（`test_visible_completion_sidecar.py:99-152`）名为「不接受 candidate sidecar」，但实际它同时写了 result_file 和 candidate sidecar，而 `_wait_for_worker_result` 优先读 result_file（`delegate.py:828-841`），所以 result_file 短路返回 0，candidate sidecar 分支根本没走到。该测试**并未验证 candidate sidecar 被拒绝**——而代码实际是接受 candidate sidecar 的（见第 1.3 节、第 8 节验证 5，以及 `test_wait_for_worker_result_accepts_candidate_sidecar_with_iso_written_at` 的正面验证）。

task-105 已指出该测试名误导，本轮确认仍存在。这不是功能 bug，但会误导维护者以为「candidate sidecar 不被接受」，进而重复「修完成感知」的无用功。

**建议**：把该测试改名为 `test_wait_for_worker_result_prefers_result_file_over_candidate_sidecar`，或拆成两个：一个验证 result_file 优先，一个明确验证 candidate sidecar **被**接受（后者已有 iso_written_at 用例，可合并）。

### 6.8 【低】followup 的 run_id 反推依赖命名约定

`_build_visible_followup_command` 用 `Path(completion_status_file).parent.name` 反推 run_id（`delegate.py:738`）。当前 `completion_status_file = _turn_status_file(run_dir, turn_index) = run_dir/turn-NNN.status.json`，parent.name = run_dir 名 = run_id，成立。但这是隐式耦合。

**建议**：把 run_id 显式传进 `_build_visible_followup_command`，而非从路径反推。

### 6.9 【低】handoff 文档 `next-session-handoff.md` 已滞后于代码

该文档仍把「完成感知链路断裂」列为「当前最重要的问题」，要求「先修主返回链路」。但代码里该问题已修复（candidate sidecar 被接受、startup 默认早返回）。task-105 已指出，本轮确认文档未更新。维护者若按该文档开局，会重复修已完成的工作。

**建议**：在 `next-session-handoff.md` 顶部加「已过时 / 见 v2 审计」标注，或合并结论后归档。

## 7. 建议新增的后续能力清单

按优先级：

1. **【P0】startup 模式 exit code 语义区分**：引入 `10 = 已启动待跟踪`（或类似），让自动化调用方能区分「完成」与「已启动」。同时增加 `--visible-wait until-review` 一体化模式：startup 启动后自动续接 `wait review`（带可配 timeout），一步拿到完成语义，内部靠 startup 早返回规避 124s，靠 wait 拿完成。
2. **【P0】`--mode` 默认改 `visible`**：与 visible-only 方向一致，并在 `--mode hidden` 时打印废弃提示。
3. **【P0】hidden mode 代码与 README 清理**：移除 `claude_worker.py` / `worker_manager.py` / hidden 分支；README 重写为 visible-only 多会话模型，补 startup/handoff/wait 三模型说明、exit code 语义、长任务跟踪姿势。
4. **【P1】`--wait-visible-session` 停滞感知**：增加 `--wait-stall-timeout`，RunningStalled 超时即返回非 0，让 subagent 能感知 Claude 假死。同时文档强制要求带 `--wait-timeout`。
5. **【P1】registry 主动清理**：上限判定前强制刷新一次死会话，或加轻量后台 reaper，避免死会话占槽误触上限。
6. **【P1】`WaitingUserInput` 复用策略**：加入阻塞集合或排队时显式提示，避免 followup 静默积压。
7. **【P2】通知带 session_id 与窗口激活**：multi-session-design.md 第 10 节已规划——通知里带 `session_id`，点击通知激活对应 wt 窗口。当前通知只带项目名，多会话时区分度不足。
8. **【P2】`--session-label` 自定义会话名**：当前只能用系统分配的 `visible-01/02/03`，design 文档建议后续允许 `test-worker`/`feature-worker` 等友好名。
9. **【P2】测试名修正**：重命名 `test_wait_for_worker_result_does_not_accept_candidate_sidecar`，消除「candidate sidecar 被拒绝」的误导。
10. **【P3】followup run_id 显式传递**：消除 `Path(...).parent.name` 反推的隐式耦合。
11. **【P3】文档同步与归档**：`next-session-handoff.md` 标注滞后或合并归档；接口文档 `skill-plugin-interface.md` 同步多会话语义。

## 8. 验证命令与观察结果

本轮执行了 5 条真实验证命令（任务要求至少 4 条），均为真实运行，非摘抄。

### 验证 1：核心模块字节码编译

```
python -m py_compile delegate.py visible_worker.py visible_protocol.py task_manager.py
```

**观察**：无输出，退出码 0（脚本里追加了 `PY_COMPILE_OK` 打印）。四个核心模块在 Python 3.12.7 下均可正常编译，无语法错误。

### 验证 2：delegate.py 帮助与参数面

```
python delegate.py --project . --help
```

**观察**：完整打印所有参数。确认：
- `--mode` 默认 `hidden`（与 visible-only 方向矛盾，见 6.2）；
- `--visible-wait` 可选 `startup/handoff`，默认 `startup`（见第 2 节）；
- `--wait-until` 可选 `review/approval/input/handoff/exit`，默认 `review`；
- `--wait-timeout` 默认 `0.0`（无超时，见 6.4）；
- `--session-id` / `--run-id` / `--list-visible-sessions` / `--wait-visible-session` / `--confirm-visible-complete` 均存在。

### 验证 3：列出当前项目活动 visible 会话

```
python delegate.py --project . --list-visible-sessions
```

**观察**：
```
[delegate] project : E:\AI流程\Agent Runtime
[delegate] active visible sessions: 1
------------------------------------------------------------
[delegate] session : visible-01
[delegate] state   : Running
[delegate] task_id : 106
[delegate] task    : E:\AI流程\Agent Runtime\.agent\tasks\task-106.md
[delegate] run_id  : 20260710-165147-22196
```
即本轮审计任务自身就运行在 `visible-01` 会话内（task 106，run_id 与本任务 sidecar 要求一致），registry 正确登记了一条活动会话，state 为 `Running`（心跳正常）。这同时验证了 registry 登记、`--list-visible-sessions` 输出格式、会话身份字段都工作正常。

### 验证 4：handoff 测试套件

```
python -m pytest tests/test_delegate_visible_handoff.py -q
```

**观察**：`26 passed in 0.61s`。覆盖 registry 隔离、run_dir 创建、多会话保留、原子预占、并发 upsert 安全、list/wait 命令、三种 handoff 状态早返回、sidecar review 命中、launch 复用/新建/上限拒绝等。全部通过。

### 验证 5：sidecar + 会话复用测试套件

```
python -m pytest tests/test_visible_completion_sidecar.py tests/test_visible_session_reuse.py -q
```

**观察**：`35 passed in 0.23s`。覆盖首轮/followup 提示含 sidecar 写入指令、candidate/完成 sidecar 校验、ISO written_at 解析、手动确认、worker 提升 candidate sidecar、三类停住态检测（含真实尾屏快照）、复用注入不污染、预警节流等。全部通过。

### 验证 6（补充）：candidate sidecar 接受性 + 等待模型常量复测

为坐实 task-105 的核心结论在当前代码仍成立，额外运行了一段内联验证：

```python
# 写一个 phase=candidate_completed 的 turn sidecar
delegate._sidecar_completion_ready(status)  # -> True
delegate._read_valid_active_turn_sidecar(status).get('phase')  # -> 'candidate_completed'
```

**观察**：
- `candidate_completed accepted by _sidecar_completion_ready : True`
- `returned phase : candidate_completed`
- `_CHILD_STARTUP_GRACE = 20.0s`、`_HEARTBEAT_STALE_TIMEOUT = 15.0s`、`_DEFAULT_MAX_VISIBLE_SESSIONS = 3`
- `_VISIBLE_HANDOFF_STATES = [WaitingNextInstruction, WaitingUserApproval, WaitingUserInput]`
- `_VISIBLE_STARTUP_TRANSIENT_STATES = [LaunchingClaude, Starting]`
- `_VISIBLE_REUSE_BLOCKING_STATES = [WaitingLogin, WaitingStartupConfirm, WaitingUserApproval]`
- handoff `_wait_for_worker_result` deadline 行：`deadline = time.monotonic() + 6 * 3600`（6h）

这确认：(1) candidate sidecar 确被接受，完成感知链路在当前代码仍工作；(2) 三模型的 deadline/常量与第 2 节描述一致。

## 9. 总结论

1. **visible-only 主链路功能层面已稳定**：多会话 registry、完成感知、三类停住态检测、长任务停滞预警、approval 阻塞复用、跨项目隔离均被代码与测试支撑，61 个相关测试全部通过。
2. **「完成感知断裂」不是当前问题**：candidate sidecar 被父进程接受，Claude 一写候选 sidecar 父进程即早返回。handoff 文档里「先修主返回链路」的要求已过时。
3. **124s 是外层约束，不是 delegate 内部约束**：delegate 内部 deadline 最短 20s（startup）、最长 6h（handoff）。startup 默认模式 ~1-2s 返回，启动路径不再被 124s 截断。124s 只在 handoff 模式或 `--no-new-tab` 同步模式或外层自带超时同步包裹时才会咬长任务。
4. **当前真正的风险是语义与文档，不是功能**：startup 模式 exit 0 过载为「已启动」、`--mode` 默认仍是 hidden、hidden 代码与 README 未清、wait 命令默认无超时、registry 惰性清理、误导性测试名。这些都不影响「能跑」，但会影响「自动化调用方正确理解结果」与「维护者不重复修已完成的工作」。
5. **后续优先级**：先做 P0（exit code 语义区分 / mode 默认 visible / hidden 与 README 清理），再做 P1（wait 停滞感知 / registry 主动清理 / user input 复用策略），体验类（通知带 session_id、自定义会话名）放 P2。

本文不要求立即落地以上建议，仅作为设计与后续任务的输入。本轮任务到此完成，停在当前会话等待验收。
