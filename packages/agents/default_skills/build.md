# Build Playbook

1. Review the approved `task_key`, allowed `file_scope`, and Task Contract criteria.
2. Inspect the target files and nearby tests before editing.
3. Implement the task strictly inside `file_scope` with `replace_in_file`, `write_file`, or `apply_patch`.
4. Run build and tests via `run_command` after your edits and verify all criteria pass.
5. Call `finish` with `task_key` and observed evidence in `criteria_evidence`.
