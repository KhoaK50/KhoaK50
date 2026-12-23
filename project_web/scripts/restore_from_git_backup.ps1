param(
    [switch]$Apply,
    [switch]$Force,
    [string]$MirrorPath = "C:\Users\LENOVO\khoak50_vectoria\project_web",
    [string]$RepoRoot = "C:\Users\LENOVO\khoak50_vectoria",
    [string]$WorkspacePath = "D:\Programming_language\project_web"
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -Path $MirrorPath -PathType Container)) {
    Write-Error "Backup mirror directory not found: $MirrorPath"
    exit 1
}

if (-not (Test-Path -Path $WorkspacePath -PathType Container)) {
    Write-Error "Workspace directory not found: $WorkspacePath"
    exit 1
}

if (Test-Path -Path (Join-Path $RepoRoot ".git")) {
    $dirty = git -C $RepoRoot status --porcelain
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to check git status in $RepoRoot"
        exit 1
    }
    if ($dirty -and -not $Force) {
        Write-Error "Backup mirror repository is dirty. Aborting restore (pass -Force to override)."
        $dirty | ForEach-Object { Write-Host $_ }
        exit 2
    }
    $head = git -C $RepoRoot rev-parse --short HEAD
    $tagExists = git -C $RepoRoot tag -l "backup/pre-se-hardening-2026-12-23"
    Write-Host "Backup mirror: $RepoRoot (HEAD=$head, tag=$tagExists)"
} else {
    Write-Warning "No .git directory found at $RepoRoot; continuing based on $MirrorPath."
}

$excludeDirs = @(
    "node_modules",
    ".venv",
    "__pycache__",
    ".git",
    ".pytest_cache",
    "scratch",
    "tmp_*",
    ".tmp*",
    ".agents",
    "admin_v2\dist"
)
$excludeFiles = @(".env*", "*.log", "*.tmp", "*.bak")

$robocopyArgs = @(
    $MirrorPath,
    $WorkspacePath,
    "/MIR",
    "/XD"
) + $excludeDirs + @("/XF") + $excludeFiles

if (-not $Apply) {
    $robocopyArgs += "/L"
    Write-Host "Mode: DRY-RUN (/L). No files will be modified. Pass -Apply to restore."
} else {
    Write-Host "Mode: APPLY. Restoring workspace from backup mirror..."
}

& robocopy @robocopyArgs
$rc = $LASTEXITCODE
if ($rc -ge 8) {
    Write-Error "Robocopy failed with exit code $rc"
    exit $rc
}

Write-Host "Restore check completed (robocopy exit code: $rc)."
exit 0
