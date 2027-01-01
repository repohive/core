# Rebase Playbook

1. Check git status and conflict markers using `run_command` or `read_file`.
2. Resolve conflicts cleanly while preserving the PR's intent, stage resolved files, and complete `git rebase --continue`.
3. Run repository tests via `run_command` to verify the rebased tree.
4. Call `finish` with `conflict_resolutions` and observed evidence.
