# OCR only on the temporary files supplied by wxarch. No clipboard or screen APIs.
param([Parameter(Mandatory=$true)][string]$Folder, [string]$Language = 'zh-Hans-CN')
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStreamWithContentType,Windows.Storage.Streams,ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapTransform,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language,Windows.Foundation,ContentType=WindowsRuntime]
$async = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq "AsTask" -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation' + [char]96 + '1'
} | Select-Object -First 1
function Wait-OcrOperation([object]$op, [type]$type) {
    $job = $async.MakeGenericMethod($type).Invoke($null, @($op))
    return $job.GetAwaiter().GetResult()
}
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new($Language))
if (-not $engine) { throw 'OCR language is unavailable' }
$max = [Math]::Min(3200, [int][Windows.Media.Ocr.OcrEngine]::MaxImageDimension)
$step = $max - 192
foreach ($item in Get-ChildItem -LiteralPath $Folder -File -Filter '*.img') {
    if ($item.Name -notmatch '^\d+\.img$' -or $item.LinkType) { continue }
    $stream = $null
    try {
        $file = Wait-OcrOperation ([Windows.Storage.StorageFile]::GetFileFromPathAsync($item.FullName)) ([Windows.Storage.StorageFile])
        $stream = Wait-OcrOperation ($file.OpenReadAsync()) ([Windows.Storage.Streams.IRandomAccessStreamWithContentType])
        $decoder = Wait-OcrOperation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $width = [int]$decoder.PixelWidth
        $height = [int]$decoder.PixelHeight
        if ($width -lt 1 -or $height -lt 1 -or ([long]$width * $height) -gt 50000000 -or $height -gt 80000 -or $width -gt 80000) { throw 'size' }
        $lines = [System.Collections.Generic.List[object]]::new()
        for ($y = 0; $y -lt $height; $y += $step) {
            for ($x = 0; $x -lt $width; $x += $step) {
                $bounds = [Windows.Graphics.Imaging.BitmapBounds]::new()
                $bounds.X = [Math]::Max(0, $x - 96)
                $bounds.Y = [Math]::Max(0, $y - 96)
                $bounds.Width = [Math]::Min($width, $x + $step + 96) - $bounds.X
                $bounds.Height = [Math]::Min($height, $y + $step + 96) - $bounds.Y
                $transform = [Windows.Graphics.Imaging.BitmapTransform]::new()
                $transform.Bounds = $bounds
                $op = $decoder.GetSoftwareBitmapAsync([Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
                        [Windows.Graphics.Imaging.BitmapAlphaMode]::Ignore, $transform,
                        [Windows.Graphics.Imaging.ExifOrientationMode]::IgnoreExifOrientation,
                        [Windows.Graphics.Imaging.ColorManagementMode]::DoNotColorManage)
                $bitmap = Wait-OcrOperation $op ([Windows.Graphics.Imaging.SoftwareBitmap])
                try {
                    $result = Wait-OcrOperation ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
                    foreach ($line in $result.Lines) {
                        if ($line.Words.Count -lt 1) { continue }
                        $box = @($line.Words[0].BoundingRect)[0]
                        $left = [int]($bounds.X + $box.X)
                        $top = [int]($bounds.Y + $box.Y)
                        $cy = $top + $box.Height / 2
                        if ($cy -ge $y -and $cy -lt $y + $step -and $left -ge $x -and $left -lt $x + $step) {
                            $lines.Add(@{x=$left; y=$top; text=$line.Text})
                        }
                    }
                } finally { $bitmap.Dispose() }
            }
        }
        $data = @{width=$width; height=$height; lines=$lines.ToArray()}
    } catch {
        $data = @{error='decode_or_recognize'}
        if ($env:WXARCH_OCR_TEST -eq '1') { Write-Warning ($_.Exception.Message + ' / ' + $_.InvocationInfo.ScriptLineNumber) }
    } finally { if ($stream) { $stream.Dispose() } }
    $json = ConvertTo-Json -InputObject $data -Depth 6 -Compress
    [IO.File]::WriteAllText($item.FullName + '.json', $json, [Text.UTF8Encoding]::new($false))
}
