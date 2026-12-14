---
name: worktree_subagents
description: Use when the user invokes /worktree_subagents, or hands over a plan or spec to implement in an isolated git worktree using parallel cheap subagents (haiku/sonnet workers, fresh-context reviewer) and ship it through a reviewed pull request. Prefer this over `worktree` inside this repo.
---

# Worktree: plan → parallel cheap workers → PR → fresh review → merge

## Overview

You are the **orchestrator**. You run on an expensive model, so your tokens are the budget to protect. You read the plan, split it, dispatch cheaper subagents, verify, open the PR, get an independent review and merge. You do not search the repo or write feature code yourself.

**Core rule:** every unit of work goes to the cheapest model that gets it right **on the first try** (a rejected review costs a fix worker plus a new reviewer, more than the haiku–sonnet price gap), independent units run at the same time, and nothing merges until a fresh-context reviewer approves.

## Model routing

| Work | Who | `model` |
|---|---|---|
| Repo search, reading code, finding conventions, entry points, test commands | `Explore` subagent | `haiku` |
| A task that writes no code: README/docs section, config or data file | `general-purpose` worker | `haiku` |
| A mechanical code edit you can spell out exactly in the prompt (add these exports, apply this reviewer fix, rename this) | `general-purpose` worker | `haiku` |
| Any task that writes new code or tests: functions, modules, test files, CLI wiring, bug fixes, refactors | `general-purpose` worker | `sonnet` |
| Final PR review | `general-purpose`, fresh context | `sonnet` or `opus` (see Step 7) |
| Planning the waves, running checks, git, gh, one-line edits to shared files | you | — |

Always pass `model` explicitly. Omitting it runs the subagent on your own expensive model.

## Step 1 — Sync main and create the worktree

```bash
git -C <repo> switch main && git -C <repo> pull --ff-only
git -C <repo> worktree add ../<repo-name>-<slug> -b <feat|fix>/<slug> main
```

Every later path is absolute inside the worktree. Read the plan file once. Do not open source files.

## Step 2 — Recon with haiku, in parallel

In **one message**, spawn one `Explore` subagent (`model: "haiku"`) per open question the plan raises (where the entry point is, how tests run, which rules or convention files exist, which files a step touches). Each prompt asks for an answer of at most 10 lines: file paths, line numbers, commands. Never ask for file contents.

Then read the rule files recon found (`.claude/rules/`, `.agents/rules/`, `CLAUDE.md`, `AGENTS.md`) yourself, once. They are the one thing you read in full, because you paste them into worker prompts (Step 4).

## Step 3 — Build the wave plan

Write the task list before dispatching anything. Every task has:
- **owns:** the files it creates or edits. Two tasks in the same wave never own the same file.
- **needs:** the tasks whose output it uses.
- **model:** from the routing table.

Then:
- **Shared files** (dependency manifest and lockfile, package `__init__` exports, README, central registries): you edit these yourself with small edits, or give them to one task in the last wave. Install new dependencies yourself **before** wave 1, so workers never touch the lockfile.
- **Wave 1** = all tasks with no `needs`. **Wave N** = tasks whose `needs` are all in earlier waves. A task whose `needs` interface the plan defines exactly (a signature and its behavior) can go in the same wave as the task it needs.
- **Interface first.** When the plan leaves an interface open (API shape, function signatures, data format) and other tasks use it, fix it yourself in a few lines (signatures, behavior, errors raised) and put it in every prompt that needs it. The tasks then run in the same wave. Give a `sonnet` task its own wave only when the open design is bigger than an interface (an algorithm, a multi-file restructuring).
- Tests for a function go in the same task as the function, or in a parallel task given the signature from the plan.

## Step 4 — Dispatch each wave in one message

All Agent calls of a wave go in a **single message** so they run in parallel. Each worker prompt contains exactly these parts, in this order:

1. `Worktree: <absolute path>. Work only inside it. Do not commit, do not run git commands that change state.`
2. `Task:` the plan's text for this task, copied verbatim, plus interfaces from earlier tasks (signatures only).
3. `You own:` file list. `Do not edit any other file.`
4. `Rules (mandatory for every file you write, tests included):` followed by the **full text** of every rule file whose scope covers the files this task writes (`.claude/rules/*`, `.agents/rules/*`, code-style sections of `AGENTS.md`/`CLAUDE.md`; a rule file with a `paths:` glob applies only to matching files). Paste the text: workers that only get a path skim or skip it, and every missed rule costs a review round.
5. `Done when:` the exact command that must pass (e.g. `uv run pytest tests/test_slugify.py -q`), **and** you have re-read the rules files and checked every function and file you wrote against each rule, tests included.
6. `Report in at most 5 lines: DONE or BLOCKED, files changed, result of the Done-when command, rules checked. No code, no diffs.`

## Step 5 — Verify, yourself

After the last wave, run the full test suite and any linters in the worktree and read the output. Use `git status` and `git diff --stat`, not the full diff and not the files. If something fails, send the failing output (trimmed to the relevant lines) to a `sonnet` worker with the same prompt recipe; do not debug it in your own context.

**Rules audit (whenever the repo has rule files).** Workers writing code reliably miss some rules, most often on test files, whatever their model. Before the PR, once the tests pass, spawn one `general-purpose` auditor with `model: "sonnet"`. Its prompt contains, in order:
1. `Worktree: <absolute path>. Do not commit.`
2. `Files:` the output of `git diff --name-only main` (new files included).
3. `Rules:` the full text of the rule files, as in Step 4.
4. `For every file, and every module, class and function in it (test functions and fixtures included), check each rule one by one. Fix every violation in place without changing behavior. Then run <full test command>.`
5. `Report in at most 5 lines: number of violations fixed per rule, test result.`

Then re-run the tests yourself. The audit replaces the review round that rule violations would otherwise cost.

## Step 6 — Commit, push, open the PR

Stage **only the files in scope of this task**. Never use `git add -A`, `git add .`, `git commit -a` or `git add -f`.

1. **Scope list**: the union of every task's `owns` list from the wave plan (Step 3), plus the shared files you edited yourself. Nothing else.
2. **Compare** it with `git -C <worktree> status --porcelain --untracked-files=all`. For every changed or untracked path that is not on the scope list:
   - if it is clearly a required part of the task (a worker had to create a fixture or touch a file the plan missed), add it to the scope list and name it in the PR body;
   - otherwise (stray output, caches, scratch files, local config, anything that looks like a secret or credential) leave it unstaged and list it in your report to the user. Do not delete it.
3. **Stage by explicit path** and check the result:

```bash
git -C <worktree> add -- <path1> <path2> ...
git -C <worktree> diff --cached --name-only   # must equal the scope list exactly
git -C <worktree> commit -m "<summary>"
git -C <worktree> push -u origin <branch>
gh pr create --base main --head <branch> --title "<title>" --body "<what, why, how verified>"
```

## Step 7 — Independent review, and wait for it

Choose the reviewer model from `git diff --stat main...HEAD -- . ':!tests' ':!*.lock' ':!*.md'` (source changes only; test volume does not make a change complex):
- `opus` if **any**: more than 8 source files changed, more than 300 source lines changed, or the change touches authentication, security, payments, concurrency, data migrations, changes an existing public function's signature in a breaking way (a parameter removed, renamed or retyped, or a different return type), or changes how existing modules depend on each other.
- otherwise `sonnet`.

Spawn one `general-purpose` reviewer with that `model`. Do nothing else until its verdict arrives: no merge, no new work. If your Agent tool runs it in the background, wait for its completion notification. It must start without your context: its prompt contains only the repo path, the PR number or branch, the plan file path, the rule file paths, and this instruction: `Review the PR against the plan and the rules. Run the tests. Answer first with APPROVE or REQUEST_CHANGES, then the blocking issues (file:line, why), then at most 3 non-blocking notes.` Do not include your own summary of the change or your opinion of it.

- **APPROVE** → Step 8.
- **REQUEST_CHANGES** → fix each blocking issue through workers (Step 4 recipe), re-run Step 5, push, then spawn a **new** reviewer. After 2 rejected rounds, stop and report to the user without merging.

## Step 8 — Merge and clean up

```bash
gh pr merge <number> --squash --delete-branch
gh pr view <number> --json state -q .state
git -C <repo> switch main && git -C <repo> pull --ff-only
```

If the merge is refused because main moved: `git -C <worktree> fetch origin && git -C <worktree> rebase origin/main`, re-run Step 5, `git push --force-with-lease`, then merge. If the rebase had conflicts, the resolved PR is a new change: get a new review (Step 7) before merging. Never bypass with `--admin`.

Remove the worktree and local branch (`git -C <repo> worktree remove <worktree> && git -C <repo> branch -D <branch>`) only after `gh pr view` says `MERGED` and the pulled main contains the change. If the merge did not land, keep the worktree and branch and report the failure.

Report to the user: PR link, waves and which model ran each task, test result, reviewer model and verdict, merge commit.

## Red flags — stop and correct

| Thought | Correction |
|---|---|
| "The plan fully specifies it, haiku can write the code" | Haiku writes code that passes the tests but misses repo rules (docstring sections, typing), even with the rules pasted in, and the review bounces. Code and tests go to sonnet, and the Step 5 rules audit catches what any model misses. |
| "It's small, I'll just write it myself" | Your tokens are the expensive ones. A worker costs a fraction of your own tokens. Dispatch. |
| "I'll grep the repo quickly" | Recon is haiku's job (Step 2). |
| "I'll launch them one after another" | Independent tasks go in one message. |
| "I'll read the worker's files to check them" | Run the tests and `git diff --stat`. The reviewer reads the code. |
| "The workers checked the rules, skip the audit" | Workers on every model missed test-file rules in testing. Run the audit. |
| "My tests pass, so it's validated" | Validated means the fresh reviewer said APPROVE. |
| "I'll give the reviewer my summary to save it time" | A primed reviewer is not independent. Paths only. |
| "`git add -A` is quicker, the worktree only has my changes" | Workers and tools leave stray files. Stage the scope list by explicit path and check `git diff --cached --name-only` (Step 6). |
| "Two workers can both add their export to `__init__.py`" | Shared files have one owner: you, or a last-wave task. |