# Visible Mode 多会话设计（2026-07-10）

> 用途：作为 `visible mode` 下一阶段的正式设计入口。本文档覆盖 `hidden mode` 移除、`visible-only` 多会话运行模型、单项目多开、会话数量上限、通知与窗口激活，以及基于现有实现的迁移方向。

## 1. 设计结论

当前方向正式调整为：

1. 移除 `hidden mode`
2. `visible mode` 成为唯一运行模式
3. 同一 `project_dir` 允许多个独立的 visible Claude 会话
4. 活动 visible 会话设置硬上限，默认最多 `3` 个
5. 会话复用从“按项目隐式复用”改为“按会话显式 followup”

这意味着当前 runtime 的核心模型将从：

```text
project_dir -> 1 个活动 visible 会话
```

升级为：

```text
project_dir -> N 个 visible 会话（N <= 3）
```

其中每个会话都必须有独立的 `session_id`。

---

## 2. 背景与动机

之前的实现已经验证：

1. `visible mode` 主链路可用
2. approval / waiting-review / waiting-user-input 状态可检测
3. 同会话 followup 可工作
4. 会话复用链路已跑通

但之前的设计假设是：

1. 同一项目默认只保留一个活动 visible 会话
2. 后续调用优先复用该会话
3. `hidden mode` 作为并发或自动化补充路径

这个假设不再成立。

新的真实需求是：

1. `hidden mode` 在实际使用中问题较多，可以直接移除
2. 单项目下也需要支持多个 visible Claude 窗口并行工作
3. 用户希望直接看到自己开启了几个 Claude Code 窗口
4. 日常典型场景通常是：
   - `1` 个会话：普通开发
   - `2` 个会话：一个开发、一个写单元测试
   - `3` 个会话：新项目开发或复杂并行任务

因此，新的系统目标不是“单会话复用”，而是“受控的多会话 visible runtime”。

---

## 3. 产品边界

### 3.1 明确保留

1. Claude 直接运行在真实 Windows Terminal 中
2. approval 界面清晰可读
3. 首轮任务自动注入
4. 会话内 followup
5. `WaitingReview` / `WaitingUserApproval` / `WaitingUserInput` 状态检测
6. 系统通知

### 3.2 明确调整

1. 移除 `hidden mode`
2. 不再把 `project_dir` 作为 visible 单实例锁
3. 同项目允许多开 visible Claude 会话
4. followup 必须能精确投递到指定会话

### 3.3 明确限制

1. 同时活动 visible 会话总数默认上限为 `3`
2. 若需要，可将配置允许范围限制在 `1-3`
3. 第一阶段不追求无限会话管理能力
4. 第一阶段不追求复杂自动调度或自动仲裁

这个限制不是技术硬限制，而是产品边界，用来控制人工管理成本。

---

## 4. 核心运行模型

新的可见运行时应采用三层模型：

```text
project_dir
  -> session_id
      -> turn_index
```

含义：

1. `project_dir`
   用于项目归组，不再承担“单活动 visible 会话”的限制语义。

2. `session_id`
   用于标识一个独立的 visible Claude 窗口。
   同一个项目下可以有多个 `session_id` 并存。

3. `turn_index`
   用于区分同一个会话中的首轮执行、followup、返修轮次。

### 4.1 为什么必须引入 `session_id`

如果没有独立 `session_id`，以下能力都会不可靠：

1. followup 注入目标定位
2. approval 通知归属
3. `WaitingReview` 收口归属
4. sidecar 文件匹配
5. 手动确认命令
6. 窗口激活

因此，多会话方案中，`session_id` 是必须项，不是可选项。

---

## 5. 两类真实场景的统一语义

## 5.1 单项目内，多 subagent 并行开发

示例：

1. 项目 A 开 2 个 visible 会话
2. 会话 A1 负责功能开发
3. 会话 A2 负责单元测试
4. 如有必要，再开会话 A3 负责额外模块或专项任务

在该场景下，系统应允许：

1. 相同 `project_dir` 下存在多个活动 `session_id`
2. 每个会话独立维护状态、注入、通知与 sidecar
3. 后续 followup 指向明确的目标会话

系统不应再默认：

1. 同项目只能有一个 visible 会话
2. 同项目再次调用时自动猜测“复用哪个会话”

## 5.2 多项目并行开发

示例：

1. 项目 A 有会话 A1、A2
2. 项目 B 有会话 B1
3. 项目 C 有会话 C1

在该场景下，系统应保证：

1. 不同 `project_dir` 之间天然隔离
2. 每个项目可各自拥有多个 visible 会话
3. 通知、状态文件、手动确认、followup 不得跨项目串扰

因此，统一后的最终语义是：

1. 按 `project_dir` 做项目级隔离
2. 按 `session_id` 做会话级隔离
3. 按 `turn_index` 做轮次级跟踪

---

## 6. 会话数量限制

### 6.1 默认上限

推荐默认值：

```text
max_visible_sessions = 3
```

理由：

1. 日常开发通常 `1` 个会话足够
2. 常见并行开发场景通常 `2` 个会话即可覆盖
3. 新项目或复杂任务时，`3` 个会话可以接受
4. 超过 `3` 个后，人工盯窗口和通知的成本会明显上升

### 6.2 上限触发后的行为

达到上限后，再尝试新建 visible 会话时，runtime 应：

1. 明确拒绝新建
2. 提示用户当前活动会话列表
3. 提示用户选择：
   - 继续向某个既有会话 followup
   - 先关闭或完成某个旧会话

不建议在达到上限时自动替用户选择复用目标。

### 6.3 配置边界

第一阶段建议允许：

```text
1 <= max_visible_sessions <= 3
```

后续如有明确需求，再评估是否扩到 `4`。

---

## 7. 会话身份与展示

每个 visible 会话至少应具备以下标识信息：

1. `session_id`
2. `project_dir`
3. `run_id`
4. `task_id`
5. `turn_index`
6. `created_at`
7. `last_state`
8. `task_label` 或可读摘要

建议再补一个更友好的展示名，例如：

```text
visible-01
visible-02
visible-03
```

或：

```text
test-worker
feature-worker
review-worker
```

第一阶段可以先用系统分配名，后续再考虑允许调用方传入 `session_label`。

---

## 8. 文件与状态隔离要求

在多会话模型下，以下对象都必须按 `session_id` 隔离：

1. `run_dir`
2. `status_file`
3. `result_file`
4. `command_file`
5. `turn sidecar`
6. 通知上下文
7. 当前窗口定位信息

当前如果仍存在类似：

```text
project_dir -> visible_lock
```

这样的单实例映射，就需要调整为：

```text
project_dir -> session registry
session_id -> session runtime state
```

也就是说，项目级不再只有一个 lock，而是应维护一个“该项目下活动 visible 会话集合”。

---

## 9. followup 语义调整

这是本次设计最重要的变化之一。

旧语义大致为：

1. 同项目再次调用
2. 自动寻找当前 visible 会话
3. 能复用则复用，不能复用则拒绝

新语义应改为：

1. 显式新建一个新的 visible 会话
2. 或显式向指定 `session_id` 发送 followup

换句话说，未来需要把以下两种操作区分清楚：

1. `start new session`
2. `followup existing session`

在单项目允许多会话后，不应再默认依靠“按项目猜测复用目标”。

---

## 10. 通知与窗口激活

## 10.1 通知目标

在多会话场景下，通知必须能回答两个问题：

1. 是哪个会话在提醒
2. 发生了什么状态变化

因此通知内容至少应包含：

1. `session_id` 或友好名称
2. 当前状态
3. 简短任务标识

例如：

```text
Claude 已完成，等待验收
会话：visible-02
任务：unit-test followup
```

### 10.1.1 当前已实现的通知 / 预警语义

当前实现已稳定支持以下几类通知：

1. `WaitingUserApproval`
   - 含义：Claude 停下来等待用户做授权选择
   - 典型界面：`1. Yes / 2. No / 3. ...`
   - 当前会触发右下角通知
   - 当前会额外播放系统提示音
2. `WaitingUserInput`
   - 含义：Claude 停下来等待用户补充信息、回答问题或继续自由输入
   - 既包括选项式问题，也包括开放式自然语言反问
   - 当前会触发右下角通知
3. `WaitingNextInstruction`
   - 含义：Claude 已完成当前轮次，停在会话中等待主会话验收或后续 followup
   - 不应与“等待用户介入”混淆
4. 长时间停止预警
   - `Running` 长时间无明显变化：`Claude 可能已停滞`
   - `WaitingUserApproval` 持续过久：`Claude 仍在等待批准`
   - `WaitingUserInput` 持续过久：`Claude 仍在等待回复`

## 10.2 点击通知激活对应窗口

这是值得明确支持的增强能力。

目标：

1. 用户点击右下角通知
2. 对应的 Claude Windows Terminal 窗口被置前
3. 用户无需自己手工翻找是哪一个窗口

### 第一阶段建议

先按下面顺序推进：

1. 记录每个 `session_id` 对应的窗口定位信息
2. 通知中带上该会话标识
3. 实现点击通知后激活对应窗口

若通知点击回调实现成本较高，也可接受短期过渡方案：

1. 先支持命令行快速 `focus session`
2. 再补通知点击激活

但从体验角度，点击通知激活窗口值得列为正式目标。

## 10.3 当前推荐的状态边界

在多会话模式下，“Claude 停下来”等待人工介入的状态建议明确收敛为两类：

1. `WaitingUserApproval`
   - 只负责“等你选授权”
   - 例如：
     - `Do you want to proceed?`
     - `Do you want to create ... ?`
     - `Read file`
     - `Create file`
     - 带 `1 / 2 / 3` 的 approval 菜单
2. `WaitingUserInput`
   - 只负责“等你回答问题 / 补充输入”
   - 例如：
     - `请问这次你希望我修改哪个文件？`
     - `请提供要优先处理的入口路径`
     - `Which file should I update first?`
     - `What would you like me to do next?`

而 `WaitingNextInstruction` 应只保留给：

1. 当前轮次已完成
2. Claude 已停在当前会话
3. 主会话可以继续验收或向该 `session_id` 追加 followup

也就是说，`WaitingNextInstruction` 不属于“Claude 卡住等你处理”的停住态。

---

## 11. hidden mode 移除原则

本轮方向已经明确：

1. `hidden mode` 不再作为并发补充方案
2. `hidden mode` 不再作为 fallback 路径
3. 后续设计默认基于 `visible-only`

### 11.1 为什么可以移除

根据当前使用反馈：

1. `hidden mode` 存在实际权限问题
2. `hidden mode` 在真实使用中的稳定性与收益不成正比
3. 当前主价值已经集中到 `visible mode`

### 11.2 移除策略

建议采用两步：

1. 先在文档与运行入口层面废弃 `hidden mode`
2. 再清理实现代码、配置项与测试遗留

避免一边继续演进 visible-only 架构，一边还被 hidden 兼容逻辑拖住。

---

## 12. 推荐接口方向

在不一次性设计过重命令体系的前提下，建议至少支持以下能力：

1. 新建 visible 会话
2. 列出当前活动 visible 会话
3. 向指定会话发送 followup
4. 读取指定会话状态
5. 手动确认指定会话完成
6. 聚焦指定会话窗口

这几个能力足够支撑：

1. 单项目多会话
2. 多项目并行
3. subagent 精确跟进
4. 用户手工接管

---

## 13. 基于当前实现的迁移方向

当前实现的有价值部分不需要推翻：

1. visible 主链路
2. 真实终端直连 Claude
3. 首轮自动注入
4. `WaitingReview` / `WaitingUserApproval` / `WaitingUserInput` 状态检测
5. sidecar 协议与结构化摘要
6. 同会话 followup 注入能力

真正需要升级的是“会话模型”：

1. 从项目级单实例改为项目级会话集合
2. 从隐式复用改为显式会话 followup
3. 从单窗口通知改为会话感知通知
4. 从单会话确认改为指定会话确认

也就是说，接下来是“在现有 visible 能力之上升级 session manager”，不是回头重做 Claude 启动链路。

---

## 14. 推荐实施顺序

建议按以下顺序推进：

1. 文档层正式废弃 `hidden mode`
2. 设计并落地 `session_id` 与会话注册表
3. 将当前 `project_dir -> 1 visible` 语义替换为 `project_dir -> N sessions`
4. 改造 followup 为显式指定会话
5. 改造通知，使其带会话标识
6. 实现会话窗口聚焦能力
7. 最后再清理 hidden 相关代码与测试

原因：

1. 多会话能力的核心是身份模型，不是 UI
2. 没有 `session_id`，followup、通知、确认都会串
3. hidden 清理应放在设计边界稳定之后统一处理

---

## 15. 给新会话的执行约束

如果在新会话中继续推进，请遵守：

1. 不要再把 `hidden mode` 当成保留路径
2. 不要再假设“同项目只允许一个 visible 会话”
3. 不要恢复自动退出 Claude
4. 不要恢复自动关闭窗口
5. 先实现多会话身份模型，再做更多交互细节

推荐开场指令：

```text
请先阅读：
1. docs/2026-07-09-visible-mode-direct-claude-plan.md
2. docs/2026-07-09-visible-mode-next-phase-plan.md
3. docs/2026-07-10-visible-mode-current-progress.md
4. docs/2026-07-10-visible-mode-multi-session-design.md

当前方向已经调整为：
- hidden mode 可以移除
- visible mode 成为唯一运行模式
- 同项目允许多个 visible Claude 会话
- 活动 visible 会话默认上限为 3

请先从 session_id、多会话注册表、显式 followup 目标设计开始，不要回头重做 visible 主链路。
```

---

## 16. 最终判断

这次调整不是小修补，而是一次明确的产品边界重设：

1. 从 `hidden + visible` 双轨转向 `visible-only`
2. 从“单项目单 visible 复用”转向“受控的多会话 visible runtime”
3. 从“按项目猜测复用”转向“按会话显式管理”

在限制活动会话上限为 `3` 的前提下，这条路线的复杂度是可控的，而且更贴近真实开发使用方式。
