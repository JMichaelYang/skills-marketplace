---
name: cleanup-issue
description: Use when the user says an issue's PR has merged and asks to clean up after it.
---

Args: `<ref> [--state <s>]`, where `<ref>` is the issue as `owner/repo#n` (or `#n` inside the current repo). `state <cmd>` means `python3 -I <base>/../../scripts/sdlc_state.py <cmd>`.

1. Find the PR: list them with `state prs <ref> --state <s>` when `--state` is given, else `state prs --ref <ref>`, and read each with `gh pr view <url> --json state,headRefName`. Stop unless one is `MERGED`; use its `headRefName`.
2. Close the issue if still open: `gh issue close <n> -R <owner/repo>`.
3. `<checkout>` is `repos[<owner/repo>].path` from `state get --state <s>` when `--state` is given, else the current repo's main checkout (`dirname "$(git rev-parse --path-format=absolute --git-common-dir)"`).
4. Remove the worktree for `headRefName` with `git -C <checkout> worktree remove <path>` (exit the worktree first if the session is in it), then the branch with `git -C <checkout> branch -D <headRefName>`, since squash merges defeat `-d`.
5. Last, in `<checkout>`: check out its default branch and `git -C <checkout> pull --ff-only --prune`.
