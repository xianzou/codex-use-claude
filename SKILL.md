---
name: "use-claude"
description: "Use when the user says to use Claude to execute a project task. This skill defaults to execute-first behavior: turn the request into a concrete task payload, try delegation immediately, and only diagnose if execution fails."
---

# Use Claude

Use this skill when the user wants to hand real project work to Claude in a separate visible session and prefers a fast execute-first workflow.

## Trigger

Use this skill for:

- Cases where the user says things like:
  - "使用 claude 执行"
  - "用 claude 跑一下"
  - "交给 claude 做"
  - "让 claude 执行这个任务"
- Long-running coding tasks that may exceed normal synchronous waiting time.
- Tasks that may pause on approval or user input.
- Work that benefits from a visible Claude window the user can inspect or intervene in.
- Multi-step implementation where the main session should dispatch, wait, then resume acceptance.

Do not use this skill for:

- Pure discussion about Claude as a product, model, or concept.
- Tiny edits that are faster to do directly.
- Cases where the user explicitly wants all work kept in the current session.

## Personal Trigger Rule

For personal use, the trigger can be simple:

1. If the user is asking to have Claude execute real project work, use this skill.
2. The user does not need to pre-create a task document.
3. This skill is allowed to first turn the request into task text, then call the runtime.
4. Do not front-load environment inspection unless there is already a known setup problem.

In short:

- "使用 claude 执行" should usually trigger this skill.
- First execute, then diagnose only if something fails.

## Bundled Runtime

This skill now carries its own local runtime copy under:

```text
C:\Users\Administrator\.codex\skills\use-claude\runtime\
```

Key entrypoint:

```text
C:\Users\Administrator\.codex\skills\use-claude\runtime\delegate.py
```

Supporting materials kept with the skill:

- `README.md`
- `docs/`
- `tests/`

When dispatching work from any target repository, call the bundled runtime by
absolute path and pass the target repository through `--project`.

## Core Model

Treat the runtime as four separate actions:

1. `start visible`
   - Start or target a visible Claude session.
   - Typical command:

```powershell
python "C:\Users\Administrator\.codex\skills\use-claude\runtime\delegate.py" --task "<task-path-or-text>" --project "<project-dir>" --mode visible
```

2. `wait visible`
   - Long-wait on an existing visible session.
   - Typical command:

```powershell
python "C:\Users\Administrator\.codex\skills\use-claude\runtime\delegate.py" --project "<project-dir>" --wait-visible-session --session-id "<session-id>" --wait-until review --wait-timeout 1800
```

3. `followup visible`
   - Append a followup to a specific visible session.
   - Typical command:

```powershell
python "C:\Users\Administrator\.codex\skills\use-claude\runtime\delegate.py" --task "<task-path-or-text>" --project "<project-dir>" --mode visible --session-id "<session-id>"
```

4. `list visible`
   - Inspect active visible sessions.
   - Typical command:

```powershell
python "C:\Users\Administrator\.codex\skills\use-claude\runtime\delegate.py" --project "<project-dir>" --list-visible-sessions
```

## Required Understanding

Before using this runtime, keep these rules straight:

1. The bundled `runtime/delegate.py --mode visible` is for startup handoff, not final completion.
2. The bundled `runtime/delegate.py --wait-visible-session` is the long-task waiting entrypoint.
3. `review` completion must be based on:
   - `status_file.state == WaitingNextInstruction`
   - and valid turn sidecar evidence
4. `approval` and `input` are intermediate states, not final completion.

## Recommended Workflow

1. Convert the user's request into a concrete task payload.
   - If a task file already exists, use it.
   - If not, write or derive a clear task text first.
2. Try `start visible` immediately.
3. Capture and report:
   - `session_id`
   - `run_id`
   - task file path if shown
4. If the task is expected to run longer, immediately switch to `wait visible`.
5. If the visible session stops for approval or user input, tell the user exactly which session is waiting.
6. When `wait visible` returns at `review`, summarize the result and continue acceptance in the main session.
7. If acceptance fails, use `followup visible` against the same `session_id`.

## Execute-First Rule

This is a personal fast-path skill.

Default behavior should be:

1. Do not start with repository-wide scanning.
2. Do not start with broad environment validation.
3. Do not spend time proving the runtime exists if the normal entrypoint can simply be tried.
4. Turn the request into a task and attempt delegation first.
5. Only enter diagnosis mode if execution fails.

Examples of diagnosis triggers:

1. `C:\Users\Administrator\.codex\skills\use-claude\runtime\delegate.py` cannot be found
2. Claude CLI cannot be launched
3. visible session startup fails
4. wait command returns an error or timeout inconsistent with expectations

## Task Preparation Rule

The user does not need to prepare a task document ahead of time.

This skill may use either of these inputs:

1. Existing task file
   - Example: `.agent/tasks/task-201.md`
2. Fresh task text
   - Example: "修复 wait-visible-session 在多会话下的 sidecar 抢跑问题"

The important rule is:

1. Before calling Claude, the request must be turned into a concrete executable task.
2. That task may be supplied as a path or as text passed to `--task`.

## Session Selection Rules

- If there is exactly one visible session and the user refers to "the current visible session", you may use it.
- If there are multiple active visible sessions, require or determine a concrete `session_id` or `run_id` before waiting or followup.
- Prefer explicit `--session-id` when sending followup.

## Output Expectations

When you use this runtime, always report back these fields when available:

1. `session_id`
2. `run_id`
3. current wait target
4. final state
5. summary or sidecar-derived result

## Safety and Scope

- Do not start Claude with a vague, underspecified task if the request still needs basic clarification.
- Do not assume startup success means task completion.
- Do not claim `review` completion without the runtime's wait result.
- Do not invent `session_id` values; read them from actual command output or session listing.
- Prefer visible-runtime commands over ad-hoc filesystem inspection when asking "is this session done yet?"
- When in doubt, prefer one direct execution attempt over multiple exploratory setup commands.

## Example Patterns

### Start then wait

```powershell
python "C:\Users\Administrator\.codex\skills\use-claude\runtime\delegate.py" --task ".agent/tasks/task-201.md" --project "E:\demo\project" --mode visible
python "C:\Users\Administrator\.codex\skills\use-claude\runtime\delegate.py" --project "E:\demo\project" --wait-visible-session --session-id "visible-01" --wait-until review --wait-timeout 1800
```

### Followup after acceptance failure

```powershell
python "C:\Users\Administrator\.codex\skills\use-claude\runtime\delegate.py" --task "修复验收发现的 sidecar 收口问题" --project "E:\demo\project" --mode visible --session-id "visible-01"
```

### Inspect active sessions

```powershell
python "C:\Users\Administrator\.codex\skills\use-claude\runtime\delegate.py" --project "E:\demo\project" --list-visible-sessions
```

## Completion Standard

Using this skill successfully means:

1. The user's request was first turned into a concrete task.
2. The visible session was started or targeted correctly.
3. The main session did not confuse startup handoff with final completion.
4. Long-task waiting used `wait-visible-session`.
5. The user received the concrete `session_id` / `run_id` and final state needed for next action.
6. Extra diagnostics were only performed when execution actually failed.
