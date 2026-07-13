# Visible Mode 主线总文档（唯一入口）

日期：2026-07-10

> 用途：作为当前项目里 `visible mode` 主线的唯一入口文档。
>
> 如果后续继续推进，优先阅读本文，不再要求先通读旧的 plan / handoff / progress / interface 文档。

## 1. 当前方向

当前路线已经明确收敛为：

1. `hidden mode` 不再是主方向，后续按 `visible-only` 理解
2. 同一 `project_dir` 下支持多个 visible Claude 会话
3. 活动 visible 会话默认上限为 `3`
4. 不恢复自动退出 Claude
5. 不恢复自动关闭窗口
6. 不重做 visible 主链路，只在现有模型上继续稳固

当前最重要的设计调整是：

1. 启动命令与长期等待命令已经拆开
2. `delegate.py --mode visible` 默认只负责启动交接
3. `delegate.py --wait-visible-session` 才负责长期盯结果

## 2. 当前模型

### 2.1 三类职责

当前运行模型应理解为三类职责：

1. `start visible`
   - 对应 `python delegate.py --mode visible`
   - 默认等待策略是 `startup`
   - 只负责把 visible 会话稳定拉起并尽快交接

2. `wait visible`
   - 对应 `python delegate.py --wait-visible-session`
   - 默认 `--wait-until review`
   - 负责长期等待某个已存在 visible 会话达到目标状态

3. `followup visible`
   - 对同一项目再次调用 `--mode visible`
   - 不带 `--session-id` 时优先新建会话
   - 带 `--session-id` 时显式向指定会话追加 followup

这三者职责已经分离，不应再混用。

### 2.2 多会话模型

当前已完成并确认：

1. `delegate.py` 已支持 `--session-id`
2. 已从单锁文件切到“项目级 visible session registry”
3. 已支持 `--list-visible-sessions`
4. 同一项目下允许多个 visible 会话并存
5. 默认会话标识形如：
   - `visible-01`
   - `visible-02`
   - `visible-03`
6. 已加入 `session_id` 原子预占，避免并发抢同一编号
7. 达到活动上限后：
   - 新会话会被明确拒绝
   - 不会自动替用户猜测复用目标

### 2.3 长任务等待模型

当前 `wait-visible-session` 的语义已经收敛为：

1. `status_file.state` 是主状态源
2. `turn sidecar` 是完成证据
3. 只有当以下条件同时满足时，才视为真正完成：
   - `state == WaitingNextInstruction`
   - sidecar 校验通过

因此正确关系是：

1. `status_file` 决定“当前会话现在处于什么状态”
2. `sidecar` 决定“这轮完成摘要是否可信”
3. `review` 返回不能只靠 sidecar 候选信号抢跑

## 3. 当前已完成能力

### 3.1 核心能力

当前已完成：

1. visible 主链路从旧 PTY 架构中拆出
2. `visible_worker.py` 直接在真实 Windows Terminal 中运行 Claude
3. 首轮任务可自动注入
4. followup 可向现有 visible 会话追加
5. sidecar 协议已抽到 `visible_protocol.py`
6. 父进程已支持更严格的 sidecar 校验

### 3.2 可识别状态

当前已支持识别：

1. `WaitingUserApproval`
2. `WaitingUserInput`
3. `WaitingNextInstruction`

当前还包含：

1. approval / user input 提醒通知
2. running stalled 长时间停滞预警
3. 对底栏样式完成态的兼容识别

### 3.3 路径与隔离

当前已确认以下隔离已成立：

1. 任务文件路径已统一用绝对路径
2. `run_dir` 绑定到目标 `project_dir/.agent/runs/<run_id>`
3. `status_file` / `command_file` / `run_dir` / turn sidecar 已按会话隔离
4. 不同 `project_dir` 不会因相对路径串错

## 4. 当前接口与使用方式

### 4.1 启动 visible 会话

```powershell
python delegate.py --task <task-path-or-text> --project <project-dir> --mode visible
```

默认行为：

1. 若当前项目还有可用会话槽位，则新建 visible 会话
2. 打开新的 Windows Terminal 标签页
3. 启动 `visible_worker.py`
4. 自动注入首轮任务提示
5. 在会话稳定启动后尽快返回

### 4.2 等待某个 visible 会话

```powershell
python delegate.py --project <project-dir> --wait-visible-session --session-id visible-01 --wait-until review --wait-timeout 900
```

当前支持的目标状态：

1. `review`
2. `approval`
3. `input`
4. `handoff`
5. `exit`

### 4.3 列出当前活动会话

```powershell
python delegate.py --project <project-dir> --list-visible-sessions
```

### 4.4 显式向某个会话 followup

```powershell
python delegate.py --task <task-path-or-text> --project <project-dir> --mode visible --session-id visible-02
```

### 4.5 手动确认完成

```powershell
python delegate.py --project <project-dir> --confirm-visible-complete --session-id visible-01
```

## 5. sidecar 协议

每个 visible run 会在：

```text
.agent/runs/<run_id>/
```

下维护：

1. `meta.json`
2. `turn-001.status.json`
3. `turn-002.status.json`
4. 后续各轮 turn sidecar

当前 turn sidecar 最小语义应包含：

1. `run_id`
2. `task_id`
3. `task_path`
4. `turn_index`
5. `phase`
6. `waiting_for`
7. `summary`
8. `artifacts`
9. `written_at`

当前有效 phase：

1. `candidate_completed`
2. `completed_waiting_review`

父进程只接受满足以下条件的完成 sidecar：

1. `run_id` 匹配当前活动 run
2. `task_id` 匹配当前活动 task
3. `turn_index` 匹配当前活动 turn
4. `waiting_for == "review"`
5. `summary` 非空
6. `written_at` 合法

## 6. 已真实验证的事实

以下不是单测结论，而是已做过真实验证：

1. visible 会话能在真实 Windows Terminal 中直接启动 Claude
2. 首轮任务可自动注入
3. visible 窗口保持打开，不自动退出、不自动关窗
4. approval / input / waiting-review 可被正确识别
5. 同一项目下可并存 `visible-01` / `visible-02` / `visible-03`
6. 第 `4` 个 visible 会话会被上限规则拒绝
7. `--session-id` followup 能命中指定会话，不会串投
8. 长任务场景中：
   - 启动命令可快速返回
   - `wait-visible-session` 可持续等待数分钟直到最终完成
   - 中途进入 `WaitingUserApproval` 不会让默认 `review` 等待提前结束

## 7. 当前边界与不要做的事

当前明确不要做：

1. 不重做 visible 主链路
2. 不恢复自动退出 Claude
3. 不恢复自动关闭窗口
4. 不把 `startup` 当成最终完成
5. 不把 `handoff` 当成长期等待结果
6. 不让 sidecar 单独决定 `review` 完成

当前也不建议在这一阶段优先做：

1. 更复杂的自动调度
2. 自动恢复会话
3. 自动批准 / 自动接管
4. 大规模重构 session manager
5. hidden mode 的彻底移除与大清理

## 8. 当前优先级

原路线图里曾建议先补体验层能力，例如：

1. `focus-visible-session`
2. `watch-visible-session`
3. 更清晰的 wait/watch 进展输出

但结合当前实际协作判断，**现阶段更重要的是稳定性与长任务监听，而不是体验增强。**

因此当前优先级建议调整为：

### 第一优先级

1. 稳固 `wait-visible-session` 的长任务监听语义
2. 继续做多会话 + 长任务 + 长等待真实回归
3. 确认：
   - `status_file` 为主、`sidecar` 为辅的模型不回退
   - `review` 不会被 candidate sidecar 抢跑
   - 多会话下不会串状态、串 sidecar、串 run

### 第二优先级

1. 不同 `project_dir` 并行验证
2. subagent 长期等待结果验证
3. 继续压测 approval / input / review 三类状态切换

### 第三优先级

在稳定性得到确认后，再考虑：

1. `watch-visible-session`
2. `focus-visible-session`
3. 通知中带 `session_id` / `run_id`
4. wait/watch 进展输出优化

## 9. 核心代码与测试

当前主线核心文件：

1. `delegate.py`
2. `visible_worker.py`
3. `visible_protocol.py`
4. `task_manager.py`

当前关键测试：

1. `tests/test_visible_completion_sidecar.py`
2. `tests/test_visible_session_reuse.py`
3. `tests/test_delegate_visible_handoff.py`

## 10. 推荐新会话开场提示

后续新会话可以直接用下面这段：

```md
请先阅读：

- docs/2026-07-10-visible-mode-master.md

当前方向：

- hidden mode 不再是主方向
- visible-only
- 同项目支持多个 visible Claude 会话
- 活动会话默认上限 3
- 不恢复自动退出 Claude
- 不恢复自动关闭窗口
- 不重做 visible 主链路

当前已经确认：

- `delegate.py --mode visible` 默认走 startup，只负责启动交接
- `delegate.py --wait-visible-session` 默认盯到 review
- `status_file.state` 是主状态源
- `turn sidecar` 是完成证据
- review 完成必须同时满足：
  - `state == WaitingNextInstruction`
  - sidecar 校验通过
- 长任务真实压测已经通过，approval 中断不会让默认 review 等待提前结束

这次请优先做：

1. 稳定性验证
2. 多会话 + 长任务 + 长等待真实回归
3. 继续稳固 `wait-visible-session`

暂时不要优先做体验增强功能。
```

## 11. 本文档与旧文档关系

如果本文存在，与下列旧文档相比，应以本文为准：

1. `2026-07-09-visible-mode-direct-claude-plan.md`
2. `2026-07-09-visible-mode-next-phase-plan.md`
3. `2026-07-09-visible-mode-skill-plugin-interface.md`
4. `2026-07-10-visible-mode-current-progress.md`
5. `2026-07-10-visible-mode-next-session-handoff.md`
6. `2026-07-10-visible-mode-next-steps-roadmap.md`

旧文档可以保留作历史记录，也可以在确认无额外独有信息后删除。
