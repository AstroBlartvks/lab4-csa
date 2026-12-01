[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateNotNullOrEmpty()]
    [string]$InputFile,
    [switch]$TraceTicks
)

$ErrorActionPreference = 'Stop'
$projectDir = Split-Path -Parent $PSScriptRoot
$binDir = Join-Path $PSScriptRoot 'bin'
$logDir = Join-Path $PSScriptRoot 'logs'
$dumpDir = Join-Path $PSScriptRoot 'dump'
$sourceFile = Join-Path $PSScriptRoot 'main.fth'
$binaryFile = Join-Path $binDir 'main.bin'
$logFile = Join-Path $logDir 'main.log'
$dumpFile = Join-Path $dumpDir 'memory.txt'
$diskFile = Join-Path $projectDir 'disk.disk'
$translator = Join-Path $projectDir 'translator.py'
$machine = Join-Path $projectDir 'machine.py'

$inputArg = '--interactive'
if ($PSBoundParameters.ContainsKey('InputFile')) {
    if (-not (Test-Path -LiteralPath $InputFile -PathType Leaf)) {
        throw "Input file not found: $InputFile"
    }
    $inputArg = (Resolve-Path -LiteralPath $InputFile).ProviderPath
}

$translatorArgs = @()
$traceArgs = @()
if (-not $TraceTicks) {
    $translatorArgs += '--symbols'
    $traceArgs += @('--trace-instructions', '--symbols', "${binaryFile}.symbols.json")
}

New-Item -ItemType Directory -Path $binDir -Force | Out-Null
& python -B $translator $sourceFile $binaryFile @translatorArgs
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

New-Item -ItemType Directory -Path $logDir, $dumpDir -Force | Out-Null
& python -B $machine $binaryFile $inputArg --log-file $logFile @traceArgs --dump $dumpFile --disk $diskFile
exit $LASTEXITCODE
