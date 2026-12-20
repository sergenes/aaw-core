# Agents At Work Core shell integration for PowerShell. Loaded by a line in the profile:
#   aaw shell-init | Out-String | Invoke-Expression
#
# Typing claude, codex, gemini, grok, copilot, agy or scoot in a folder starts a bridged session and
# shows it here, so the app and the phone follow along. What shell_integration.sh is for
# bash and zsh.

# Invoke-AawAgent AGENT PROGRAM ARGUMENTS PIPED: starts (or finds) the bridged session for
# this folder and attaches to it. The plain program runs instead when it was given
# arguments (`aaw start` cannot pass them on), when its output goes somewhere else, inside
# a session that is bridged already, and when the host is off or not linked.
function global:Invoke-AawAgent {
    param([string]$Agent, [string]$Program, [object[]]$Rest, [bool]$Piped)
    # The program file itself: Get-Command by name alone would find the function below.
    $real = Get-Command $Program -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $real) {
        Write-Error "$Program is not installed, or not on PATH."
        return
    }
    $state = if ($env:AAW_STATE_DIR) { $env:AAW_STATE_DIR } else { Join-Path $HOME ".aaw" }
    $bridge = ($Rest.Count -eq 0) -and (-not $Piped) -and (-not $env:AAW_PROJECT) -and
        (-not [Console]::IsOutputRedirected) -and (-not [Console]::IsInputRedirected) -and
        (Test-Path (Join-Path $state "enabled")) -and
        [bool](Get-Command aaw -CommandType Application -ErrorAction SilentlyContinue)
    if ($bridge) {
        $folder = (Get-Location -PSProvider FileSystem).ProviderPath
        # The host decides the session's id, and says so only when the session is up.
        $id = & aaw start $folder --agent $Agent --porcelain 2>$null
        if ($LASTEXITCODE -eq 0 -and $id) {
            & aaw start $folder --agent $Agent --yes
            return
        }
    }
    & $real.Source @Rest
}

function global:claude { Invoke-AawAgent claude claude $args ($MyInvocation.PipelinePosition -lt $MyInvocation.PipelineLength) }
function global:codex { Invoke-AawAgent codex codex $args ($MyInvocation.PipelinePosition -lt $MyInvocation.PipelineLength) }
function global:gemini { Invoke-AawAgent gemini gemini $args ($MyInvocation.PipelinePosition -lt $MyInvocation.PipelineLength) }
function global:grok { Invoke-AawAgent grok grok $args ($MyInvocation.PipelinePosition -lt $MyInvocation.PipelineLength) }
function global:copilot { Invoke-AawAgent copilot copilot $args ($MyInvocation.PipelinePosition -lt $MyInvocation.PipelineLength) }
# Antigravity CLI: bridged only bare, as for every program here; `agy models` or `agy -p` reach it untouched.
function global:agy { Invoke-AawAgent antigravity agy $args ($MyInvocation.PipelinePosition -lt $MyInvocation.PipelineLength) }
function global:scoot { Invoke-AawAgent scoot scoot $args ($MyInvocation.PipelinePosition -lt $MyInvocation.PipelineLength) }
