# Working on Sentinel

## Scope and priority

Respect the user's current instructions, including explicit review and stop points. Read [PLAN.md](PLAN.md) before implementation. Planning and review requests are documentation only. A plan on disk does not start implementation.

When implementation is requested, work on **one numbered task at a time**. Use the requested ID or the first incomplete task in order. Check the current branch, published commits and PR before resuming. A checked box records local verification. A task is complete only when the remote checks below also pass. Resume an interrupted task before starting another.

1. Understand the problem, inspect the named code and tests, identify risks, compare the alternatives and explain the chosen approach briefly. Ask for missing decisions that materially affect the work. Keep the change as small as the acceptance criteria allow.
2. State the task ID, expected observable behavior and checks. Reproduce the failure or write a failing check first when feasible. Protect unrelated edits. Never stage a whole working tree to finish a task.
3. Implement only this task and its tests. Keep API contracts, migrations, configuration examples and immediate documentation consistent. Leave adjacent refactors for their own tasks.
4. Verify every acceptance criterion. Record the exact commands, results, limitations and any skipped checks. A skipped required check is a blocker. For a measured experiment, honestly missing a target is a result. Never change a benchmark to make it pass.
5. Mark only the current task in PLAN.md after local acceptance. Include this change in the same task commit. Complete the Git workflow below, report the outcome, then advance to the next task if the user authorized ongoing implementation. A request for a single task ends after its publication and report.

## Checks

- Work with Python 3.11, the existing uv lockfile and the repository's Ruff, Pyright and pytest configuration. Run targeted tests first. For code tasks run `uv run --frozen ruff check .`, `uv run --frozen ruff format --check .`, `uv run --frozen pyright` and `uv run --frozen pytest -q`. Compare failures against the parent in an isolated environment. Explain pre-existing failures and do not introduce new ones.
- Use a disposable PostgreSQL database with pgvector for migrations, locking, concurrency and crash recovery. Never reset the user's database. Use fakes for Gemini and GitHub and a real local stdio session for MCP contracts. Live checks require the relevant task and configured budget.
- Documentation-only tasks require a diff review, whitespace, link and task-reference checks. Do not run paid APIs or production services for documentation.
- Keep prompts in version control, external tracing off by default and evaluation inputs synthetic. Never commit secrets, raw incident data, tokens, private traces, local caches or generated run directories. Preserve upstream notices and credit original work.
- Observe [the evaluation protocol](docs/EVALUATION.md). Development tasks must not load held-out case content or labels. Use immutable results for reporting. Never send benchmark issues to GitHub.

## Git and GitHub after every implementation task

The confirmed destination is [Sahilarora2165/Sentinal](https://github.com/Sahilarora2165/Sentinal), with integration branch `main` at planning time. In the original checkout this is the `portfolio` remote. Its `origin` points to a different repository. In a fresh clone verify the URL, since remote names are local. Base new work on the confirmed repository's history.

1. Check `git status --short --branch`, `git remote -v`, the current upstream, the remote default branch and the intended repository's write access. Verify the destination with the user if ambiguous. A source repository is not automatically the portfolio publication target. Keep upstream intact. Never publish unrelated local commits or a license deletion. Use a clean linked worktree when current edits would overlap.
2. Fetch the confirmed destination and use its actual integration branch. Start one short-lived branch per phase, named `phase-<number>/<short-slug>`. Reuse it for that phase's tasks. A standalone change outside a phase uses `task-<id>/<short-slug>`. Never force-push or rewrite shared history.
3. Stage named files, inspect `git diff --cached --stat` and `git diff --cached`, then run `git diff --cached --check`. Commit each completed task separately as `task-<id>: <imperative summary>`, for example `task-15: validate investigation tool responses`. Use natural prose and no generated trailers. Keep review fixes in additional commits with the same ID.
4. Immediately push that commit with `git push -u <confirmed-remote> HEAD:refs/heads/<branch>`. Confirm the remote branch SHA equals local HEAD with `git ls-remote`. A local commit alone is not a successful push.
5. Each phase is a larger feature. Open a draft PR to the confirmed integration branch on its first push. After each subsequent push update the same PR with that task's summary, evidence and current SHA. Use a separate PR for standalone work that needs review. Check for an existing PR first. Verify base, head, changed files and latest CI result. Check required jobs on the pushed SHA before proceeding. Report missing CI explicitly.
6. When all phase tasks pass, mark the PR ready for review. Do not merge without authorization. While awaiting review, continue authorized work on a dependent phase branch based on the published predecessor, targeting that predecessor in its draft PR. After merge verify equivalent content, retarget to the integration branch and inspect the diff again. If a squash created divergent history, start a clean branch from the merged base and carry over only the dependent commits without force-pushing.
7. If the destination, permission, push or required check fails, resolve it within scope or report the exact blocker and preserve the current task. Do not advance with unpublished work. Never silently create a repository, push to an unrelated upstream or bypass protections.

### PR and handoff format

Use `Phase <number> — <outcome>` or the standalone commit subject as the PR title. Keep the body short.

- **Change** — task ID, behavior and reason.
- **Acceptance** — one line per criterion with the test, command or measured result. Include failures and sample sizes.
- **Operations** — migration, configuration, rollback and external effects when applicable.
- **Status** — commit SHA, CI state, remaining tasks and risks.

Report the commit, verified branch, PR link, checks and next task in chat. Separate measured results from targets. Include problem analysis, architecture, technology choices, implementation plan, risks, alternatives and recommendation when presenting design decisions.
