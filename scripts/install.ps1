<#
.SYNOPSIS
    Optionally installs t3-tools launcher shims, Agent Skills junctions, and/or global mise task includes.

.EXAMPLE
    .\scripts\install.ps1 -InstallBin -InstallSkills -DryRun
    .\scripts\install.ps1 -InstallBin -InstallSkills
    .\scripts\install.ps1 -InstallMiseGlobal
    .\scripts\install.ps1 -Uninstall -InstallBin -InstallSkills -InstallMiseGlobal
#>
[CmdletBinding()]
param(
    [switch]$InstallBin,
    [switch]$InstallSkills,
    [switch]$CopySkills,
    [switch]$InstallMiseGlobal,
    [switch]$All,
    [switch]$Uninstall,
    [switch]$DryRun,
    [string]$BinDir = (Join-Path $HOME ".local\bin"),
    [string[]]$SkillsDirs = @(),
    [string]$MiseGlobalConfig = (Join-Path $HOME ".config\mise\config.toml")
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot

if ($SkillsDirs.Count -eq 0) {
    $detected = New-Object System.Collections.Generic.List[string]
    $defaultAgentsDir = Join-Path $HOME ".agents\skills"
    $detected.Add($defaultAgentsDir)
    foreach ($candidate in @(
        (Join-Path $HOME ".claude\skills"),
        (Join-Path $HOME ".codex\skills"),
        (Join-Path $HOME ".gemini\config\skills")
    )) {
        if (Test-Path $candidate) {
            $detected.Add($candidate)
        }
    }
    $SkillsDirs = $detected.ToArray()
}

if ($All) {
    $InstallBin = $true
    $InstallSkills = $true
    $InstallMiseGlobal = $true
}

if (-not ($InstallBin -or $InstallSkills -or $InstallMiseGlobal)) {
    Write-Host "Nothing selected. Specify one or more of: -InstallBin, -InstallSkills, -InstallMiseGlobal, -All (add -DryRun to preview, -Uninstall to remove)."
    exit 0
}

function Write-Action([string]$Message) {
    if ($DryRun) {
        Write-Host "[dry-run] $Message"
    } else {
        Write-Host $Message
    }
}

if ($InstallBin) {
    $cmdShim = Join-Path $BinDir "t3-tools.cmd"
    $shShim = Join-Path $BinDir "t3-tools"
    if ($Uninstall) {
        foreach ($target in @($cmdShim, $shShim)) {
            if (Test-Path $target) {
                Write-Action "Remove $target"
                if (-not $DryRun) { Remove-Item -Force $target }
            }
        }
    } else {
        Write-Action "Install shims into $BinDir -> $repoRoot\bin"
        if (-not $DryRun) {
            New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
            $cmdContent = "@echo off`r`nsetlocal`r`nif not defined T3_TOOLS_CALLER_CWD set `"T3_TOOLS_CALLER_CWD=%CD%`"`r`nset `"T3_TOOLS_ROOT=$repoRoot`"`r`ncall `"$repoRoot\bin\t3-tools.cmd`" %*`r`nexit /b %ERRORLEVEL%`r`n"
            Set-Content -Path $cmdShim -Value $cmdContent -Encoding ASCII -NoNewline

            $posixRoot = ($repoRoot -replace '\\', '/')
            $shContent = "#!/usr/bin/env sh`nexport T3_TOOLS_ROOT=`"$posixRoot`"`nexec `"$posixRoot/bin/t3-tools`" `"`$@`"`n"
            Set-Content -Path $shShim -Value $shContent -Encoding UTF8 -NoNewline
        }
        $pathEntries = ($env:PATH -split ';') | ForEach-Object { $_.TrimEnd('\') }
        if ($pathEntries -notcontains $BinDir.TrimEnd('\')) {
            Write-Warning "$BinDir is not currently on PATH. Add it to your user PATH to run 't3-tools' globally."
        }
    }
}

if ($InstallSkills) {
    $skillsSrc = Join-Path $repoRoot "skills"
    $skillFolders = Get-ChildItem -Directory $skillsSrc
    foreach ($destRoot in $SkillsDirs) {
        foreach ($skill in $skillFolders) {
            $linkPath = Join-Path $destRoot $skill.Name
            if ($Uninstall) {
                if (Test-Path $linkPath) {
                    $item = Get-Item -Force $linkPath
                    if ($item.LinkType -in @("Junction", "SymbolicLink")) {
                        Write-Action "Remove skill link $linkPath"
                        if (-not $DryRun) { $item.Delete() }
                    } else {
                        Write-Warning "Skipping non-link directory $linkPath"
                    }
                }
            } else {
                $verb = if ($CopySkills) { "Copy" } else { "Link" }
                Write-Action "$verb skill $($skill.Name): $linkPath -> $($skill.FullName)"
                if (-not $DryRun) {
                    New-Item -ItemType Directory -Force -Path $destRoot | Out-Null
                    if (Test-Path $linkPath) {
                        $existing = Get-Item -Force $linkPath
                        if ($existing.LinkType -in @("Junction", "SymbolicLink")) {
                            $existing.Delete()
                        } elseif ($CopySkills) {
                            Remove-Item -Recurse -Force $linkPath
                        } else {
                            throw "Refusing to overwrite existing non-link directory: $linkPath"
                        }
                    }
                    if ($CopySkills) {
                        Copy-Item -Recurse -Force -Path $skill.FullName -Destination $linkPath
                    } else {
                        New-Item -ItemType Junction -Path $linkPath -Target $skill.FullName | Out-Null
                    }
                }
            }
        }
    }
}

if ($InstallMiseGlobal) {
    $includeGlob = (($repoRoot -replace '\\', '/') + "/tools/*/mise.tasks.toml")
    $entryLine = "  `"$includeGlob`", # t3-tools-managed"
    if ($Uninstall) {
        if (Test-Path $MiseGlobalConfig) {
            Write-Action "Remove t3-tools include from $MiseGlobalConfig"
            if (-not $DryRun) {
                $lines = Get-Content $MiseGlobalConfig
                $filtered = $lines | Where-Object { $_ -notmatch "# t3-tools-managed" }
                Set-Content -Path $MiseGlobalConfig -Value $filtered -Encoding UTF8
            }
        }
    } else {
        Write-Action "Include '$includeGlob' in $MiseGlobalConfig"
        if (-not $DryRun) {
            $configDir = Split-Path -Parent $MiseGlobalConfig
            New-Item -ItemType Directory -Force -Path $configDir | Out-Null
            if (-not (Test-Path $MiseGlobalConfig)) {
                $initial = "[task_config]`nincludes = [`n$entryLine`n]`n"
                Set-Content -Path $MiseGlobalConfig -Value $initial -Encoding UTF8
            } else {
                $raw = Get-Content -Raw $MiseGlobalConfig
                if ($raw -match [regex]::Escape($includeGlob)) {
                    Write-Host "Already present in $MiseGlobalConfig"
                } elseif ($raw -match "(?ms)\[task_config\].*?includes\s*=\s*\[") {
                    $updated = [regex]::Replace(
                        $raw,
                        "(?ms)(\[task_config\].*?includes\s*=\s*\[)",
                        "`$1`n$entryLine",
                        1
                    )
                    Set-Content -Path $MiseGlobalConfig -Value $updated -Encoding UTF8 -NoNewline
                } else {
                    $append = "`n[task_config]`nincludes = [`n$entryLine`n]`n"
                    Add-Content -Path $MiseGlobalConfig -Value $append -Encoding UTF8
                }
            }
        }
    }
}
