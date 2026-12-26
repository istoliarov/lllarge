param([Parameter(Mandatory)][string]$OutputPath)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Drawing

# Tk 8.6 cannot resample fractional scales smoothly. Pack the common Windows
# sizes into one PNG below PyInstaller's 760 x 480 automatic resize threshold.
$output = [IO.Path]::GetFullPath($OutputPath)
$null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($output))
$icon = [Drawing.Image]::FromFile((Resolve-Path "$PSScriptRoot\..\assets\lllarge-icon.png").Path)
$atlas = [Drawing.Bitmap]::new(720, 480)
$graphics = [Drawing.Graphics]::FromImage($atlas)
try {
    $graphics.InterpolationMode = [Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $graphics.PixelOffsetMode = [Drawing.Drawing2D.PixelOffsetMode]::Half
    $regions = @()
    $y = 0
    foreach ($row in @(@(300, 250, 200), @(225, 175, 150, 125, 100))) {
        $x = 0
        foreach ($percent in $row) {
            $size = [int][Math]::Round(90 * $percent / 100)
            if ($x + $size -gt $atlas.Width -or $y + $size -gt $atlas.Height) {
                throw "Splash logo outside the sheet"
            }
            $graphics.DrawImage($icon, [Drawing.Rectangle]::new($x, $y, $size, $size))
            $regions += "{$percent $x $y $size}"
            $x += $size
        }
        $y += [int][Math]::Round(90 * $row[0] / 100)
    }
    $atlas.Save($output, [Drawing.Imaging.ImageFormat]::Png)
    [IO.File]::WriteAllText("$output.regions", ($regions -join ' '), [Text.Encoding]::ASCII)
} finally {
    $graphics.Dispose()
    $atlas.Dispose()
    $icon.Dispose()
}
