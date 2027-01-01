# Fix Playbook

1. Inspect the repository structure (`list_files`, `search_files`) and read the relevant source and test files (`read_file`).
2. Reproduce the reported issue or measure the baseline using `run_command`.
3. Make clean, scoped code edits using `replace_in_file`, `write_file`, or `apply_patch`. Do not leave comments-only or no-op changes.
4. Add or update focused regression tests that directly assert the fix and every requirement in the Task Contract.
5. Run the build, full test suite, and any explicit measurement commands via `run_command` AFTER your final edit.
6. Call `finish` with a clear summary and concrete observed command outputs in `criteria_evidence`. If `finish` is rejected, address every listed reason and retry.
