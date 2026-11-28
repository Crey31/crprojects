# CR Projects - public downloader for Windows PowerShell 5.1+
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
$CatalogUrl = 'https://raw.githubusercontent.com/Crey31/crprojects/main/catalog.json'
$Destination = Join-Path $env:USERPROFILE 'Downloads\CRProjects'

function Get-Projects {
    $catalog = Invoke-RestMethod -Uri ($CatalogUrl + '?t=' + [DateTime]::UtcNow.Ticks) -TimeoutSec 45
    if ($catalog.channel -ne 'crprojects') { throw 'Unexpected catalog.' }
    @($catalog.projects)
}
function Show-Menu {
    Clear-Host
    Write-Host '  C R   /   P R O J E C T S' -ForegroundColor Cyan
    Write-Host '  t.me/crprojects' -ForegroundColor DarkGray
    Write-Host ('  ' + ('-' * 52)) -ForegroundColor DarkGray
    for ($i=0; $i -lt $script:projects.Count; $i++) {
        $item = $script:projects[$i]
        Write-Host ('  [{0,2}] {1}  ({2:N2} MB)' -f ($i+1), $item.name, ($item.size / 1MB))
    }
    Write-Host ('  ' + ('-' * 52)) -ForegroundColor DarkGray
    Write-Host '  1,3,5 - Download selected | A - Download all'
    Write-Host '  I 5   - Description       | R - Refresh | Q - Exit'
    Write-Host "  Folder: $Destination" -ForegroundColor DarkGray
}
function Save-Project($item) {
    $name = [string]$item.name
    $uri = [uri]$item.url
    if ([string]::IsNullOrWhiteSpace($name) -or $name -ne [IO.Path]::GetFileName($name) -or
        $name.IndexOfAny([IO.Path]::GetInvalidFileNameChars()) -ge 0 -or $name -match '[. ]$' -or
        $name -match '^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\.|$)' -or $name -in @('.','..')) {
        throw 'Unsafe file name.'
    }
    if ($uri.Scheme -ne 'https' -or $uri.Host -ne 'github.com' -or
        -not $uri.AbsolutePath.StartsWith('/Crey31/crprojects/releases/download/projects/', [StringComparison]::Ordinal)) {
        throw 'Unexpected download URL.'
    }
    if ($item.sha256 -notmatch '^[0-9a-fA-F]{64}$') { throw 'Invalid SHA-256.' }
    New-Item -ItemType Directory -Path $Destination -Force | Out-Null
    $target = Join-Path $Destination $name
    if (Test-Path -LiteralPath $target) {
        if ((Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash -eq $item.sha256) {
            Write-Host "  Already downloaded: $name" -ForegroundColor Green
            return $true
        }
        $answer = Read-Host "  $name already exists with different content. Replace? [y/N]"
        if ($answer -ne 'y') { return $false }
    }
    $temp = Join-Path $Destination ([Guid]::NewGuid().ToString() + '.part')
    try {
        Write-Host "  Downloading $name ..." -ForegroundColor Cyan
        Invoke-WebRequest -Uri $uri -UseBasicParsing -OutFile $temp -TimeoutSec 1800
        if ((Get-Item -LiteralPath $temp).Length -ne [long]$item.size -or
            (Get-FileHash -LiteralPath $temp -Algorithm SHA256).Hash -ne $item.sha256) {
            throw 'File verification failed.'
        }
        Move-Item -LiteralPath $temp -Destination $target -Force
        Write-Host "  Saved: $name" -ForegroundColor Green
        return $true
    } finally {
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force }
    }
}
try { $script:projects = @(Get-Projects) } catch {
    Write-Host "Catalog unavailable: $($_.Exception.Message)" -ForegroundColor Red
    return
}
while ($true) {
    Show-Menu
    $choice = (Read-Host '  Select').Trim()
    if ($choice -eq 'q') { break }
    if ($choice -eq 'r') {
        try { $script:projects = @(Get-Projects) } catch { Write-Warning $_.Exception.Message; Read-Host 'Enter' | Out-Null }
        continue
    }
    if ($choice -match '^i\s+(\d+)$') {
        $n = 0
        if ([int]::TryParse($Matches[1], [ref]$n) -and $n -ge 1 -and $n -le $script:projects.Count) {
            $item = $script:projects[$n-1]
            Write-Host "`n$($item.name)" -ForegroundColor Cyan
            Write-Host $item.description
            Write-Host "`n$($item.telegram_url)" -ForegroundColor DarkGray
        } else { Write-Warning 'Unknown project.' }
        Read-Host 'Enter to return' | Out-Null
        continue
    }
    $selection = @()
    if ($choice -eq 'a') { $selection = @($script:projects) }
    elseif ($choice -match '^\d+(\s*[, ]\s*\d+)*$') {
        $valid = $true
        foreach ($part in ($choice -split '[,\s]+' | Select-Object -Unique)) {
            $n = 0
            if (-not [int]::TryParse($part, [ref]$n) -or $n -lt 1 -or $n -gt $script:projects.Count) { $valid = $false; break }
            $selection += $script:projects[$n-1]
        }
        if (-not $valid) { $selection = @() }
    }
    if (-not $selection.Count) { Write-Warning 'Nothing selected.' }
    $hasSavedFiles = $false
    foreach ($item in $selection) {
        try {
            if (Save-Project $item) { $hasSavedFiles = $true }
        } catch { Write-Warning "$($item.name): $($_.Exception.Message)" }
    }
    if ($hasSavedFiles) {
        try {
            Invoke-Item -LiteralPath $Destination -ErrorAction Stop
        } catch { Write-Warning "Could not open download folder: $($_.Exception.Message)" }
    }
    Read-Host 'Enter to return' | Out-Null
}
