# review-brief

A Claude Code skill that prepares the **human reviewer** for a pull request. It doesn't replace
mReview, CodeRabbit or SonarQube.

## Install

Copy the skill into your personal skills folder:

    cp -r skills/review-brief ~/.claude/skills/

Or, once it is published to `Meesho/meesho-open-m-skills`:

    /plugin marketplace add Meesho/meesho-open-m-skills
    /plugin install review-brief@meesho-open-m-skills

Requirements: `git`, `python3` (standard library only), `gh auth login`.
Optional: the Atlassian connector (Jira intent check) and a clone of the central invariant store
(see `skills/review-brief/SKILL.md` → One-time setup).

## Use

    /review-brief 1234                        # PR in the current repo
    /review-brief https://github.com/Meesho/<repo>/pull/1234
    /review-brief --local origin/develop HEAD # your own branch, before raising the PR
    /review-brief remember "src/main/java/**/pricing/*" "Key price lookups on catalog ID, never style code"

## What's inside

    skills/review-brief/
      SKILL.md                     workflow and rules for Claude
      references/brief-template.md the brief's sections and a worked example
      scripts/gather.py            diff triage, risk signals (Java/Spring + Go), blame history,
                                   past review comments, callers, existing PR comments
      scripts/invariants.py        central store of team invariants (add / list / match)

## Central invariant store

A git repo (proposed: `Meesho/review-invariants`) with one file per service repo:
`invariants/<owner>__<repo>.json`. Each entry ties a rule to path globs and/or symbols, plus why
it exists and a source link. A repo file can also list `sensitive_paths`. Changes go through PRs on
that repo, so the store has an owner and an audit trail.
