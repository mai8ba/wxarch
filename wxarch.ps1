# Pass URLs as arguments to Python directly. Do not construct a cmd.exe command.
$python = $env:WXARCH_PYTHON
if (-not $python) {
    $localPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    $python = if (Test-Path -LiteralPath $localPython -PathType Leaf) { $localPython } else { 'python.exe' }
}
$previous = @{}
foreach ($name in @('PYTHONPATH', 'PYTHONSAFEPATH', 'OPENBLAS_NUM_THREADS')) {
    $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
try {
    $ErrorActionPreference = 'Stop'
    $env:PYTHONSAFEPATH = '1'
    $env:PYTHONPATH = $PSScriptRoot
    if ($previous['PYTHONPATH']) { $env:PYTHONPATH += [IO.Path]::PathSeparator + $previous['PYTHONPATH'] }
    if (-not $env:OPENBLAS_NUM_THREADS) { $env:OPENBLAS_NUM_THREADS = '1' }
    & $python -B -X utf8 -m wxarch @args
    $code = $LASTEXITCODE
} finally {
    foreach ($item in $previous.GetEnumerator()) {
        if ($null -eq $item.Value) {
            Remove-Item -LiteralPath ('Env:' + $item.Key) -ErrorAction SilentlyContinue
        } else {
            [Environment]::SetEnvironmentVariable($item.Key, $item.Value, 'Process')
        }
    }
}
exit $code
