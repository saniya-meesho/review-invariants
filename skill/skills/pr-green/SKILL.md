---
name: pr-green
description: Get a Meesho PR's checks green without the fix-one-break-another loop. Reads every failing check (Context Maintainer, AI-Blitz, Jenkins tests/build, Sonar quality gate, CAC, PR Validation, m-review, semgrep), finds the real cause from the Jenkins log and the Sonar API, fixes what is safe in the right order, pushes once, and tells you the rest. Use when a PR has red or stuck checks, or the user says "make my PR green", "fix my checks", "why is CI failing", "/pr-green".
---

# pr-green

Goal: one pass that leaves the PR green, or tells the user exactly what only they can do.
Never a second push to fix something the first push broke.

## 0. Inputs and preconditions

- PR number or URL. If none, use the PR for the current branch (`gh pr view --json number`).
- `gh` logged in. Jenkins token from m-test (`~/.cache/m-test/jenkins.env`); Sonar via the SonarQube CLI
  (`sonar auth login --server https://sonarqube-supply-dev.meeshogcp.in`) or `SONAR_TOKEN` in `~/.config/pr-green/sonar.env`.
  Jenkins and Sonar need VPN. If either can't be read, carry on and say which part couldn't be checked.
- Never print tokens. Never paste Jenkins/Sonar URLs or logs anywhere public.

## 1. Diagnose (read-only)

```bash
python3 <skill>/scripts/pr_checks.py <PR>     # <skill> = this skill's folder
```

It prints a table of problems and a plan, and writes `report.json`, `sonar.json` and the Jenkins log under
`~/.cache/pr-green/<owner>__<repo>/pr-<N>/`. Read `report.json` for details (failing test names, uncovered files,
Sonar issues with file:line). Show the user the table and the plan in a few lines before acting.

If `mine` is false: **report only.** Do not commit, push, comment or change labels on someone else's PR.

## 2. Act, strictly in this order

The order matters: Context Maintainer reconciles a specific commit, so anything committed after it makes CtxM fail again.

1. **Get the branch ready.** Must be on the PR's head branch (`head_ref`), at the pushed head, with no uncommitted
   changes. If the user has local unpushed work or a dirty tree, stop and ask; never stash or reset their work.
2. **Code steps** (`[code]`, then `[ask]`), one commit per kind:
   - `fix-tests` / `fix-build`: reproduce locally first (`go test ./pkg/...`, `mvn -q test -Dtest=...`, `pytest path::test`).
     Fix the code under test, not the test, unless the test is plainly wrong for the new behaviour the PR intends; then
     say so in the summary. **Never** delete, skip, loosen asserts, or add `t.Skip`/`@Disabled` to get green.
     At most 2 fix attempts per failure; after that, stop and tell the user what you tried.
   - `fix-coverage` (gap ≤ 150 lines): write real tests for the uncovered new code, biggest files first, until the gap is
     closed with a small margin. Follow the repo's existing test style and helpers. Run them; confirm coverage locally
     (`go test -coverprofile` / jacoco / `pytest --cov`).
   - `ask` (coverage gap > 150 lines): write the tests locally, run them, then show the user a summary (files, test count,
     new coverage) and **wait for a yes** before they go into the push.
   - `fix-dup`: remove duplication only inside the PR's own files.
   - `fix-smell`: only the mechanical rules listed in the report. Complexity refactors (S3776 etc.) are never auto-done.
   - If a fix would touch files outside the PR's diff, don't: tell the user.
3. **File steps** (`[files]`): AI-Blitz rows (use the `m-test:ai-blitz-check-debug` approach) and CAC schema entries. Commit.
4. **Context Maintainer last** (`[ctxm]`): run `/m-ctxm:fix-my-drift` on the final HEAD. Commit nothing after it.
5. **One push** (`[push]`):
   `python3 <skill>/scripts/pr_act.py push <PR>` (refuses if not your PR, wrong branch, or dirty tree; never force-pushes).
6. **Label** (`[label]`): `python3 <skill>/scripts/pr_act.py unlabel <PR>`.
7. **Rerun** (`[rerun]`), only if nothing was pushed and the label wasn't changed:
   `python3 <skill>/scripts/pr_act.py rerun <PR>`. It comments `/tt rerun ftr` at most once per head commit. If a rerun was already
   done on this commit and it's still red, tell the user (likely infra) instead of commenting again.

Pushes, the label removal and the rerun comment are automatic on the user's own PR. No need to ask, except for `[ask]` items.

## 3. Tell the user (`[tell]`, `[info]`)

One short list, each with what you found and what they should do:
- Sonar bugs, vulnerabilities, hotspots; complexity and other non-mechanical smells (with counts per rule).
- semgrep / security findings, Trivy CVEs.
- m-review unaddressed comments.
- Ambiguous root causes, fixes outside the PR's files, anything you couldn't verify locally.
- Anything the script couldn't read (Jenkins/Sonar unreachable).

## 4. PR Validation form (`[form]`)

pr-green does not fill the form. When everything else is green (or will be after the push), give the user the missing
fields and the form link from the report and ask them to fill it.

## 5. Finish

Reply with: what was fixed (commits, one line each), what was pushed/commented/unlabelled, what's left for the user,
and the form link if needed. Suggest running `/pr-green` again after CI finishes (about 10–15 min) to confirm green.

## Testing without touching a PR

- `pr_act.py ... --dry-run` (or `PR_GREEN_DRY_RUN=1`) prints what it would do and changes nothing.
- `pr_checks.py <N> --fixture DIR` reads saved `pr.json`, `runs-<sha>.json`, `status-<sha>.json`,
  `jenkins-<N>-<build>.log` and `sonar-{gate,issues,files}-<N>.json` instead of calling GitHub/Jenkins/Sonar.
