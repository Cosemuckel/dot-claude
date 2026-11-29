# Re-copies the roadmap MCP from an upstream checkout into .claude/mcp/roadmap_mcp.
# Copies only mcp/ and docs/; the upstream store (mcp/roadmap.db*), bytecode caches, the upstream ROADMAP.md, and its
# own .claude/ kit copy are never vendored. Replaces the vendored mcp/ and docs/ folders wholesale.
#
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File .claude/mcp/sync-roadmap-mcp.ps1 -Source <path>
param(
    [Parameter(Mandatory = $true)]
    [string]$Source
)

$ErrorActionPreference = 'Stop'

$src = (Resolve-Path -LiteralPath $Source).Path
$dest = Join-Path $PSScriptRoot 'roadmap_mcp'
$vendored = @('mcp', 'docs')

foreach ($required in @('mcp\server.py', 'mcp\store.py', 'mcp\engine.py', 'docs')) {
    if (-not (Test-Path -LiteralPath (Join-Path $src $required))) {
        throw "Not a roadmap_mcp checkout: '$required' is missing under $src"
    }
}

foreach ($dir in $vendored) {
    $target = Join-Path $dest $dir
    if (Test-Path -LiteralPath $target) {
        Remove-Item -LiteralPath $target -Recurse -Force
    }
}
New-Item -ItemType Directory -Force -Path $dest | Out-Null
foreach ($dir in $vendored) {
    Copy-Item -LiteralPath (Join-Path $src $dir) -Destination $dest -Recurse -Force
}

# Local store files and bytecode must never be vendored; the store path is set by ROADMAP_MCP_DB in .mcp.json.
Get-ChildItem -LiteralPath $dest -Recurse -Force -File |
    Where-Object { $_.Name -match '\.pyc$|\.db(-wal|-shm)?$' } |
    Remove-Item -Force
Get-ChildItem -LiteralPath $dest -Recurse -Force -Directory -Filter '__pycache__' |
    Remove-Item -Recurse -Force

# Local overlay re-applied after vendoring: the tests that need the live ROADMAP.md skip when it is absent.
# overlay/tests/roadmap_support.py is copied in, and the five modules that call repo_roadmap_md are pointed at it.
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'overlay\tests\roadmap_support.py') -Destination (Join-Path $dest 'mcp\tests') -Force
$utf8 = New-Object System.Text.UTF8Encoding($false)
$oldImport = 'from roadmap_paths import repo_roadmap_md  # noqa: E402'
$newImport = 'from roadmap_support import repo_roadmap_md  # noqa: E402'
foreach ($name in @('test_cli.py', 'test_exporter_markdown.py', 'test_importer_legacy.py', 'test_interchange_json.py', 'test_roundtrip_fidelity.py')) {
    $file = Join-Path $dest "mcp\tests\$name"
    $text = [System.IO.File]::ReadAllText($file)
    if (-not $text.Contains($oldImport)) { throw "overlay anchor missing in $name; re-check the overlay after re-vendoring" }
    [System.IO.File]::WriteAllText($file, $text.Replace($oldImport, $newImport), $utf8)
}

# test_cli.py: its default-path import test calls repo_roadmap_md() first, so it skips when no live ROADMAP.md exists.
$cliTest = Join-Path $dest 'mcp\tests\test_cli.py'
$cliAnchor = '    def test_import_default_path_loads_repo_roadmap(self) -> None:'
$cliGuard = '        repo_roadmap_md()  # raises SkipTest when no live ROADMAP.md exists'
$cliText = [System.IO.File]::ReadAllText($cliTest)
if (-not $cliText.Contains($cliGuard)) {
    if (-not $cliText.Contains($cliAnchor)) { throw "overlay anchor missing in test_cli.py; re-check the overlay after re-vendoring" }
    $cliNl = if ($cliText.Contains("`r`n")) { "`r`n" } else { "`n" }
    [System.IO.File]::WriteAllText($cliTest, $cliText.Replace($cliAnchor, $cliAnchor + $cliNl + $cliGuard), $utf8)
}
$head = (& git -C $src rev-parse --short HEAD 2>$null)
$dirty = (& git -C $src status --porcelain 2>$null | Measure-Object -Line).Lines
Write-Output "Vendored roadmap_mcp from $src (upstream HEAD $head, uncommitted entries: $dirty) into $dest"
