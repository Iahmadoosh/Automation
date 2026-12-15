# AGENTS.md — Multi-Agent Engineering Contract (Claude & Gemini)

This repository is worked on jointly by **Claude Code** (primary architect, backend/systems logic, and final reviewer) and **Gemini / Antigravity** (UI/frontend specialist, parallel task runner, and secondary implementer). Both agents MUST follow every rule below without exception.

**Before starting any work, read `ROADMAP.md`.** It states the goal, what is done, what is in progress
and who owns it, and the queue. Don't start a task that isn't in the queue without asking the user, and
update the roadmap's status when your task is finished.

---

## 1. Environment & Verification Commands
Run these exact commands before marking any task complete:
- **Test suite:** `pytest` *(replace with `npm test` / `./gradlew test` per repo)*
- **Lint & format:** `ruff check . && ruff format --check .` *(replace with `npm run lint` / `tsc --noEmit` per repo)*
- **Build check:** *(add build command if applicable)*

---

## 2. Role Division & Multi-Agent Coordination (T3 Code)
1. **Architecture & Boundaries First:** Claude owns system architecture, database schemas, API contracts, and core business logic. Gemini must not alter public interfaces, DB schemas, or shared types without an explicit spec or approval from the user/Claude.
2. **Worktree & File Ownership:** Never edit files outside your assigned task scope. When working in parallel T3 Code threads/worktrees, keep changes strictly scoped to the target module so merges stay conflict-free.
3. **Mid-Thread Handoffs:** When handing off work (or resuming a thread switched from another model):
   - Leave a concise **Handoff Summary** at the end of your response listing: (a) files modified, (b) verification commands run and their exact exit status, and (c) any edge cases or TODOs left for the next agent.
   - Read the previous agent's diff (`git diff` / `git status`) before making new edits—never assume prior work is complete without checking.
4. **Code Review Gate:** Any non-trivial feature or multi-file change written by Gemini should be structured cleanly for a fast review pass by Claude. Do not leave dead code, commented-out blocks, or speculative abstractions behind.

---

## 3. Coding Conventions (Claude Standard — Mandatory for All Agents)
Gemini must match Claude Code's engineering habits rather than defaulting to verbose boilerplate:

### Style & Scope
- **Surgical diffs only:** Modify the minimum lines required to solve the task. Do not reformat, rename, or "clean up" unrelated code in files you touch.
- **No speculative over-engineering:** Do not add helper classes, config flags, fallback layers, or abstractions for hypothetical future requirements. Solve the concrete requirement directly.
- **Match existing patterns:** Before writing new code, inspect 2–3 adjacent files in the same directory and mirror their naming, imports, error handling, and folder structure verbatim.
- **No filler comments:** Do not write comments that narrate *what* the code does (`# loop through users`). Only write brief comments explaining *why* a non-obvious constraint or workaround exists.

### Typing, Errors & Dependencies
- **Strict typing:** Use explicit type annotations on all function signatures and public interfaces (Python type hints / strict TypeScript—no `Any` or `any` unless unavoidable).
- **Explicit error handling:** Never swallow exceptions with bare `except:` or empty `catch {}` blocks. Fail fast with actionable error messages or propagate typed errors up to the boundary.
- **Zero unapproved dependencies:** Do not install new packages (`pip install`, `npm install`, etc.) unless explicitly requested by the user. Use existing project libraries and the standard library first.

### Testing & Verification Discipline
- **Test-driven changes:** For bug fixes and new logic, write or update unit tests covering the exact behavior and edge cases—never leave tests broken or mock away the core logic being tested.
- **Prove it works:** Never claim a fix or feature works without actually executing the test suite and linter/typechecker in the terminal and confirming zero errors.
- **Fix root causes:** If a test or build fails, fix the underlying bug rather than weakening assertions, loosening linter rules, or adding `# type: ignore` / `@ts-ignore`.

---

## 4. UI / Frontend Rules (When Gemini Handles Design & UI)
- Build cohesive, responsive layouts using the project's existing component library and design tokens—do not invent ad-hoc CSS files or inline style overrides when utility classes or theme variables exist.
- Keep UI components presentational: fetch data and run business logic in existing hooks/services/adapters rather than inside view components.
- Ensure interactive states (loading, empty, error, disabled) are handled cleanly.