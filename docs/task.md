# 开发任务

实现 Windows Agent Runtime MVP。

## 技术栈

Python 3.12

## 功能

1. 接收 task.md

2. 创建新的 Windows Terminal Tab

3. 在新Terminal中启动 PowerShell 7

4. 自动进入指定项目目录

5. 自动启动 Claude Code

6. 自动向 Claude 注入：

请阅读 task.md 后开始工作

7. 用户必须能够看到完整的 Claude Code 执行过程

8. 不允许使用键盘模拟方案

9. 优先使用 ConPTY / pywinpty

## 输出

生成：

worker_manager.py

claude_worker.py

task_manager.py

delegate.py

并提供完整运行示例。