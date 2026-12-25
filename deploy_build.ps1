# FILE_BUILD: bld-20261225T1150Z-4d2e9b1a | deploy_build.ps1
[CmdletBinding()]
param(
    [string]$ManifestPath = "build_manifest.json"
)

$ErrorActionPreference = "Stop"

function Fail([string]$Msg, [int]$Code = 1) {
    Write-Host "ERROR: $Msg" -ForegroundColor Red
    exit $Code
}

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
    Fail "Directory '$RepoRoot' is not a Git repository root (.git not found)."
}

# 0. Auto-detect and extract *bld-*.zip in repo root (if present)
$ArchiveFile = $null
$archCandidates = @(Get-ChildItem -Path $RepoRoot -Filter "*bld-*.zip" -File)
if ($archCandidates.Count -gt 1) {
    $names = ($archCandidates | ForEach-Object { $_.Name }) -join ", "
    Fail "Multiple build archives found in '$RepoRoot': $names. Leave only one *bld-*.zip archive."
}
if ($archCandidates.Count -eq 1) {
    $ArchiveFile = $archCandidates[0]
    Write-Host "=== Found build archive: $($ArchiveFile.Name) ===" -ForegroundColor Cyan
    $TempExtract = Join-Path ([System.IO.Path]::GetTempPath()) ("deploy_bld_" + [guid]::NewGuid().ToString("N"))
    try {
        New-Item -ItemType Directory -Path $TempExtract -Force | Out-Null
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [System.IO.Compression.ZipFile]::ExtractToDirectory($ArchiveFile.FullName, $TempExtract)

        $tempManifestPath = Join-Path $TempExtract "build_manifest.json"
        if (-not (Test-Path -Path $tempManifestPath)) {
            Fail "Archive '$($ArchiveFile.Name)' does not contain build_manifest.json."
        }
        $tempManifest = (Get-Content -Path $tempManifestPath -Raw -Encoding UTF8) | ConvertFrom-Json
        $archBuildId = [string]$tempManifest.build_id
        $archBranch = [string]$tempManifest.branch
        $archCommitMsg = [string]$tempManifest.commit_message
        $archFiles = @($tempManifest.files | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) })
        if ([string]::IsNullOrWhiteSpace($archBuildId) -or [string]::IsNullOrWhiteSpace($archBranch) -or [string]::IsNullOrWhiteSpace($archCommitMsg) -or $archFiles.Count -eq 0) {
            Fail "build_manifest.json inside '$($ArchiveFile.Name)' is missing required fields."
        }

        $headSubject = (git log -n 1 --pretty=%s 2>$null)
        if ($headSubject -and $headSubject.Contains($archBuildId)) {
            Write-Warning "Build '$archBuildId' from '$($ArchiveFile.Name)' is already committed in HEAD: $headSubject"
            exit 0
        }

        $missingInZip = @()
        foreach ($relPath in $archFiles) {
            $srcPath = Join-Path $TempExtract $relPath
            if (-not (Test-Path -Path $srcPath)) {
                $missingInZip += $relPath
            }
        }
        if ($missingInZip.Count -gt 0) {
            Fail ("Archive '$($ArchiveFile.Name)' is missing manifest files:`n - " + ($missingInZip -join "`n - "))
        }

        git checkout $archBranch
        if ($LASTEXITCODE -ne 0) {
            Fail "Failed to checkout branch '$archBranch'." $LASTEXITCODE
        }

        $extractedFiles = @(Get-ChildItem -Path $TempExtract -Recurse -File)
        foreach ($ef in $extractedFiles) {
            $rel = $ef.FullName.Substring($TempExtract.Length).TrimStart('\', '/')
            $dst = Join-Path $RepoRoot $rel
            $dstDir = Split-Path -Path $dst -Parent
            if (-not (Test-Path -Path $dstDir)) {
                New-Item -ItemType Directory -Path $dstDir -Force | Out-Null
            }
            Copy-Item -Path $ef.FullName -Destination $dst -Force
        }
        Write-Host "Extracted $($extractedFiles.Count) files from '$($ArchiveFile.Name)'." -ForegroundColor Green
    } catch {
        Fail "Failed to extract or validate '$($ArchiveFile.Name)': $_"
    } finally {
        if (Test-Path -Path $TempExtract) {
            Remove-Item -Path $TempExtract -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

$FullManifestPath = if ([System.IO.Path]::IsPathRooted($ManifestPath)) {
    $ManifestPath
} else {
    Join-Path $RepoRoot $ManifestPath
}

if (-not (Test-Path -Path $FullManifestPath)) {
    Fail "Manifest file '$FullManifestPath' not found."
}

try {
    $manifestRaw = Get-Content -Path $FullManifestPath -Raw -Encoding UTF8
    $manifest = $manifestRaw | ConvertFrom-Json
} catch {
    Fail "Failed to read or parse JSON in '$FullManifestPath': $_"
}

$buildId = [string]$manifest.build_id
$version = [string]$manifest.version
$branch = [string]$manifest.branch
$commitMsg = [string]$manifest.commit_message
$postDeploy = [string]$manifest.post_deploy
$files = @($manifest.files | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) })

if ([string]::IsNullOrWhiteSpace($buildId) -or [string]::IsNullOrWhiteSpace($branch) -or [string]::IsNullOrWhiteSpace($commitMsg) -or $files.Count -eq 0) {
    Fail "Manifest is missing required fields (build_id, branch, commit_message, files)."
}

Write-Host "=== Deploying build $buildId (branch: $branch, root: $RepoRoot) ===" -ForegroundColor Cyan

# 1. Switch to target branch
git checkout $branch
if ($LASTEXITCODE -ne 0) {
    Fail "Failed to checkout branch '$branch'." $LASTEXITCODE
}

# 2. Verify config.yaml version (for local branch when version is specified)
if ($branch -eq "local" -and -not [string]::IsNullOrWhiteSpace($version)) {
    $cfgFiles = @(Get-ChildItem -Path $RepoRoot -Filter "config.yaml" -Recurse -Depth 2 -File | Where-Object { $_.DirectoryName -match "_local_bridge$" })
    if ($cfgFiles.Count -eq 0) {
        $cfgFiles = @(Get-ChildItem -Path $RepoRoot -Filter "config.yaml" -Recurse -Depth 2 -File)
    }
    if ($cfgFiles.Count -gt 0) {
        $cfgText = Get-Content -Path $cfgFiles[0].FullName -Raw -Encoding UTF8
        $m = [regex]::Match($cfgText, '(?m)^version:\s*["'']?([^"''\s]+)["'']?')
        if (-not $m.Success) {
            Fail "Could not find 'version:' in '$($cfgFiles[0].FullName)'."
        }
        $actualVersion = $m.Groups[1].Value.Trim()
        if ($actualVersion -ne $version.Trim()) {
            Fail "config.yaml version ($actualVersion) does not match build_manifest.json ($version). Check that the build archive is extracted."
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
    Fail ("Missing files from manifest:`n - " + ($missing -join "`n - "))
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
    Fail "git add failed." $LASTEXITCODE
}

git commit -m $commitMsg
if ($LASTEXITCODE -ne 0) {
    Fail "git commit failed." $LASTEXITCODE
}

git push origin $branch
if ($LASTEXITCODE -ne 0) {
    Fail "git push origin $branch failed." $LASTEXITCODE
}

Write-Host "Successfully pushed to origin/$branch." -ForegroundColor Green

# 7. Remove processed archive after successful push
if ($ArchiveFile -and (Test-Path -Path $ArchiveFile.FullName)) {
    Remove-Item -Path $ArchiveFile.FullName -Force -ErrorAction SilentlyContinue
    Write-Host "Removed processed archive: $($ArchiveFile.Name)" -ForegroundColor Green
}

# 8. Optional post_deploy command
if (-not [string]::IsNullOrWhiteSpace($postDeploy)) {
    Write-Host "Running post_deploy: $postDeploy" -ForegroundColor Yellow
    Invoke-Expression $postDeploy
    if ($LASTEXITCODE -ne 0) {
        Fail "post_deploy command failed with exit code $LASTEXITCODE." $LASTEXITCODE
    }
}
# BUILD_END: bld-20261225T1150Z-4d2e9b1a | deploy_build.ps1 | replace Write-Error with clean Fail helper and support empty version for infra builds
