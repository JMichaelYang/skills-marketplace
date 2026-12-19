---
name: handle-reviews
description: Use when the user asks to watch, shepherd, or babysit an issue's PR until it merges, handling reviews, CI failures and conflicts.
---

Args: `<ref> [--state <s>] [--interval <seconds>] [rules]`, where `<ref>` is the issue as `owner/repo#n` (or `#n` inside the current repo) and rules may name pre-push checks and a version-bump convention.

1. Set up, again on every relaunch so a later part PR is picked up:
   - List the PRs: `python3 -I <base>/../../scripts/sdlc_state.py prs <ref> --state <s>` when `--state` is given, else `python3 -I <base>/../../scripts/sdlc_state.py prs --ref <ref>`. It prints one PR URL per line, open first. Stop if it fails.
   - For each PR neither being watched nor done, read `gh pr view <url> --json state,headRefName`. Skip it unless `OPEN`, and work on it in the worktree for its `headRefName` (`git worktree list`), creating one if needed.
   - A PR's first watch only records existing activity, so if its unresolved threads end with a reviewer's comment the session has not answered, handle them now as in step 3.
2. Launch with Bash `run_in_background: true`, one per PR step 1 kept: `python3 -I <base>/../../scripts/watch_pr.py <url> [--interval <seconds>]`.
3. When a watcher exits, note its PR as done if `merged` or `closed` is among its lines. Handle every other line in that PR's worktree, ignoring those by a `[bot]`, then go back to step 1:
   - `review … by <login>` or `comment by <login>`: run `/github-sdlc:address-reviews <url>`, passing the rules' checks to run before pushing. Handle a body outside any thread the same way, replying with `gh pr comment <url> --body "<reply>"` and recording it as address-reviews says. A bare `APPROVED` needs nothing.
   - `ci_failed <check>`: find the cause with `gh pr checks <url>` and `gh run view <run-id> --log-failed`, then fix it.
   - `conflicting`: `git fetch origin && git rebase origin/<default>`, resolving per the rules' version-bump convention.
   - After any change, run the rules' checks and push (`--force-with-lease` after a rebase).
   - Report anything needing the user's decision to the caller, one line each with its link, instead of guessing.
4. Once every watched PR is done and step 1 finds no open PR left, push nothing and return `merged` if at least one merged, else `closed`. If a watcher exits non-zero, return its stderr.
