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
3. `review` completion must be based on a valid current-turn sidecar whose
   `phase == completed_waiting_review`. The worker promotes a candidate only
   after it has observed Claude waiting for the next instruction; later tail
   refreshes must not invalidate that completed turn.
4. `approval` and `input` are intermediate states, not final completion.
5. When the user explicitly says Claude has completed or reported completion,
   resolve the session's `run_id` and read its latest
   `.agent/runs/<run_id>/turn-*.status.json` before treating a session-level
   `Running` state as contradictory. A sidecar with
   `phase == candidate_completed` and `waiting_for == review` is sufficient to
   begin read-only acceptance; report that the runtime has not yet closed the
   session, but do not ask the user to make Claude stop again.

## Visible Startup Policy

For each **new** visible session, rely on the bundled runtime's defaults:

1. Do not modify `.claude.json` to pre-trust a project.
2. Never accept Claude workspace trust on the user's behalf. The user must manually trust a project once.
3. For every project, inject only after both conditions hold: Claude has been running for at least 8 seconds, and a normal input box is detected. A fixed delay alone or input detection alone is insufficient.
4. Treat the workspace trust record only as a hint for user messaging. Never inject into a trust screen; wait for the user to finish trust and for the normal input box to become stable.
5. Startup success requires the runtime status to contain `prompt_injected_at`; opening a Claude window or seeing `state: Running` alone is not sufficient.
6. If startup reports `PromptNotInjected` after the 20-second startup window, tell the user: the project may not be trusted; close that Claude window, run `claude` manually in the project directory, complete workspace trust, close it, and retry delegation.
7. Do not use the absence of `turn-*.status.json` to diagnose startup injection. That sidecar is written when a Claude turn completes, so it may remain absent during a valid long-running task.
8. Do not add a manual startup delay or a second injection loop around the runtime.

## Effort Policy

For each **new** visible session, let the runtime choose a concrete Claude effort level from the task text. Do not use Claude effort `auto` and do not select `max` automatically.

- Use `low` for documentation, spelling, formatting, or clearly mechanical changes.
- Use `medium` for ordinary implementation work; this is the default.
- Use `high` for cross-module work, diagnosis, performance work, or broad verification.
- Use `xhigh` for architecture, migrations, authentication/permissions/security, financial logic, or concurrency.

Pass `--claude-effort low|medium|high|xhigh|max` only when the user explicitly requires a level. The explicit value overrides the runtime's determination; `max` is therefore opt-in only. Do not change the effort of an existing visible session when sending a followup.

## Recommended Workflow

1. Convert the user's request into a concrete task payload.
   - If a task file already exists, use it.
   - If not, write or derive a clear task text first.
2. Try `start visible` immediately.
3. Capture and report:
   - `session_id`
   - `run_id`
   - task file path if shown
4. For a long-running task, estimate the full path to an auditable result: initial code reading and dependency discovery, implementation, validation, and normal tool delays. Use that estimate (or the duration the user specifies) to set a finite wait window with deliberate slack, tell the user that window, and start one `wait visible` with `--wait-timeout`. Unless the user specifies otherwise, use at least 1.5 times the full-path estimate and round up. This is a waiting budget, not a promise that Claude will finish at that time.
5. If the visible session stops for approval or user input, tell the user exactly which session is waiting.
6. If `wait visible` reaches its timeout while the session is still running, stop waiting. Do not start another wait loop and do not try to ask Claude for a progress update: this runtime cannot inject a question into a running Claude turn. Tell the user that the visible session continues and to notify Codex after the local completion notification appears.
7. When `wait visible` returns at `review`, summarize the result and continue acceptance in the main session. If the user reports completion after a wait timeout, inspect the matching current-turn sidecar first: begin acceptance for `candidate_completed` plus `waiting_for: review`; defer only for an in-progress, input, or approval state.
8. If acceptance fails, use `followup visible` against the same `session_id`.

## Timeout Policy

Use a finite `--wait-timeout` for long-running visible sessions. Base the
timebox on the full path to an auditable result: initial code reading and
dependency discovery, implementation, validation, and normal tool delays. Add
slack rather than setting it equal to the estimate (at least 1.5 times the
full-path estimate unless the user says otherwise), state it before waiting,
and treat timeout as "still running", not as a request for another status check
or a failure. A session that reaches `review` before the timebox ends returns
early.

- Do not repeatedly poll after timeout.
- Do not send a followup asking for progress; followups are only injected after
  Claude is ready for its next instruction.
- Keep the visible Claude session running. It will show the local completion
  notification when it reaches a handoff state.
- Resume only when the user asks to check or accept the completed session, using
  the original `session_id` / `run_id`.

Use this user-facing handoff after timeout:

```text
Claude has not reached review within the <timebox> wait window, but the visible
session is still running. I have stopped waiting and will not query it further.
When the local completion notification appears, tell me to check or accept
<session_id>.
```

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
3. The registered task must be self-contained. Do not delegate a wrapper that only tells Claude to read another task, conversation export, or context file.

### Bounded Context Capsule

Before delegation, transfer the main session's confirmed understanding into the task itself. Keep it short and current; do not maintain a separate long-lived project context.

Use this structure when the task is more than a trivial one-line edit:

```markdown
## Current objective

State the exact result Claude must produce.

## Confirmed current state

- Include only facts the main session has already verified.
- Name the failing behavior, relevant symbols, and fresh baseline results.

## Approved decisions and constraints

- Record user-approved behavior and non-negotiable safety or compatibility rules.
- State important exclusions so Claude does not redesign settled decisions.

## Prioritized reading scope

- `path/to/file.py`: `target_symbol`
- `tests/test_file.py`: directly relevant tests

## Default out-of-scope reading

- List large or unrelated modules that do not need to be re-read.

## Expansion rule

Start with the prioritized scope. Read direct callers, imports, or tests only when a concrete dependency, compiler error, or test failure requires it. Record why the scope expanded and which extra files were read or changed.

## Acceptance checks

- Give exact commands and expected behavior.
```

Task preparation rules:

1. Prefer confirmed facts, file paths, symbols, error output, and acceptance points over narrative history.
2. Do not paste the full Codex conversation or broad project documentation into the task.
3. Do not ask Claude to rediscover facts the main session has already established.
4. Give a prioritized reading boundary, not an absolute prohibition. Claude may expand only with concrete evidence and must report the reason.
5. For an acceptance followup, include the failed acceptance evidence and affected scope directly in the new task. Do not create a path-only indirection such as “read task-020.md”.
6. If the main session has not inspected enough code to name a safe boundary, do one small targeted inspection first; do not replace it with a repository-wide scan.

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
- Prefer visible-runtime commands for normal session tracking. When the user explicitly reports completion, inspect the matching current-turn sidecar as the authoritative task-turn handoff evidence; distinguish its phase from the runtime's session-level state in the response.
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
