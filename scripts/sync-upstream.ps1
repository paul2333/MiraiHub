<#
.SYNOPSIS
    MiraiHub upstream sync: fetch -> measure gap -> merge -> verify -> push fork -> emit delta.

.DESCRIPTION
    DryRun by default (read-only). Pass -Apply to actually merge.

    Rules learned from past rounds:
      * measure conflict surface before touching the tree; abort if it exceeds threshold
      * .gitignore is resolved as a union (keep both sides)
      * three gates after merge: 0 conflict markers, py_compile, import admin.server
      * push only to the fork remote, never to upstream
      * emit out/upstream-delta-*.json for the Rust port side

.EXAMPLE
    pwsh scripts/sync-upstream.ps1

.EXAMPLE
    pwsh scripts/sync-upstream.ps1 -Apply
#>
[CmdletBinding()]
param(
    [switch]$Apply,
    [switch]$NoPush,
    [string]$Upstream = "origin",
    [string]$Fork = "fork",
    [int]$MaxConflicts = 3
)

# Native commands (git/python) write warnings to stderr; "Stop" would turn those
# into terminating errors and kill the run halfway. Use "Continue" and check exit codes.
$ErrorActionPreference = "Continue"
# Resolve the repo from the script location so the script works from any cwd.
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $repo
git rev-parse --is-inside-work-tree *> $null
if ($LASTEXITCODE -ne 0) { Write-Host "    STOP $repo is not a git work tree" -ForegroundColor Red; exit 1 }

function Step($n, $text) { Write-Host ""; Write-Host "[$n] $text" -ForegroundColor Cyan }
function Ok($text) { Write-Host "    OK   $text" -ForegroundColor Green }
function Warn($text) { Write-Host "    WARN $text" -ForegroundColor Yellow }
function Die($text) { Write-Host "    STOP $text" -ForegroundColor Red; exit 1 }

Step 1 "fetch $Upstream"
git fetch $Upstream --prune --quiet
$upstreamHead = (git rev-parse "$Upstream/main").Trim()
$localHead = (git rev-parse HEAD).Trim()
Ok ("upstream " + $upstreamHead.Substring(0, 7) + " / local " + $localHead.Substring(0, 7))

Step 2 "gap"
$counts = (git rev-list --left-right --count "HEAD...$Upstream/main").Trim() -split "\s+"
$ahead = [int]$counts[0]
$behind = [int]$counts[1]
Write-Host ("    ahead " + $ahead + " / behind " + $behind)
if ($behind -eq 0) {
    Ok "upstream has no new commits; nothing to do."
    exit 0
}

Step 3 "new commits"
git log --oneline --no-decorate "HEAD..$Upstream/main" | ForEach-Object { Write-Host "    $_" }

Step 4 "change distribution"
git diff --name-only "HEAD" "$Upstream/main" | ForEach-Object {
    $parts = $_ -split "/"
    if ($parts.Length -ge 2) { $parts[0] + "/" + $parts[1] } else { $parts[0] }
} | Group-Object | Sort-Object Count -Descending | Select-Object -First 8 | ForEach-Object {
    Write-Host ("    {0,4}  {1}" -f $_.Count, $_.Name)
}

Step 5 "conflict rehearsal (tree untouched)"
$tree = git merge-tree --write-tree HEAD "$Upstream/main" 2>&1
$conflicts = @($tree | Where-Object { $_ -match "CONFLICT" })
if ($conflicts.Count -gt 0) {
    Warn ("rehearsal reports " + $conflicts.Count + " conflict entries:")
    $conflicts | Select-Object -First 10 | ForEach-Object { Write-Host "      $_" }
} else {
    Ok "rehearsal: no conflict"
}

if (-not $Apply) {
    Write-Host ""
    Write-Host "DryRun finished. To apply: pwsh scripts/sync-upstream.ps1 -Apply" -ForegroundColor Cyan
    exit 0
}

Step 6 "working tree check"
$dirty = @(git status --porcelain | Where-Object { $_ -notmatch "^\?\?" })
if ($dirty.Count -gt 0) {
    Die ("working tree has " + $dirty.Count + " uncommitted change(s); resolve first: " + [Environment]::NewLine + ($dirty -join [Environment]::NewLine))
}
Ok "clean"

Step 7 "merge $Upstream/main"
$preMergeHead = ($(git rev-parse HEAD)).Trim()
git merge --no-ff --no-edit "$Upstream/main" 2>&1 | Out-Null
$unmerged = @(git diff --name-only --diff-filter=U)
if ($unmerged.Count -gt 0) {
    Warn ("conflicted files: " + $unmerged.Count)
    $unmerged | ForEach-Object { Write-Host "      $_" }

    if ($unmerged -contains ".gitignore") {
        python scripts/_gitignore_union.py .gitignore | ForEach-Object { Write-Host "    gitignore: $_" }
        git add .gitignore
        $unmerged = @(git diff --name-only --diff-filter=U)
        Ok ".gitignore resolved as union"
    }

    if ($unmerged.Count -gt $MaxConflicts) {
        git merge --abort
        Die ("remaining conflicts " + $unmerged.Count + " > threshold " + $MaxConflicts + "; aborted.")
    }
    if ($unmerged.Count -gt 0) {
        git merge --abort
        Die ("remaining conflicts: " + ($unmerged -join ", ") + "; aborted. These need human judgement.")
    }
    if (Test-Path (Join-Path $repo ".git\MERGE_HEAD")) {
        git commit --no-edit 2>&1 | Out-Null
        if ($LASTEXITCODE -ne 0) {
            git merge --abort 2>&1 | Out-Null
            Die "git commit after .gitignore union failed; aborted."
        }
    }
}
Ok "merge done"

Step 8 "gates"
$markers = @(Get-ChildItem -Recurse -File -Include *.py,*.ts,*.vue,*.js,*.json,*.yml,*.md -ErrorAction SilentlyContinue |
    Where-Object { $_.FullName -notmatch "node_modules" -and $_.FullName -notmatch "[\\/]\.git[\\/]" } |
    Select-String -Pattern "^(<<<<<<<|>>>>>>>) " -ErrorAction SilentlyContinue)
if ($markers.Count -gt 0) {
    git reset --hard $preMergeHead 2>&1 | Out-Null
    Die ("conflict markers left: " + $markers.Count + "; rolled back to " + $preMergeHead.Substring(0, 7))
}
Ok "0 conflict markers"

$pyFiles = @(git diff --name-only --diff-filter=AM $preMergeHead HEAD -- "*.py" 2>$null | Where-Object { $_ -and (Test-Path $_) })
if ($pyFiles.Count -eq 0) { $pyFiles = @("admin/server.py") }
foreach ($pyFile in $pyFiles) {
    python -m py_compile $pyFile 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) {
        git reset --hard $preMergeHead 2>&1 | Out-Null
        Die ("py_compile failed on " + $pyFile + "; rolled back to " + $preMergeHead.Substring(0, 7))
    }
}
Ok ("py_compile passed (" + $pyFiles.Count + " files)")

$env:PYTHONPATH = $repo
$importOut = (python -c "import admin.server; print('IMPORT_OK')" 2>&1 | Out-String)
if ($LASTEXITCODE -ne 0 -or $importOut -notmatch "IMPORT_OK") {
    git reset --hard $preMergeHead 2>&1 | Out-Null
    Die ("import admin.server failed; merge rolled back to " + $preMergeHead.Substring(0, 7) + [Environment]::NewLine + $importOut.Trim())
}
Ok "import passed"

Step 9 "emit delta"
# Write local evidence first: a later push failure must not lose this round's delta.
$from = (git rev-parse --verify "HEAD^1" 2>$null | Select-Object -First 1)
if ($from) { $from = $from.Trim() }
if (-not $from) { $from = $preMergeHead }
Write-Host ("    range " + $from.Substring(0, 7) + ".." + (git rev-parse --short HEAD))
python scripts/upstream_delta.py ("--repo=" + $repo) ("--from=" + $from) ("--to=" + (git rev-parse HEAD).Trim()) "--out=out" | ForEach-Object { Write-Host "    $_" }

Step 10 "push fork"
if ($NoPush) {
    Warn "push skipped (-NoPush)"
} else {
    git push --force-with-lease $Fork "HEAD:refs/heads/main"
    if ($LASTEXITCODE -ne 0) { Die ("push to " + $Fork + "/main failed; local merge kept at " + (git rev-parse --short HEAD) + ", delta still written to out/") }
    Ok ("pushed to " + $Fork + "/main")
}

Write-Host ""
Write-Host "Next: hand the delta to the Rust side" -ForegroundColor Cyan
Write-Host "  cd C:\Users\ylxyl\source\repos\MiraiHub-next" -ForegroundColor Cyan
Write-Host "  python tools/upstream_port_status.py --delta <path-to-json>" -ForegroundColor Cyan
