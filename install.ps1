# Atlas Music installer for Windows.
#
#   irm https://raw.githubusercontent.com/al-nezad/atlas-music/main/install.ps1 | iex
#
# Finds the latest GitHub release, downloads AtlasMusic-Setup.exe, checks it against the release's
# SHA256SUMS.txt, installs it for the current user (no admin) and starts Atlas Music.
# Set $env:ATLAS_DRY_RUN = '1' to only resolve the release and print what would happen.

& {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is very slow with the progress bar on PS 5.1
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    $repo = 'al-nezad/atlas-music'
    $setupName = 'AtlasMusic-Setup.exe'
    $headers = @{ 'User-Agent' = 'AtlasMusic-install'; 'Accept' = 'application/vnd.github+json' }

    function Say($msg) { Write-Host "  $msg" }
    function Fail($msg) { Write-Host "  Atlas Music install failed: $msg" -ForegroundColor Red; throw $msg }

    Write-Host ''
    Write-Host '  Atlas Music installer' -ForegroundColor Cyan

    if ([Environment]::OSVersion.Platform -ne 'Win32NT') { Fail 'this script is for Windows. On macOS/Linux use install.sh.' }
    if ([Environment]::OSVersion.Version.Major -lt 10) { Fail 'Windows 10 or 11 is required.' }
    if (-not [Environment]::Is64BitOperatingSystem) { Fail 'a 64-bit Windows is required.' }

    Say 'Finding the latest release...'
    $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/$repo/releases/latest" -Headers $headers
    $setup = $rel.assets | Where-Object { $_.name -eq $setupName } | Select-Object -First 1
    $sums = $rel.assets | Where-Object { $_.name -eq 'SHA256SUMS.txt' } | Select-Object -First 1
    if (-not $setup) { Fail "release $($rel.tag_name) has no $setupName." }
    if (-not $sums) { Fail "release $($rel.tag_name) has no SHA256SUMS.txt." }
    Say "Latest version: $($rel.tag_name)"

    if ($env:ATLAS_DRY_RUN -eq '1') {
        Say "Dry run: would download $($setup.browser_download_url)"
        Say "Dry run: would verify against $($sums.browser_download_url), then install for this user."
        return
    }

    $dir = Join-Path ([IO.Path]::GetTempPath()) ('AtlasMusic-install-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $dir | Out-Null
    try {
        $exe = Join-Path $dir $setupName
        Say "Downloading $setupName ($([math]::Round($setup.size / 1MB, 1)) MB)..."
        Invoke-WebRequest -Uri $setup.browser_download_url -OutFile $exe -Headers @{ 'User-Agent' = 'AtlasMusic-install' } -UseBasicParsing
        $sumText = (Invoke-WebRequest -Uri $sums.browser_download_url -Headers @{ 'User-Agent' = 'AtlasMusic-install' } -UseBasicParsing).Content
        if ($sumText -is [byte[]]) { $sumText = [Text.Encoding]::UTF8.GetString($sumText) }

        $expected = $null
        foreach ($line in ($sumText -split "`r?`n")) {
            $parts = $line.Trim().TrimStart([char]0xFEFF) -split '\s+'
            if ($parts.Count -ge 2 -and $parts[-1] -eq $setupName) { $expected = $parts[0].ToLower() }
        }
        if (-not $expected) { Fail "SHA256SUMS.txt has no entry for $setupName." }
        $actual = (Get-FileHash -Path $exe -Algorithm SHA256).Hash.ToLower()
        if ($actual -ne $expected) { Fail "checksum mismatch (expected $expected, got $actual). Nothing was installed." }
        Say 'Checksum OK.'

        Get-Process AtlasMusic -ErrorAction SilentlyContinue | ForEach-Object {
            Say 'Closing the running Atlas Music...'
            $_ | Stop-Process -Force
        }

        Say 'Installing (no admin needed)...'
        $p = Start-Process -FilePath $exe -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/CURRENTUSER' -Wait -PassThru
        if ($p.ExitCode -ne 0) { Fail "the installer exited with code $($p.ExitCode)." }

        $app = Join-Path $env:LOCALAPPDATA 'Programs\AtlasMusic\AtlasMusic.exe'
        if (-not (Test-Path $app)) { Fail "AtlasMusic.exe was not found at $app after install." }
        Say "Installed $($rel.tag_name) to $(Split-Path $app)"
        Start-Process -FilePath $app -WorkingDirectory (Split-Path $app)
        Write-Host '  Atlas Music is running. Find it in the Start menu or the tray.' -ForegroundColor Green
        Write-Host ''
    }
    finally {
        Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
