# Lightweight dispatcher for t3-tools mise tasks (Windows PowerShell)
# Deliberately omits `param(...)` so arbitrary CLI flags (e.g. --hourly, -h)
# pass straight through in $args without PowerShell parameter binding.
$ErrorActionPreference = "Stop"

$repoRoot = if ($env:T3_TOOLS_ROOT) {
    $env:T3_TOOLS_ROOT
} else {
    Split-Path -Parent $PSScriptRoot
}

if (-not (Get-Command mise -ErrorAction SilentlyContinue)) {
    [Console]::Error.WriteLine("t3-tools: 'mise' is required on PATH (https://mise.jdx.dev/).")
    exit 127
}

if (-not $env:T3_TOOLS_CALLER_CWD) {
    $env:T3_TOOLS_CALLER_CWD = (Get-Location).Path
}

function Invoke-MiseTask {
    param(
        [Parameter(Mandatory = $true)][string]$TaskName,
        [string[]]$TaskArgs = @()
    )
    if ($TaskArgs.Count -gt 0) {
        & mise -C $repoRoot run $TaskName -- @TaskArgs
    } else {
        & mise -C $repoRoot run $TaskName
    }
    exit $LASTEXITCODE
}

function Show-Help {
    Write-Output "t3-tools - Dispatcher for mise-managed T3 CLI toolsets"
    Write-Output ""
    Write-Output "Usage:"
    Write-Output "  t3-tools <tool> [action] [args...]   Dispatch to mise task t3-tools:<tool>[:<action>]"
    Write-Output "  t3-tools list                        List available t3-tools tasks"
    Write-Output "  t3-tools run <task> [args...]        Run an explicit mise task in this repo"
    Write-Output "  t3-tools --help                      Show this help and available tasks"
    Write-Output ""
    Write-Output "Examples:"
    Write-Output "  t3-tools usage show"
    Write-Output "  t3-tools usage record"
    Write-Output "  t3-tools usage summary --hourly"
    Write-Output "  t3-tools validate"
    Write-Output ""
    Write-Output "Available tasks:"
    & mise -C $repoRoot tasks ls --no-header
    exit $LASTEXITCODE
}

$tokens = @($args)
if ($tokens.Count -eq 0 -or $tokens[0] -in @("-h", "--help", "help")) {
    Show-Help
}

if ($tokens[0] -eq "list") {
    Invoke-MiseTask -TaskName "t3-tools:list"
}

if ($tokens[0] -eq "run") {
    if ($tokens.Count -lt 2) {
        [Console]::Error.WriteLine("t3-tools: 'run' requires a task name (e.g. t3-tools run t3-tools:usage:show).")
        exit 2
    }
    $explicitTask = $tokens[1]
    $rest = if ($tokens.Count -gt 2) { @($tokens[2..($tokens.Count - 1)]) } else { @() }
    if ($rest.Count -gt 0 -and $rest[0] -eq "--") {
        $rest = if ($rest.Count -gt 1) { @($rest[1..($rest.Count - 1)]) } else { @() }
    }
    Invoke-MiseTask -TaskName $explicitTask -TaskArgs $rest
}

if ($tokens[0] -like "t3-tools:*") {
    $explicitTask = $tokens[0]
    $rest = if ($tokens.Count -gt 1) { @($tokens[1..($tokens.Count - 1)]) } else { @() }
    if ($rest.Count -gt 0 -and $rest[0] -eq "--") {
        $rest = if ($rest.Count -gt 1) { @($rest[1..($rest.Count - 1)]) } else { @() }
    }
    Invoke-MiseTask -TaskName $explicitTask -TaskArgs $rest
}

# Collect leading command segments before the first flag or `--`.
$segments = New-Object System.Collections.Generic.List[string]
$idx = 0
while ($idx -lt $tokens.Count) {
    $tok = [string]$tokens[$idx]
    if ($tok -eq "--") {
        $idx++
        break
    }
    if ($tok.StartsWith("-")) {
        break
    }
    foreach ($part in ($tok -split ":")) {
        if ($part -ne "") {
            $segments.Add($part)
        }
    }
    $idx++
}

$trailingArgs = if ($idx -lt $tokens.Count) { @($tokens[$idx..($tokens.Count - 1)]) } else { @() }

if ($segments.Count -eq 0) {
    Show-Help
}

$taskLines = & mise -C $repoRoot tasks ls --name-only
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}
$available = New-Object System.Collections.Generic.HashSet[string]
foreach ($line in $taskLines) {
    $trimmed = ([string]$line).Trim()
    if ($trimmed) {
        [void]$available.Add($trimmed)
    }
}

$matchedTask = $null
$matchedLen = 0
for ($len = $segments.Count; $len -ge 1; $len--) {
    $candidate = "t3-tools:" + (($segments.GetRange(0, $len)) -join ":")
    if ($available.Contains($candidate)) {
        $matchedTask = $candidate
        $matchedLen = $len
        break
    }
}

if (-not $matchedTask) {
    $cmdText = $segments -join " "
    [Console]::Error.WriteLine("t3-tools: unknown command '$cmdText'. Run 't3-tools list' to see available tasks.")
    exit 2
}

$extraPositional = if ($matchedLen -lt $segments.Count) {
    @($segments.GetRange($matchedLen, $segments.Count - $matchedLen))
} else {
    @()
}
$allTaskArgs = @($extraPositional) + @($trailingArgs)
Invoke-MiseTask -TaskName $matchedTask -TaskArgs $allTaskArgs
