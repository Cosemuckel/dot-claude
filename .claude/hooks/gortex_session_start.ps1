# SessionStart hook (repo-scoped, non-blocking): ensure the shared gortex daemon runs and track this repo.
# Output is suppressed and the hook always exits 0, so a missing or failing gortex never blocks a session.

$ErrorActionPreference = 'SilentlyContinue'

if (-not (Get-Command gortex -ErrorAction SilentlyContinue)) { exit 0 }

& gortex daemon status *> $null
if ($LASTEXITCODE -ne 0) {
    & gortex daemon start --detach *> $null
}

$repo = if ($env:CLAUDE_PROJECT_DIR) { $env:CLAUDE_PROJECT_DIR } else { (Get-Location).Path }
& gortex track "$repo" *> $null

exit 0
