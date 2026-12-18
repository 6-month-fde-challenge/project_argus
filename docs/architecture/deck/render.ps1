param([string]$Pptx, [string]$OutDir)
$ErrorActionPreference = "Stop"
New-Item -ItemType Directory -Force $OutDir | Out-Null
Get-ChildItem $OutDir -Filter *.png | Remove-Item
$pp = New-Object -ComObject PowerPoint.Application
try {
  $deck = $pp.Presentations.Open((Resolve-Path $Pptx).Path, $true, $false, $false)
  $i = 0
  foreach ($sl in $deck.Slides) { $i++; $sl.Export((Join-Path $OutDir ("slide-{0:D2}.png" -f $i)), "PNG", 2000, 1125) }
  $deck.Close()
} finally { $pp.Quit(); [System.Runtime.InteropServices.Marshal]::ReleaseComObject($pp) | Out-Null }
"exported $i slides"
