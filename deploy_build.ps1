# FILE_BUILD: bld-20261225T1120Z-3f8b2c4e | deploy_build.ps1
[CmdletBinding()]
param(
    [string]$ManifestPath = "build_manifest.json"
)

$ErrorActionPreference = "Stop"

$StartDir = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
Set-Location -Path $StartDir

$RepoRoot = $StartDir
if (-not (Test-Path -Path (Join-Path $RepoRoot ".git"))) {
    $gitTop = (& git rev-parse --show-toplevel 2>$null)
    if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($gitTop)) {
        $RepoRoot = $gitTop.Trim()
        Set-Location -Path $RepoRoot
    }
}

if (-not (Test-Path -Path (Join-Path $RepoRoot ".git"))) {
    Write-Error "Directory '$RepoRoot' is not a Git repository root (.git not found)."
    exit 1
}

$FullManifestPath = if ([System.IO.Path]::IsPathRooted($ManifestPath)) {
    $ManifestPath
} else {
    Join-Path $RepoRoot $ManifestPath
}

if (-not (Test-Path -Path $FullManifestPath)) {
    Write-Error "Manifest file '$FullManifestPath' not found."
    exit 1
}

try {
    $manifestRaw = Get-Content -Path $FullManifestPath -Raw -Encoding UTF8
    $manifest = $manifestRaw | ConvertFrom-Json
} catch {
    Write-Error "Failed to read or parse JSON in '$FullManifestPath': $_"
    exit 1
}

$buildId = [string]$manifest.build_id
$version = [string]$manifest.version
$branch = [string]$manifest.branch
$commitMsg = [string]$manifest.commit_message
$postDeploy = [string]$manifest.post_deploy
$files = @($manifest.files | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) })

if ([string]::IsNullOrWhiteSpace($buildId) -or [string]::IsNullOrWhiteSpace($branch) -or [string]::IsNullOrWhiteSpace($commitMsg) -or $files.Count -eq 0) {
    Write-Error "Manifest is missing required fields (build_id, branch, commit_message, files)."
    exit 1
}

Write-Host "=== Deploying build $buildId (branch: $branch, root: $RepoRoot) ===" -ForegroundColor Cyan

# 1. Switch to target branch
git checkout $branch
if ($LASTEXITCODE -ne 0) {
    Write-Error "Failed to checkout branch '$branch'."
    exit $LASTEXITCODE
}

# 2. Verify config.yaml version (for local branch)
if ($branch -eq "local" -and -not [string]::IsNullOrWhiteSpace($version)) {
    $cfgFiles = @(Get-ChildItem -Path $RepoRoot -Filter "config.yaml" -Recurse -Depth 2 -File | Where-Object { $_.DirectoryName -match "_local_bridge$" })
    if ($cfgFiles.Count -eq 0) {
        $cfgFiles = @(Get-ChildItem -Path $RepoRoot -Filter "config.yaml" -Recurse -Depth 2 -File)
    }
    if ($cfgFiles.Count -gt 0) {
        $cfgText = Get-Content -Path $cfgFiles[0].FullName -Raw -Encoding UTF8
        $m = [regex]::Match($cfgText, '(?m)^version:\s*["'']?([^"''\s]+)["'']?')
        if (-not $m.Success) {
            Write-Error "Could not find 'version:' in '$($cfgFiles[0].FullName)'."
            exit 1
        }
        $actualVersion = $m.Groups[1].Value.Trim()
        if ($actualVersion -ne $version.Trim()) {
            Write-Error "config.yaml version ($actualVersion) does not match build_manifest.json ($version). Check that the build archive is extracted."
            exit 1
        }
        Write-Host "Verified config.yaml version: $actualVersion" -ForegroundColor Green
    }
}

# 3. Guard against duplicate deploy of the same build_id
$lastCommitSubject = (git log -n 1 --pretty=%s 2>$null)
if ($lastCommitSubject -and $lastCommitSubject.Contains($buildId)) {
    Write-Warning "Build '$buildId' is already committed in HEAD: $lastCommitSubject"
    exit 0
}

# 4. Verify all manifest files exist on disk
$missing = @()
foreach ($relPath in $files) {
    $fullPath = Join-Path $RepoRoot $relPath
    if (-not (Test-Path -Path $fullPath)) {
        $missing += $relPath
    }
}
if ($missing.Count -gt 0) {
    Write-Error ("Missing files from manifest:`n - " + ($missing -join "`n - "))
    exit 1
}

# 5. Check for uncommitted changes
$statusOut = @(git status --porcelain -- $files)
if ($statusOut.Count -eq 0) {
    Write-Warning "No uncommitted changes in manifest files. Nothing to push."
    exit 0
}

# 6. Stage, commit, and push
git add -- $files
if ($LASTEXITCODE -ne 0) {
    Write-Error "git add failed."
    exit $LASTEXITCODE
}

git commit -m $commitMsg
if ($LASTEXITCODE -ne 0) {
    Write-Error "git commit failed."
    exit $LASTEXITCODE
}

git push origin $branch
if ($LASTEXITCODE -ne 0) {
    Write-Error "git push origin $branch failed."
    exit $LASTEXITCODE
}

Write-Host "Successfully pushed to origin/$branch." -ForegroundColor Green

# 7. Optional post_deploy command
if (-not [string]::IsNullOrWhiteSpace($postDeploy)) {
    Write-Host "Running post_deploy: $postDeploy" -ForegroundColor Yellow
    Invoke-Expression $postDeploy
    if ($LASTEXITCODE -ne 0) {
        Write-Error "post_deploy command failed with exit code $LASTEXITCODE."
        exit $LASTEXITCODE
    }
}
# BUILD_END: bld-20261225T1120Z-3f8b2c4e | deploy_build.ps1 | ASCII-safe PowerShell deploy script with repo root cd
