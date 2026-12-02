# Forward all pipeline arguments unchanged, including --resume and --record-logout.
param(
    [Parameter(Mandatory = $true)]
    [string] $Python,

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $PipelineArguments
)

$ErrorActionPreference = 'Stop'
# PowerShell 7.3+ must preserve planned handoff exit code 3 as a native result.
$PSNativeCommandUseErrorActionPreference = $false
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $OutputEncoding

try {
    if (-not [System.IO.Path]::IsPathRooted($Python) -or -not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        throw 'Python executable must be an existing absolute path.'
    }
    & $Python (Join-Path $PSScriptRoot 'pansuan_pipeline.py') @PipelineArguments
    $pipelineExitCode = $LASTEXITCODE
    exit $pipelineExitCode
}
catch {
    [Console]::Error.WriteLine('Pipeline launcher failed. Verify the Python executable and pipeline dependencies.')
    exit 2
}
