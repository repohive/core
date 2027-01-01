# Bump Deps Playbook

1. Inspect dependency manifests and lockfiles, then apply the requested version pins.
2. Regenerate lockfiles and fix any compatibility breakage within scope.
3. Run build and tests via `run_command` until all checks pass.
4. Call `finish` with `upgrades`, `breakages_fixed`, `changelog_notes`, and observed evidence.
