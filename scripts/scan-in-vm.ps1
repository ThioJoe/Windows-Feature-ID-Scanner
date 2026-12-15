# scan-in-vm.ps1
# Builds a Windows 11 virtual machine at a chosen build, entirely from Microsoft's own servers, and runs the feature scan inside it.
# Used by the VM scanner workflow on an x64 runner, which can run Hyper-V virtual machines.
#
#   1. Base image: the newest Windows 11 image from the Media Creation Tool's catalogs (products.cab, which lists the image files on
#      Microsoft's servers with their hashes) that the target version can be reached from. The tool's link still points to a 24H2
#      catalog from June 2025; the tool then asks Windows Update's metadata service for the current one, as this script does too.
#      The image is applied to a virtual disk, and the VM boots from it without the setup screens (unattend.xml).
#      The catalogs have no image of 26H1, a separate Windows core for new devices: its VM starts from the installation image of the
#      whole build Windows Update gives a device in Release Preview 26H1, which is 26H1's base build (28000.1), made as an Insider
#      build's VM is (Get-InsiderImage, see 3), and then gets its target cumulative update as the other versions do. A released
#      build's update has no app packages, so the apps the edition comes with are those of the Beta (26H1) channel's build.
#   2. The target cumulative update, from the Microsoft Update Catalog, is installed inside the running VM with DISM, the way Microsoft
#      documents for cumulative updates that come with checkpoint updates. Windows 11 24H2, 25H2 and 26H2 share their code and their
#      cumulative updates; only the version's enablement package differs.
#   3. Unless the image is that version already, the enablement package of the target version is installed with DISM, on its own.
#      Microsoft doesn't publish enablement packages in the Update Catalog, but WSUS has them: the runner (a Windows Server) sets up
#      the WSUS role in the background and synchronizes Windows 11's upgrades, which gives the package's file on Microsoft's servers.
#      Failing that, Windows Update: it offers the package (with its target release version policy) together with the newest cumulative
#      update, which would move a VM at an older one past its target build, so the offer is only downloaded, and the package's own file
#      is taken from Windows Update's download folder. Windows Update doesn't offer the version every time; the file then comes from the
#      VM brought up to date, and the VM goes back to a checkpoint taken before.
#      A Windows Insider build (-InsiderChannel) is in neither catalog. Windows Update gives a channel's build to a request that
#      describes a device in the channel, which windows_update.py makes the way Windows does, so nothing is enrolled. Its cumulative
#      updates are built on the channels' own baseline, not a released build's, so the VM is made from the build's own installation
#      image instead of the Media Creation Tool's (Get-InsiderImage), with the apps the edition comes with (Add-InsiderApps), and
#      installs the build's cumulative update and enablement package with DISM (Install-InsiderBuild), with flight signing on, as on
#      any Insider PC.
#   4. Windows Update installs whatever else it offers that doesn't change the build, and the Microsoft Store updates the apps that
#      come with Windows (cumulative updates don't). What still can't be installed after retries is noted in the build's data.
#   5. After a last restart, the VM is checked against what the build is supposed to be (Test-VmInstallation): Windows' servicing,
#      DISM /ScanHealth, sfc /verifyonly and the installed files against Microsoft's file lists (verify-windows-files.py). If a check
#      fails, the run stops before the scan.
#   6. The scanner runs inside the VM, the same way the regular workflow runs it on the runner, then Super God Mode
#      (run-super-god-mode.ps1) as the VM's own user, then, after a restart, the feature trace (trace-features.ps1), and their output
#      is copied back.
#   7. Windows shuts down, and scan-resources.py reads the VM's disk on the runner: what the build's files hold besides code (icons,
#      UI text, APIs, policies, registry keys and so on). With -ResourcesOnly, that's all a run does for a build data/ has already
#      (no feature scan, Super God Mode or trace, and no Store app updates, whose files the resource data leaves out).
#
# Steps can be run one at a time with -Step, which is how it was developed and tested.

param(
    [string]$Version = '26H2',             # Target Windows 11 version (enablement package)
    [string]$Kb,                           # Target cumulative update, such as KB5127936
    [string]$ExpectedBuild,                # Fail before scanning unless the VM ends up at this build (such as 26300.9818)
    [string]$Edition = 'Enterprise',       # Edition to install from the image
    [string]$WorkDir = 'D:\vmscan',        # Needs about 60 GB: the image and the virtual disk
    [string]$VmName = 'FeatureScan',
    [int]$VmMemoryGB = 0,                  # 0: what the runner can spare (its free memory less 3 GB), from 4 to 12 GB
    [string]$RepoDir = (Split-Path $PSScriptRoot),  # The repository (its scripts/ are copied into the VM)
    [string]$OutputDir,                    # Where the scan output is copied back to (default: <WorkDir>\output)
    [string]$BaseImage,                    # Start from the catalog's image of this build (such as 26100.4349) instead of the newest one that fits
    [string]$InsiderChannel,               # Install the newest build of this Windows Insider channel (such as Beta) instead of -Kb and -Version
    [switch]$SkipTrace,                    # No feature trace after the scan (trace-features.ps1)
    [switch]$TraceOnly,                    # No scan: only Super God Mode (for the trace's targets) and the feature trace, for a build data/ has
                                           # without a trace (summary.json then only says which build it is, with traceOnly)
    [switch]$ResourcesOnly,                # No scan or trace: only the resource data (scan-resources.py), for a build data/ has
    [string]$ResourcesKnown,               # The paths the assets branch has already (git ls-tree), which scan-resources.py doesn't write again
    [ValidateSet('All', 'Image', 'Download', 'Disk', 'VM', 'Install', 'FeatureUpdate', 'Updates', 'Apps', 'Verify', 'Scan', 'Trace', 'Resources')]
    [string]$Step = 'All'
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
if ($TraceOnly -and $SkipTrace) { throw '-TraceOnly and -SkipTrace together leave nothing to do' }
if ($TraceOnly -and $ResourcesOnly) { throw '-TraceOnly and -ResourcesOnly are two different runs' }
if (-not $OutputDir) { $OutputDir = Join-Path $WorkDir 'output' }
New-Item -ItemType Directory -Force $WorkDir, $OutputDir | Out-Null

function Log([string]$msg) { Write-Host ("[vm {0}] {1}" -f (Get-Date -Format 'HH:mm:ss'), $msg) }

# ---------------------------------------------------------------------------
# Downloads from Microsoft
# ---------------------------------------------------------------------------

function Save-Url([string]$url, [string]$path) {
    # BITS isn't available in every session, and Invoke-WebRequest is slow for large files on Windows PowerShell, so use curl.exe (part of Windows)
    $started = Get-Date
    & curl.exe -fsSL --retry 5 --retry-delay 5 -o $path $url
    if ($LASTEXITCODE -ne 0) { throw "Download failed ($LASTEXITCODE): $url" }
    Write-DownloadTime (Split-Path $path -Leaf) (Get-Item $path).Length $started
}

function Write-DownloadTime([string]$name, [long]$bytes, [datetime]$started) {
    # How long each download takes, to see what would be worth keeping in the Actions cache
    $seconds = [math]::Max(((Get-Date) - $started).TotalSeconds, 0.01)
    Log ("Downloaded {0}: {1:N1} MB in {2:N1} s ({3:N1} MB/s)" -f $name, ($bytes / 1MB), $seconds, ($bytes / 1MB / $seconds))
}

function Get-ProductsCatalogs {
    # The Media Creation Tool's catalogs, products.cab. Its link (fwlink 2156292) still gives the June 2025 24H2 catalog; the tool then
    # asks Windows Update's metadata service for the product Windows.Products.Cab.amd64 and uses the newer catalog that comes back
    # (seen by tracing the tool; the request is the one its SetupMgr.dll and udiapi.dll make). Both are returned, so an older
    # version can still start from the older image.
    $cabs = @()
    $cab = Join-Path $WorkDir 'products-fwlink.cab'
    Save-Url 'https://go.microsoft.com/fwlink/?LinkId=2156292' $cab
    $cabs += $cab
    try {
        $body = @{ Products = 'PN=Windows.Products.Cab.amd64&Branch=ge_release&V=26100.0.0.0'; DeviceAttributes = 'DUScan=1;OSVersion=10.0.26100.1' } | ConvertTo-Json -Compress
        $found = Invoke-RestMethod -Uri 'https://fe3.delivery.mp.microsoft.com/UpdateMetadataService/updates/search/v1/bydeviceinfo' -Method Post -Body $body -ContentType 'application/json' -TimeoutSec 120
        $file = @($found)[0].FileLocations | Where-Object { $_.FileName -eq 'products.cab' } | Select-Object -First 1
        if (-not $file) { throw 'no products.cab in the response' }
        $cab = Join-Path $WorkDir 'products-wu.cab'
        Save-Url $file.Url $cab
        $sha = New-Object Security.Cryptography.SHA256Managed
        $digest = [Convert]::ToBase64String($sha.ComputeHash([IO.File]::ReadAllBytes($cab)))
        if ($digest -ne $file.Digest) { throw "SHA-256 mismatch ($digest, expected $($file.Digest))" }
        $cabs += $cab
    } catch { Log "Couldn't get the current catalog from Windows Update ($($_.Exception.Message)); using the older one only" }
    foreach ($older in $OlderProductsCatalogs) {
        try {
            $cab = Join-Path $WorkDir (Split-Path $older.Url -Leaf)
            Save-Url $older.Url $cab
            $hash = (Get-FileHash $cab -Algorithm SHA256).Hash
            if ($hash -ne $older.Sha256) { throw "SHA-256 mismatch ($hash)" }
            $cabs += $cab
        } catch { Log "Couldn't get the older catalog $(Split-Path $older.Url -Leaf) ($($_.Exception.Message))" }
    }
    return $cabs
}

# The tool's catalogs of 24H2 from September and October 2024, which Microsoft still has, with images of 26100.1742 (the build 24H2 came
# out with for all PCs) and 26100.2033: a 24H2 build older than the image in the current catalogs (26100.4349, June 2025) can start from
# one of them. Each is checked against its SHA-256 (the catalogs aren't signed, the tool's current ones neither).
$OlderProductsCatalogs = @(
    @{ Url = 'https://download.microsoft.com/download/6/2/b/62b47bc5-1b28-4bfa-9422-e7a098d326d4/products_Win11_20240916.cab'
       Sha256 = 'D086BAD6A9E6012158DBD7EE1D7EC8D1B3085EDC559B8A6ACD170E81CDF6922F' }
    @{ Url = 'https://download.microsoft.com/download/6/2/b/62b47bc5-1b28-4bfa-9422-e7a098d326d4/products-Win11-20241004.cab'
       Sha256 = '2201BCCDFB68908EA5E9D543D32E1BAC1BF2EE9ED7CDD05C1B50478A7D2DB36C' }
)

# Versions the catalogs have no image of, and the channel whose build Windows Update gives with a new installation's files: Release
# Preview 26H1's is 26H1's newest build, with the installation image of 26H1's base build, 28000.1, which any 26H1 build can be reached
# from with its cumulative update (the Update Catalog has 26H1's with no checkpoint updates). 26H1 is the first version of its core,
# so it has no enablement package. A released build's update has no app packages (Windows Update only offers 26H1 as a cumulative
# update, to 26H1 devices, which have their apps): the apps the edition comes with are provisioned from a channel's build of the same
# core, which has them as the Store's packages, and the Store then updates them as on any PC.
$ImageChannels = @{ '26H1' = @{ Image = 'Release Preview 26H1'; Apps = 'Beta (26H1)' } }

function Get-BaseImage {
    # Every image file in the catalogs, with its hash; the newest image whose base build isn't past the target version's (an image of
    # 26H2, base build 26300, can't become 25H2, 26200, while a 24H2 one, 26100, can become either), and whose revision isn't past the
    # target build's either: 24H2, 25H2 and 26H2 share their cumulative updates, and an update can't be taken back to reach an older one
    $images = @()
    foreach ($cab in Get-ProductsCatalogs) {
        $xmlDir = Join-Path $WorkDir ([IO.Path]::GetFileNameWithoutExtension($cab))
        Remove-Item $xmlDir -Recurse -Force -ErrorAction SilentlyContinue
        New-Item -ItemType Directory -Force $xmlDir | Out-Null
        & expand.exe $cab -F:products.xml $xmlDir | Out-Null
        [xml]$catalog = Get-Content (Get-ChildItem $xmlDir -File | Select-Object -First 1).FullName
        $images += $catalog.MCT.Catalogs.Catalog.PublishedMedia.Files.File |
            Where-Object { $_.LanguageCode -eq 'en-us' -and $_.Architecture -eq 'x64' -and $_.Edition -eq $Edition -and $_.FileName -match '^(\d+)\.(\d+)\.' } |
            ForEach-Object { [PSCustomObject]@{ File = $_; Base = [int]($_.FileName -split '\.')[0]; Ubr = [int]($_.FileName -split '\.')[1] } }
    }
    $targetBase = if ($ExpectedBuild) { [int]($ExpectedBuild -split '\.')[0] } else { @{ '24H2' = 26100; '25H2' = 26200; '26H2' = 26300 }[$Version] }
    $targetUbr = if ($ExpectedBuild) { [int]($ExpectedBuild -split '\.')[1] } else { [int]::MaxValue }
    $pick = $images | Where-Object { if ($BaseImage) { "$($_.Base).$($_.Ubr)" -eq $BaseImage } else { (-not $targetBase -or $_.Base -le $targetBase) -and $_.Ubr -le $targetUbr } } | Sort-Object Base, Ubr | Select-Object -Last 1
    if (-not $pick) { throw "The Media Creation Tool's catalogs have no en-us x64 image with the $Edition edition for $Version" }
    Log "Images in the catalogs: $((($images | ForEach-Object { "$($_.Base).$($_.Ubr)" }) | Sort-Object -Unique) -join ', ')"
    $file = $pick.File
    $esd = Join-Path $WorkDir $file.FileName
    # Newer catalogs list a SHA-256 hash, older ones SHA-1
    $algorithm, $expected = if ($file.Sha256) { 'SHA256', $file.Sha256.ToUpper() } elseif ($file.Sha1) { 'SHA1', $file.Sha1.ToUpper() } else { throw "No hash for $($file.FileName) in the catalog" }
    # The workflow restores the 26H2 image it saved in the Actions cache into image-cache\ (Save-ImageToCache), if it has one
    $cached = Join-Path (Join-Path $WorkDir 'image-cache') $file.FileName
    if (-not (Test-Path $esd) -and (Test-Path $cached)) {
        $started = Get-Date
        $ok = (Get-FileHash $cached -Algorithm $algorithm).Hash -eq $expected
        Log ("The Actions cache has {0}: {1} (checked in {2:N0} s)" -f $file.FileName, $(if ($ok) { 'its hash is right' } else { 'its hash is wrong, so it''s downloaded' }), ((Get-Date) - $started).TotalSeconds)
        if ($ok) { Move-Item $cached $esd }
    }
    if (-not (Test-Path $esd) -or (Get-FileHash $esd -Algorithm $algorithm).Hash -ne $expected) {
        Log "Downloading $($file.FileName) ($([math]::Round([double]$file.Size / 1GB, 1)) GB)"
        Save-Url $file.FilePath $esd
        $hash = (Get-FileHash $esd -Algorithm $algorithm).Hash
        if ($hash -ne $expected) { throw "$algorithm mismatch for $esd" }
        if ($pick.Base -eq 26300) { Save-ImageToCache $esd }
    }
    Log "Base image: $($file.FileName)"
    return $esd
}

function Save-ImageToCache([string]$esd) {
    # The workflow saves image-cache\ in the Actions cache (10 GB per repository) under the key this writes to the step's outputs, so
    # later scans of 26H2 builds can start from it. Only the 26H2 image: it and the 24H2 one together wouldn't fit. A hard link, so the
    # VM's disk doesn't need the space twice.
    if (-not $env:GITHUB_OUTPUT) { return }
    $folder = Join-Path $WorkDir 'image-cache'
    New-Item -ItemType Directory -Force $folder | Out-Null
    Get-ChildItem $folder -File | Remove-Item -Force
    New-Item -ItemType HardLink -Path (Join-Path $folder (Split-Path $esd -Leaf)) -Target $esd | Out-Null
    [IO.File]::AppendAllText($env:GITHUB_OUTPUT, "image-cache-key=base-image-26H2-$([IO.Path]::GetFileNameWithoutExtension($esd))`n")  # (UTF-8 without a BOM)
    Log 'The workflow will save the image in the Actions cache'
}

function Search-UpdateCatalog([string]$query) {
    # The same requests the Microsoft Update Catalog website makes (see Install-Store-Apps.ps1 in ThioJoe/Windows-Sandbox-Tools)
    $html = (Invoke-WebRequest -Uri "https://www.catalog.update.microsoft.com/Search.aspx?q=$([uri]::EscapeDataString($query))" -UseBasicParsing -Headers @{ 'Accept-Language' = 'en-US' }).Content
    $table = [regex]::Match($html, '(?s)<table[^>]*id="ctl00_catalogBody_updateMatches"[^>]*>(.*?)</table>').Groups[1].Value
    # A search that finds nothing says so; a page with neither is the catalog's error page ("The website has encountered a problem")
    if (-not $table -and $html -notmatch 'id="ctl00_catalogBody_noResults"') {
        $number = [regex]::Match($html, 'Error number:\s*</span>\s*([0-9A-Fa-f]{8})').Groups[1].Value
        throw "The Microsoft Update Catalog's search gave an error page$(if ($number) { " (error number $number)" })"
    }
    foreach ($row in [regex]::Matches($table, '(?s)<tr[^>]*>(.*?)</tr>')) {
        if ($row.Value -match 'id="headerRow"') { continue }
        $cells = @([regex]::Matches($row.Groups[1].Value, '(?s)<td[^>]*>(.*?)</td>') | ForEach-Object {
            ([System.Net.WebUtility]::HtmlDecode(($_.Groups[1].Value -replace '<[^>]+>', ' ')) -replace '\s+', ' ').Trim() })
        if ($cells.Count -lt 8) { continue }
        [PSCustomObject]@{ Title = $cells[1]; LastUpdated = $cells[4]; Id = [regex]::Match($row.Groups[1].Value, '<input[^>]*id="([0-9a-fA-F-]{36})"').Groups[1].Value }
    }
}

function Get-UpdateCatalogLinks([string]$updateId) {
    $body = @{ updateIDs = "[{`"size`":0,`"updateID`":`"$updateId`",`"uidInfo`":`"$updateId`"}]" }
    $dialog = (Invoke-WebRequest -Uri 'https://www.catalog.update.microsoft.com/DownloadDialog.aspx' -Method Post -Body $body -UseBasicParsing).Content
    [regex]::Matches($dialog, "https?://(?:[a-z0-9.-]+\.)?(?:download\.windowsupdate\.com|delivery\.mp\.microsoft\.com)/[^'`"\s]+") | ForEach-Object { $_.Value } | Select-Object -Unique
}

function Get-CumulativeUpdate {
    # The download links of the target cumulative update's files. The same files serve 24H2, 25H2 and 26H2; take the entry for the target version.
    # The catalog's search can leave an entry out for a while: a 25H2 scan twice found no entry for KB5132057, while the 26H2 scan started at
    # the same time found its own, and on December 12, 2026 a 25H2 scan's search found no x64 entry for KB5143899 of any version for five
    # minutes, while the 24H2 and 26H2 scans started with it found theirs; a 26H1 scan's found none for KB5143578 for five minutes the day
    # before. So the catalog is asked again, every two minutes for half an hour, and from the second time on another version's entry for
    # the update will do.
    $deadline = (Get-Date).AddMinutes(30)
    for ($attempt = 1; ; $attempt++) {
        $urls = @()
        try {
            $results = @(Search-UpdateCatalog $Kb)
            $found = @($results | Where-Object { $_.Title -match 'x64-based' })
            $entry = $found | Where-Object { $_.Title -match "version $Version" } | Select-Object -First 1
            if (-not $entry -and $attempt -ge 2) {
                $entry = $found | Where-Object { $_.Title -match 'version (24H2|25H2|26H2)\b' } | Select-Object -First 1
                if ($entry) { Log "The Microsoft Update Catalog's search has no x64 $Version entry for $Kb; its files are the same as this one's" }
            }
            # Since 24H2, a cumulative update can come with "checkpoint" updates that have to be installed first; the download dialog lists them all
            if ($entry) { $urls = @(Get-UpdateCatalogLinks $entry.Id) }
            $why = if ($entry) { "the download dialog of $($entry.Title) lists no files" } elseif ($results) { "its search found only: $(@($results | ForEach-Object { $_.Title }) -join '; ')" } else { 'its search found nothing' }
        } catch { $why = $_.Exception.Message }
        if ($urls -or (Get-Date) -ge $deadline) { break }
        Log "The Microsoft Update Catalog didn't give the x64 $Version update $Kb ($why); asking again in two minutes"
        Start-Sleep -Seconds 120
    }
    if (-not $urls) { throw "The Microsoft Update Catalog didn't give the x64 $Version update $Kb in half an hour ($why)" }
    Log "Update: $($entry.Title)"
    foreach ($url in $urls) {
        if ($url -notmatch '^https?://[A-Za-z0-9./_-]+$') { throw "Unexpected download link: $url" }
        Log "File: $url"
    }
    return $urls
}

# ---------------------------------------------------------------------------
# Virtual disk
# ---------------------------------------------------------------------------

function New-ScanDisk([string]$esd, $insider) {
    # $insider: an Insider build's own image instead, or a version's base image from Windows Update (Get-InsiderImage)
    $vhd = Join-Path $WorkDir "$VmName.vhdx"
    if (Get-VM -Name $VmName -ErrorAction SilentlyContinue) { Stop-VM -Name $VmName -TurnOff -Force -ErrorAction SilentlyContinue; Remove-VM -Name $VmName -Force }
    if (Test-Path $vhd) { Dismount-VHD -Path $vhd -ErrorAction SilentlyContinue; Remove-Item $vhd -Force }
    Log "Creating $vhd"
    New-VHD -Path $vhd -SizeBytes 127GB -Dynamic | Out-Null
    $disk = Mount-VHD -Path $vhd -Passthru | Get-Disk
    Initialize-Disk -Number $disk.Number -PartitionStyle GPT
    $efi = New-Partition -DiskNumber $disk.Number -Size 260MB -GptType '{c12a7328-f81f-11d2-ba4b-00a0c93ec93b}' -AssignDriveLetter
    Format-Volume -Partition $efi -FileSystem FAT32 -NewFileSystemLabel 'System' -Confirm:$false | Out-Null
    New-Partition -DiskNumber $disk.Number -Size 16MB -GptType '{e3c9e316-0b5c-4db8-817d-f92df00215ae}' | Out-Null
    $win = New-Partition -DiskNumber $disk.Number -UseMaximumSize -AssignDriveLetter
    Format-Volume -Partition $win -FileSystem NTFS -NewFileSystemLabel 'Windows' -Confirm:$false | Out-Null
    $efiRoot = "$($efi.DriveLetter):\"
    $winRoot = "$($win.DriveLetter):\"

    $imageName = "Windows 11 $Edition"
    $references = @()
    if ($insider) {
        # The Insider build's Pro installation image, with the files it refers to (Get-InsiderReferences); it's made the target edition next
        $esd, $folder = Get-InsiderReferences $insider
        $imageName = 'Windows 11 Pro'
        $references = @("/SWMFile:$folder\*")
    }
    $index = (Get-WindowsImage -ImagePath $esd | Where-Object { $_.ImageName -eq $imageName }).ImageIndex
    if (-not $index) { throw "No '$imageName' image in $esd" }
    Log "Applying image index $index to $winRoot"
    & dism.exe /English /Apply-Image "/ImageFile:$esd" "/Index:$index" "/ApplyDir:$winRoot" @references | Select-Object -Last 2
    if ($LASTEXITCODE -ne 0) { throw "DISM /Apply-Image failed ($LASTEXITCODE)" }

    & bcdboot.exe "$($winRoot)Windows" /s $efiRoot /f UEFI | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "bcdboot failed ($LASTEXITCODE)" }
    if ($insider) { Set-InsiderImage $insider $winRoot $efiRoot }
    # The image's files before Windows first starts, for the file check before the scan (files no update lists must be the image's):
    # Microsoft's image as applied, or an image from Windows Update once DISM has made it the target edition and provisioned its apps
    Log 'Listing the files of the image'
    & python.exe (Join-Path $RepoDir 'scripts\verify-windows-files.py') image --root $winRoot --out (Join-Path $WorkDir 'image-files.csv.gz')
    if ($LASTEXITCODE -ne 0) { throw "Listing the image's files failed ($LASTEXITCODE)" }
    Write-Unattend $winRoot
    $reg = "HKLM\OFFLINE_SOFTWARE"
    & reg.exe load $reg "$($winRoot)Windows\System32\config\SOFTWARE" | Out-Null
    # Group Policy 'Configure Automatic Updates: Disabled', so Windows Update only installs what this script asks it for (the enablement
    # package), and doesn't spend the VM's disk on an automatic scan meanwhile
    & reg.exe add "$reg\Policies\Microsoft\Windows\WindowsUpdate\AU" /v NoAutoUpdate /t REG_DWORD /d 1 /f | Out-Null
    $build = (& reg.exe query "$reg\Microsoft\Windows NT\CurrentVersion" /v CurrentBuildNumber | Select-String 'REG_SZ\s+(\S+)').Matches.Groups[1].Value
    $ubr = [Convert]::ToInt32((& reg.exe query "$reg\Microsoft\Windows NT\CurrentVersion" /v UBR | Select-String 'REG_DWORD\s+(\S+)').Matches.Groups[1].Value, 16)
    [gc]::Collect()
    & reg.exe unload $reg | Out-Null
    Log "Base image build: $build.$ubr"
    Dismount-VHD -Path $vhd
    return $vhd
}

function Get-VmPassword {
    # A random password for the VM's local account, kept in the work folder so separate steps can sign in. The VM is thrown away with the runner.
    $file = Join-Path $WorkDir 'vm-password.txt'
    if (-not (Test-Path $file)) {
        $chars = [char[]]'abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789'
        $bytes = New-Object byte[] 20
        [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
        Set-Content $file (-join ($bytes | ForEach-Object { $chars[$_ % $chars.Length] }) + '#9a')
    }
    return (Get-Content $file -Raw).Trim()
}

function Get-VmCredential {
    New-Object System.Management.Automation.PSCredential('scan', (ConvertTo-SecureString (Get-VmPassword) -AsPlainText -Force))
}

function Write-Unattend([string]$winRoot) {
    # Skips the setup screens on first boot: a local administrator account 'scan' that signs in automatically, English (US), UTC
    $password = [Security.SecurityElement]::Escape((Get-VmPassword))
    $intl = '<component name="Microsoft-Windows-International-Core" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS"><InputLocale>en-US</InputLocale><SystemLocale>en-US</SystemLocale><UILanguage>en-US</UILanguage><UserLocale>en-US</UserLocale></component>'
    $xml = @"
<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend" xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
  <settings pass="specialize">
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <ComputerName>FEATURESCAN</ComputerName>
      <TimeZone>UTC</TimeZone>
    </component>
  </settings>
  <settings pass="oobeSystem">
    $intl
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <OOBE>
        <HideEULAPage>true</HideEULAPage>
        <HideOEMRegistrationScreen>true</HideOEMRegistrationScreen>
        <HideOnlineAccountScreens>true</HideOnlineAccountScreens>
        <HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE>
        <HideLocalAccountScreen>true</HideLocalAccountScreen>
        <ProtectYourPC>3</ProtectYourPC>
      </OOBE>
      <UserAccounts>
        <LocalAccounts>
          <LocalAccount wcm:action="add">
            <Name>scan</Name>
            <Group>Administrators</Group>
            <Password><Value>$password</Value><PlainText>true</PlainText></Password>
          </LocalAccount>
        </LocalAccounts>
      </UserAccounts>
      <AutoLogon>
        <Enabled>true</Enabled>
        <Username>scan</Username>
        <Password><Value>$password</Value><PlainText>true</PlainText></Password>
        <LogonCount>9999</LogonCount>
      </AutoLogon>
    </component>
  </settings>
</unattend>
"@
    $panther = Join-Path $winRoot 'Windows\Panther'
    New-Item -ItemType Directory -Force $panther | Out-Null
    Set-Content -Path (Join-Path $panther 'unattend.xml') -Value $xml -Encoding UTF8
}

# ---------------------------------------------------------------------------
# Virtual machine
# ---------------------------------------------------------------------------

$NatPrefix = '192.168.77'

function Initialize-NatNetwork {
    # An internal switch with NAT gives the VM internet access through the runner, without a DHCP server: the VM gets a fixed address
    if (-not (Get-VMSwitch -Name ScanNAT -ErrorAction SilentlyContinue)) { New-VMSwitch -Name ScanNAT -SwitchType Internal | Out-Null }
    $adapter = Get-NetAdapter -Name 'vEthernet (ScanNAT)'
    if (-not (Get-NetIPAddress -IPAddress "$NatPrefix.1" -ErrorAction SilentlyContinue)) {
        New-NetIPAddress -IPAddress "$NatPrefix.1" -PrefixLength 24 -InterfaceIndex $adapter.ifIndex | Out-Null
    }
    if (-not (Get-NetNat -Name ScanNAT -ErrorAction SilentlyContinue)) { New-NetNat -Name ScanNAT -InternalIPInterfaceAddressPrefix "$NatPrefix.0/24" | Out-Null }
}

function Start-ScanVM {
    $vhd = Join-Path $WorkDir "$VmName.vhdx"
    Initialize-NatNetwork
    $memoryGB = $VmMemoryGB
    if (-not $memoryGB) {
        # Hyper-V needs some memory of its own on top of the VM's, and a 16 GB runner has about 13 GB free
        $freeGB = (Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1MB
        $memoryGB = [int][Math]::Max(4, [Math]::Min(12, [Math]::Floor($freeGB - 3)))
    }
    if (-not (Get-VM -Name $VmName -ErrorAction SilentlyContinue)) {
        Log "Creating VM $VmName ($memoryGB GB of memory)"
        New-VM -Name $VmName -Generation 2 -MemoryStartupBytes ($memoryGB * 1GB) -VHDPath $vhd -SwitchName ScanNAT | Out-Null
        Set-VM -Name $VmName -ProcessorCount ([Math]::Max(2, [Environment]::ProcessorCount)) -StaticMemory -AutomaticCheckpointsEnabled $false
        Set-VMFirmware -VMName $VmName -EnableSecureBoot On -SecureBootTemplate MicrosoftWindows
        try {
            Set-VMKeyProtector -VMName $VmName -NewLocalKeyProtector
            Enable-VMTPM -VMName $VmName
        } catch { Log "No virtual TPM: $($_.Exception.Message)" }
        Enable-VMIntegrationService -VMName $VmName -Name 'Guest Service Interface'
    }
    if ((Get-VM -Name $VmName).State -eq 'Off') {
        Set-VMMemory -VMName $VmName -StartupBytes ($memoryGB * 1GB)
        Start-VM -Name $VmName
    }
}

function Wait-ScanVM([int]$timeoutMinutes = 40) {
    # PowerShell Direct talks to the VM over the virtual machine bus, so it works before the VM has a network
    $deadline = (Get-Date).AddMinutes($timeoutMinutes)
    $cred = Get-VmCredential
    while ((Get-Date) -lt $deadline) {
        try {
            $s = New-PSSession -VMName $VmName -Credential $cred -ErrorAction Stop
            Log 'VM is up (PowerShell Direct connected)'
            return $s
        } catch { Start-Sleep -Seconds 15 }
    }
    throw "The VM didn't come up within $timeoutMinutes minutes"
}

$script:VmSession = $null

function Get-VmSession {
    # The PowerShell Direct session to the VM, reconnected when it broke: installing an update can restart the VM's side of
    # PowerShell Direct (one of its integration services), which ends the session
    $s = $script:VmSession
    if ($s -and $s.State -eq 'Opened') { return $s }
    if ($s) {
        Log "Reconnecting to the VM (the session is $($s.State))"
        Remove-PSSession $s -ErrorAction SilentlyContinue
    }
    $script:VmSession = Wait-ScanVM 30
    return $script:VmSession
}

function Close-VmSession {
    if ($script:VmSession) { Remove-PSSession $script:VmSession -ErrorAction SilentlyContinue }
    $script:VmSession = $null
}

function Invoke-InVM([scriptblock]$block, [object[]]$arguments = @(), [switch]$Retry) {
    # Runs a script block in the VM. With -Retry, for blocks that can safely run twice, a session that breaks meanwhile is reconnected
    # and the block run again; an error from the block itself is never retried.
    for ($attempt = 1; ; $attempt++) {
        $s = Get-VmSession
        try {
            return Invoke-Command -Session $s -ScriptBlock $block -ArgumentList $arguments -ErrorAction Stop
        } catch {
            if (-not $Retry -or $s.State -eq 'Opened' -or $attempt -ge 6) { throw }
            Log "Lost the PowerShell Direct session ($($_.Exception.Message.Trim())); trying again"
            Start-Sleep -Seconds 20
        }
    }
}

function Set-VmNetwork {
    $dns = @((Get-DnsClientServerAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -notlike '*ScanNAT*' -and $_.ServerAddresses }).ServerAddresses | Select-Object -Unique) + '1.1.1.1'
    Invoke-InVM -Retry -arguments $NatPrefix, $dns {
        param($prefix, $dns)
        $adapter = Get-NetAdapter | Where-Object Status -eq 'Up' | Select-Object -First 1
        if (-not (Get-NetIPAddress -IPAddress "$prefix.10" -ErrorAction SilentlyContinue)) {
            New-NetIPAddress -InterfaceIndex $adapter.ifIndex -IPAddress "$prefix.10" -PrefixLength 24 -DefaultGateway "$prefix.1" | Out-Null
        }
        Set-DnsClientServerAddress -InterfaceIndex $adapter.ifIndex -ServerAddresses $dns
        $ok = $false
        for ($i = 0; $i -lt 24 -and -not $ok; $i++) {  # A new address takes a few seconds to become usable
            $ok = Test-NetConnection -ComputerName www.microsoft.com -Port 443 -InformationLevel Quiet -WarningAction SilentlyContinue
            if (-not $ok) { Start-Sleep -Seconds 5 }
        }
        if (-not $ok) { throw "The VM can't reach www.microsoft.com through the runner (address $prefix.10, DNS $($dns -join ', '))" }
        "VM network: $prefix.10, DNS $($dns -join ', ')"
    } | ForEach-Object { Log $_ }
}

function Get-VmBuild {
    Invoke-InVM -Retry {
        $r = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'
        "$($r.CurrentBuildNumber).$($r.UBR) $($r.DisplayVersion) $($r.EditionID)"
    }
}

# Microsoft's image can leave Windows' servicing with a restart pending (CBS RebootPending) from the VM's first start on, which no restart
# clears and a cumulative update's restart does (26H2's 26300.9974 image: the image hasn't the flag, and Windows sets it at the first
# start). Until something is installed with DISM, the restarts and the checks leave it out: nothing waits for a restart. Kept in the
# work folder for separate steps.
$ImageRebootPendingFile = Join-Path $WorkDir 'image-reboot-pending.txt'
$script:ImageRebootPending = Test-Path $ImageRebootPendingFile

function Save-ImageRebootPending {
    # At the VM's first start from a new disk
    $script:ImageRebootPending = [bool](Invoke-InVM -Retry { Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending' })
    if ($script:ImageRebootPending) {
        Set-Content $ImageRebootPendingFile 'RebootPending since the first start'
        Log "Windows' servicing shows a restart pending from the first start on, as Microsoft's image leaves it; it isn't counted until an update is installed with DISM"
    } else {
        Remove-Item $ImageRebootPendingFile -ErrorAction SilentlyContinue
    }
}

function Clear-ImageRebootPending {
    # Before the restart after an install with DISM, whose restart can be pending too
    Remove-Item $ImageRebootPendingFile -ErrorAction SilentlyContinue
    $script:ImageRebootPending = $false
}

function Restart-ScanVM([switch]$AnyPending) {
    # Restarted from inside, so Windows finishes installing updates the way it does on any PC. Installing a cumulative update can take
    # more than one restart (Windows' servicing restarts the VM again by itself, even after it has signed in), so this waits until the
    # VM has stayed up for a couple of minutes with no restart pending. With -AnyPending, only until it has stayed up: a restart that
    # isn't for updates needn't wait for a restart Windows' servicing asks for (a VM fresh from the image can have one pending that
    # nothing does).
    Log 'Restarting the VM'
    $before = Invoke-InVM -Retry { (Get-CimInstance Win32_OperatingSystem).LastBootUpTime }
    try { Invoke-InVM { Restart-Computer -Force } } catch { }
    Close-VmSession
    $deadline = (Get-Date).AddMinutes(90)
    $lastBoot = $before
    $stable = 0
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 30
        try {
            $state = Invoke-InVM -arguments $script:ImageRebootPending {
                param($imageRebootPending)
                $cbs = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing'
                @{ Boot = (Get-CimInstance Win32_OperatingSystem -ErrorAction Stop).LastBootUpTime
                   Pending = ((Test-Path "$cbs\RebootPending") -and -not $imageRebootPending) -or (Test-Path "$cbs\RebootInProgress") -or (Test-Path "$cbs\PackagesPending") }
            }
        } catch {
            # Shutting down, or not up yet. Until the VM has shut down, this can still reach the instance from before the restart.
            Close-VmSession
            $stable = 0
            continue
        }
        if ($state.Boot -le $before -or $state.Boot -ne $lastBoot -or ($state.Pending -and -not $AnyPending)) {
            $lastBoot = $state.Boot
            $stable = 0
            continue
        }
        $stable++
        if ($stable -ge 4) {
            Log "The VM is up again (since $($state.Boot))"
            return
        }
    }
    throw "The VM didn't finish restarting within 90 minutes"
}

function Invoke-VmTask([string]$name, [string]$script, [int]$timeoutMinutes = 60, [switch]$AsUser) {
    # Runs a script inside the VM as a SYSTEM scheduled task, shows its log as it grows, and returns what it passed to Write-Result.
    # Windows Update refuses to download or install from a remote session (PowerShell Direct is one), and long installs and the scan
    # are better off not depending on one either. The script gets two functions: Write-Log (a line in its log) and Write-Result.
    # With -AsUser, the task runs as the VM's own user instead (scan, an administrator, elevated), with that user's apps and settings.
    $preamble = @'
$log = 'C:\scan-tasks\__NAME__.log'
function Write-Log([string]$line) {
    for ($i = 0; $i -lt 50; $i++) { try { [IO.File]::AppendAllText($log, $line + "`r`n"); return } catch { Start-Sleep -Milliseconds 200 } }
}
function Write-Result([string]$value) { Write-Log "result: $value"; Set-Content 'C:\scan-tasks\__NAME__.result' $value }
'@.Replace('__NAME__', $name)
    Invoke-InVM -arguments $name, ($preamble + "`r`n" + $script), $(if ($AsUser) { Get-VmPassword } else { '' }) {
        param($name, $script, $password)
        New-Item -ItemType Directory -Force C:\scan-tasks | Out-Null
        Set-Content "C:\scan-tasks\$name.ps1" $script
        Remove-Item "C:\scan-tasks\$name.log", "C:\scan-tasks\$name.result" -ErrorAction SilentlyContinue
        $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File C:\scan-tasks\$name.ps1"
        if ($password) {
            Register-ScheduledTask -TaskName $name -Action $action -User 'scan' -Password $password -RunLevel Highest -Force | Out-Null
        } else {
            Register-ScheduledTask -TaskName $name -Action $action -User 'NT AUTHORITY\SYSTEM' -RunLevel Highest -Force | Out-Null
        }
        Start-ScheduledTask -TaskName $name
    }
    $deadline = (Get-Date).AddMinutes($timeoutMinutes)
    $shown = 0
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 30
        $state = Invoke-InVM -Retry -arguments $name {
            param($name)
            $done = Test-Path "C:\scan-tasks\$name.result"
            @{ Log = @(Get-Content "C:\scan-tasks\$name.log" -ErrorAction SilentlyContinue)
               Done = $done
               Result = if ($done) { [string](Get-Content "C:\scan-tasks\$name.result" -Raw) } else { '' }
               Running = try { (Get-ScheduledTask -TaskName $name -ErrorAction Stop).State -eq 'Running' } catch { $true } }  # Unknown while the task service is unavailable
        }
        $state.Log | Select-Object -Skip $shown | ForEach-Object { Log "${name}: $_" }
        $shown = [Math]::Max($shown, $state.Log.Count)
        if ($state.Done) { return $state.Result.Trim() }
        if (-not $state.Running) { throw "$name stopped without a result" }
    }
    throw "$name didn't finish within $timeoutMinutes minutes"
}

function Install-CumulativeUpdate([string[]]$urls) {
    # The VM downloads the update's files from Microsoft itself (copying them in through PowerShell Direct is much slower). As Microsoft
    # documents for updates that come with checkpoint updates, DISM is given the update itself; it finds the checkpoint updates in the
    # same folder and installs the ones the VM still needs. (Given the whole folder, it tries all of them, and one that is older than
    # the base image fails to install.) DISM also checks the files' signatures. Before that, each file is checked against the SHA-1 its
    # name ends with, and downloaded again if it differs: on December 12, 2026 curl reported a download of KB5143578's file finished when
    # it had 4,186 MB of its 4,629, and DISM rejected it ("The data is invalid").
    $result = Invoke-VmTask 'ScanLCU' -timeoutMinutes 150 -script (@'
New-Item -ItemType Directory -Force C:\scan-updates | Out-Null
foreach ($url in @(__URLS__)) {
    $name = [IO.Path]::GetFileName(([uri]$url).AbsolutePath)
    $path = Join-Path C:\scan-updates $name
    $expected = [regex]::Match($name, '_([0-9a-fA-F]{40})\.\w+$').Groups[1].Value.ToLower()
    Write-Log "downloading $name"
    for ($download = 1; ; $download++) {
        $started = Get-Date
        for ($attempt = 1; $attempt -le 5; $attempt++) {
            # curl's own retries don't cover a transfer cut off partway (error 18), so that resumes the partial file (-C -) here
            & curl.exe -fsSL --retry 5 --retry-delay 5 -C - -o $path $url
            if ($LASTEXITCODE -eq 0) { break }
            Write-Log "the download stopped (curl $LASTEXITCODE); resuming it"
            Start-Sleep -Seconds 10
        }
        if ($LASTEXITCODE -ne 0) { Write-Result "download failed (curl $LASTEXITCODE): $url"; return }
        $seconds = [math]::Max(((Get-Date) - $started).TotalSeconds, 0.01)
        $sha1 = (Get-FileHash $path -Algorithm SHA1).Hash.ToLower()
        if (-not $expected -or $sha1 -eq $expected) { break }
        $wrong = "the download is {0:N0} bytes with SHA-1 {1}, not the file its name gives" -f (Get-Item $path).Length, $sha1
        Remove-Item $path
        if ($download -ge 3) { Write-Result "${wrong}: $url"; return }
        Write-Log "$wrong; downloading it again in two minutes"
        Start-Sleep -Seconds 120
    }
    Write-Log ("downloaded {0}: {1:N1} MB in {2:N1} s ({3:N1} MB/s)" -f $name, ((Get-Item $path).Length / 1MB), $seconds, ((Get-Item $path).Length / 1MB / $seconds))
}
$target = Get-ChildItem C:\scan-updates -Filter '*-__KB__-*.msu' | Select-Object -First 1
if (-not $target) { Write-Result 'none of the downloaded files is __KB__ itself'; return }
Write-Log "installing $($target.Name) with DISM"
& dism.exe /English /Online /Add-Package "/PackagePath:$($target.FullName)" /NoRestart | Select-Object -Last 4 | ForEach-Object { Write-Log $_ }
Write-Result $LASTEXITCODE
'@).Replace('__URLS__', (($urls | ForEach-Object { "'$_'" }) -join ', ')).Replace('__KB__', $Kb.ToLower())
    if ($result -notin '0', '3010') { throw "Installing the cumulative update failed: $result" }  # 3010: done, restart needed
    Invoke-InVM -Retry { Remove-Item C:\scan-updates -Recurse -Force -ErrorAction SilentlyContinue }
}

function Get-EnablementPackage([string]$packageKb) {
    # Asks Windows Update for the target version (the target release version policy is set) and downloads its offer without installing
    # it. The offer's payloads keep their names in Windows Update's download folder, the enablement package's file among them (named
    # after its KB). Returns that file's path in the VM (a copy in C:\scan-updates), or why there's none: 'not offered' (at some
    # cumulative updates Windows Update offers the newest one instead of the version), 'no package file', or an error.
    Invoke-VmTask 'ScanEnablementDownload' -timeoutMinutes 60 -script (@'
Write-Log 'searching Windows Update'
try {
    $session = New-Object -ComObject Microsoft.Update.Session
    $found = $session.CreateUpdateSearcher().Search("IsInstalled=0 and Type='Software'").Updates
    $offer = $null
    foreach ($u in $found) {
        Write-Log "offered: $($u.Title)"
        # Offered as "Windows 11, version 26H2" (or "Feature update to Windows 11, version 26H2", or as an enablement package)
        if (-not $offer -and $u.Title -match '^(Feature update to )?Windows 11, version __VERSION__\b|__VERSION__.*Enablement') { $offer = $u }
    }
    if (-not $offer) { Write-Result 'not offered'; return }
    if (-not $offer.EulaAccepted) { $offer.AcceptEula() }
    $wanted = New-Object -ComObject Microsoft.Update.UpdateColl
    [void]$wanted.Add($offer)
    $downloader = $session.CreateUpdateDownloader(); $downloader.Updates = $wanted
    Write-Log "downloaded $($offer.Title): result $($downloader.Download().ResultCode)"
    $all = @(Get-ChildItem C:\Windows\SoftwareDistribution\Download -Recurse -File -Include *.cab, *.msu -ErrorAction SilentlyContinue)
    # Packages only, not Windows Update's metadata about them, whose names can have the KB too (Metadata\EKBUpdateCompDB_KB5054156.xml.cab)
    $files = @($all | Where-Object { $_.FullName -notmatch '\\Metadata\\' -and $_.Name -notmatch '\.xml\.cab$|AggregatedMetadata' })
    Write-Log "downloaded packages ($($all.Count - $files.Count) metadata files left out):"
    $files | ForEach-Object { Write-Log ("  {0} ({1:N0} bytes)" -f $_.FullName.Replace('C:\Windows\SoftwareDistribution\Download\', ''), $_.Length) }
    $package = $files | Where-Object { $_.Name -match '(?i)__PACKAGEKB__' } | Sort-Object Length | Select-Object -First 1
    if (-not $package) {
        # A file named otherwise: a small cab with an enablement package in it (such as Microsoft-Windows-23H2Enablement-Package~...mum)
        $package = $files | Where-Object { $_.Extension -eq '.cab' -and $_.Length -lt 5MB -and ((& expand.exe -D $_.FullName) -match 'Enablement-Package|-EKB-') } | Select-Object -First 1
    }
    if (-not $package) { Write-Result 'no package file'; return }
    New-Item -ItemType Directory -Force C:\scan-updates | Out-Null
    Copy-Item $package.FullName C:\scan-updates -Force
    Write-Result "C:\scan-updates\$($package.Name)"
} catch { Write-Result "error $($_.Exception.Message)" }
'@).Replace('__VERSION__', $Version).Replace('__PACKAGEKB__', $packageKb)
}

function Install-NewestCumulativeUpdate {
    # What Windows Update offers that changes the build: the newest cumulative update (its title names the build it brings, as in
    # "2026-10 Security Update (KB5127648) (26100.9711)")
    $result = Invoke-VmTask 'ScanNewestUpdate' -timeoutMinutes 120 -script @'
Write-Log 'searching Windows Update'
try {
    $session = New-Object -ComObject Microsoft.Update.Session
    $found = $session.CreateUpdateSearcher().Search("IsInstalled=0 and Type='Software'").Updates
    $wanted = New-Object -ComObject Microsoft.Update.UpdateColl
    foreach ($u in $found) {
        if (-not $u.BrowseOnly -and $u.Title -match '\(\d{5}\.\d+\)') {
            Write-Log "installing: $($u.Title)"
            if (-not $u.EulaAccepted) { $u.AcceptEula() }
            [void]$wanted.Add($u)
        }
    }
    if ($wanted.Count -eq 0) { Write-Result 'nothing to install'; return }
    $downloader = $session.CreateUpdateDownloader(); $downloader.Updates = $wanted; [void]$downloader.Download()
    $installer = $session.CreateUpdateInstaller(); $installer.Updates = $wanted
    Write-Result "installed $($installer.Install().ResultCode)"
} catch { Write-Result "error $($_.Exception.Message)" }
'@
    if ($result -notmatch '^installed 2') { throw "Installing the newest cumulative update failed: $result" }  # 2 = succeeded
    Restart-ScanVM
    Set-VmNetwork
    Log "VM build with the newest cumulative update: $(Get-VmBuild)"
}

function Get-EnablementPackageFromNewestBuild([string]$packageKb) {
    # Windows Update reliably offers the version once the VM has the newest cumulative update, which would take it past its target build.
    # So the package comes from the VM brought up to date, and the VM then goes back to a checkpoint taken before.
    Log "Windows Update doesn't offer $Version at this build: getting its enablement package from the VM brought up to date"
    $checkpoint = 'before-enablement-package'
    Log ("Free space for the checkpoint's changes: {0:N1} GB" -f ((Get-Item $WorkDir).PSDrive.Free / 1GB))
    Close-VmSession
    Checkpoint-VM -Name $VmName -SnapshotName $checkpoint
    Install-NewestCumulativeUpdate
    $file = Get-EnablementPackage $packageKb
    if ($file -notmatch '^C:\\') { throw "Windows Update has no $Version enablement package even with the newest cumulative update: $file" }
    $copy = Join-Path $WorkDir (Split-Path $file -Leaf)
    Copy-Item -FromSession (Get-VmSession) -Path $file -Destination $copy -Force
    Log "Going back to the checkpoint taken before the newest cumulative update"
    Close-VmSession
    Stop-VM -Name $VmName -TurnOff -Force
    Restore-VMSnapshot -VMName $VmName -Name $checkpoint -Confirm:$false
    Remove-VMSnapshot -VMName $VmName -Name $checkpoint
    if ((Get-VM -Name $VmName).State -ne 'Running') { Start-VM -Name $VmName }
    $script:VmSession = Wait-ScanVM
    Set-VmNetwork
    Log "VM build: $(Get-VmBuild)"
    Copy-ToVM $copy $file
    return $file
}

function Install-VersionOffer {
    # Windows Update's whole offer for the version, installed as Windows Update would. It brings the newest cumulative update along, so
    # it only keeps the build when the VM has that update already (the checks after the updates catch a build that moved).
    $result = Invoke-VmTask 'ScanWU' -timeoutMinutes 60 -script (@'
Write-Log 'searching Windows Update'
try {
    $session = New-Object -ComObject Microsoft.Update.Session
    $found = $session.CreateUpdateSearcher().Search("IsInstalled=0 and Type='Software'").Updates
    $wanted = New-Object -ComObject Microsoft.Update.UpdateColl
    foreach ($u in $found) {
        Write-Log "offered: $($u.Title)"
        if ($wanted.Count -eq 0 -and $u.Title -match '^(Feature update to )?Windows 11, version __VERSION__\b|__VERSION__.*Enablement') {
            if (-not $u.EulaAccepted) { $u.AcceptEula() }
            [void]$wanted.Add($u)
        }
    }
    if ($wanted.Count -eq 0) { Write-Result 'nothing to install'; return }
    $dl = $session.CreateUpdateDownloader(); $dl.Updates = $wanted; $d = $dl.Download()
    Write-Log "download result: $($d.ResultCode)"
    $inst = $session.CreateUpdateInstaller(); $inst.Updates = $wanted; $i = $inst.Install()
    $kbs = @($wanted | ForEach-Object { $_.KBArticleIDs | ForEach-Object { "KB$_" } }) -join ' '
    Write-Result "installed $($i.ResultCode), reboot required: $($i.RebootRequired), KB: $kbs"
} catch { Write-Result "error $($_.Exception.Message)" }
'@).Replace('__VERSION__', $Version)
    if ($result -notmatch '^installed 2') { throw "Windows Update didn't install the $Version enablement package: $result" }  # 2 = succeeded
    Save-Report 'enablement-package.json' @{ result = $result; kbs = @([regex]::Matches($result, 'KB\d+') | ForEach-Object { $_.Value }) }
    return ($result -match 'reboot required: True')
}

$EnablementPackageKbs = @{ '25H2' = 'KB5054156'; '26H2' = 'KB5121794' }  # Their KB articles

# The packages' own files, as WSUS gave them every time (the same file for every build of the version), so a scan doesn't wait for
# WSUS to be set up and synchronized (31 to 68 minutes). The name of each ends with the file's SHA-1. WSUS is only asked for a
# package that isn't here, or whose file can't be had this way any more.
$KnownEnablementPackages = @{
    'KB5054156' = @{ Name = 'Windows11.0-KB5054156-x64.cab'; Size = 26156
                     Url = 'http://dl.delivery.mp.microsoft.com/filestreamingservice/files/73c5fe0c-8018-48a8-a83a-5d2988081e68/public/windows11.0-kb5054156-x64_a5c08a3679a59c051376f17e506abf0adc278fcf.cab' }
    'KB5121794' = @{ Name = 'Windows11.0-KB5121794-x64.cab'; Size = 26004
                     Url = 'http://dl.delivery.mp.microsoft.com/filestreamingservice/files/5c6230b6-922d-4680-b0aa-ddfc072bbd73/public/windows11.0-kb5121794-x64_edc390e77424858ed95964e071638f4aec308c76.cab' }
}

function Get-KnownEnablementPackage([string]$packageKb) {
    # The package's file from its known link, checked against its size and the SHA-1 at the end of its name, and copied into the VM.
    # Returns its path in the VM, or nothing (WSUS is asked then). DISM also checks its signature before installing it.
    $known = $KnownEnablementPackages[$packageKb]
    if (-not $known) { return }
    $local = Join-Path $WorkDir $known.Name
    try { Save-Url $known.Url $local } catch { Log "The $packageKb file didn't download from its known link ($($_.Exception.Message))"; return }
    $sha1 = (Get-FileHash $local -Algorithm SHA1).Hash.ToLower()
    $expected = [regex]::Match($known.Url, '_([0-9a-f]{40})\.cab$').Groups[1].Value
    if ((Get-Item $local).Length -ne $known.Size -or $sha1 -ne $expected) {
        Log "The $packageKb file from its known link isn't the one expected ($((Get-Item $local).Length) bytes, SHA-1 $sha1)"
        return
    }
    $inVm = "C:\scan-updates\$($known.Name)"
    Copy-ToVM $local $inVm
    return $inVm
}

function Start-WsusLookup([string]$packageKb) {
    # WSUS, a Windows Server role, gets update metadata from Microsoft Update, including where each update's files are on Microsoft's
    # servers. Enablement packages are on WSUS (their KB articles: product Windows 11, classification Upgrades), unlike the Update
    # Catalog, and WSUS has them whatever Windows Update offers a PC. Installing the role and its first synchronization take a while,
    # so this runs in the background while the VM is built, and Get-EnablementPackageFromWsus collects the result.
    Log "Setting up WSUS in the background, to look up $packageKb"
    $script:WsusJob = Start-Job -ArgumentList (Join-Path $WorkDir 'wsus'), $packageKb.Substring(2), $Version, $(if ($Kb) { $Kb.Substring(2) } else { '' }) -ScriptBlock {
        param($contentDir, $kbNumber, $version, $monthKbNumber)
        $ErrorActionPreference = 'Stop'
        $ProgressPreference = 'SilentlyContinue'
        $log = New-Object System.Collections.Generic.List[string]
        function Note([string]$m) { $log.Add(('{0} {1}' -f (Get-Date -Format 'HH:mm:ss'), $m)) }
        function Wait-Sync($subscription, [string]$what, [int]$minutes) {
            $deadline = (Get-Date).AddMinutes($minutes)
            while ("$($subscription.GetSynchronizationStatus())" -ne 'NotProcessing') {
                if ((Get-Date) -gt $deadline) { throw "the $what didn't finish within $minutes minutes" }
                Start-Sleep -Seconds 15
            }
            $info = $subscription.GetLastSynchronizationInfo()
            Note "${what}: $($info.Result), $([int]($info.EndTime - $info.StartTime).TotalMinutes) min"
            if ("$($info.Result)" -ne 'Succeeded') { throw "the $what failed: $($info.Error) $($info.ErrorText)" }
        }
        try {
            $role = Install-WindowsFeature -Name UpdateServices -IncludeManagementTools
            Note "WSUS role installed: $($role.Success), restart needed: $($role.RestartNeeded)"
            New-Item -ItemType Directory -Force $contentDir | Out-Null
            $ErrorActionPreference = 'Continue'  # Windows PowerShell turns a native command's error output into errors
            $out = & "$env:ProgramFiles\Update Services\Tools\WsusUtil.exe" postinstall "CONTENT_DIR=$contentDir" 2>&1
            $code = $LASTEXITCODE
            $ErrorActionPreference = 'Stop'
            if ($code) { throw "WsusUtil postinstall failed ($code): $($out -join ' ')" }
            Note 'WSUS post-installation done'
            Import-Module UpdateServices
            $wsus = Get-WsusServer
            try {  # English only, which makes the synchronization smaller
                $config = $wsus.GetConfiguration()
                $config.AllUpdateLanguagesEnabled = $false
                $languages = New-Object System.Collections.Specialized.StringCollection
                [void]$languages.Add('en')
                $config.SetEnabledUpdateLanguages($languages)
                $config.Save()
            } catch { Note "couldn't limit the languages: $($_.Exception.Message)" }
            $subscription = $wsus.GetSubscription()
            $subscription.StartSynchronizationForCategoryOnly()
            Wait-Sync $subscription 'category synchronization' 30
            $categories = @($wsus.GetUpdateCategories())
            Note "Windows 11 products: $(@($categories | Where-Object { $_.Title -like 'Windows 11*' } | ForEach-Object { $_.Title }) -join '; ')"
            $products = New-Object Microsoft.UpdateServices.Administration.UpdateCategoryCollection
            $categories | Where-Object { $_.Title -eq 'Windows 11' } | ForEach-Object { [void]$products.Add($_) }
            $classifications = New-Object Microsoft.UpdateServices.Administration.UpdateClassificationCollection
            $wsus.GetUpdateClassifications() | Where-Object { $_.Title -eq 'Upgrades' } | ForEach-Object { [void]$classifications.Add($_) }
            if (-not $products.Count -or -not $classifications.Count) { throw 'WSUS has no Windows 11 product or Upgrades classification' }
            $subscription.SetUpdateCategories($products)
            $subscription.SetUpdateClassifications($classifications)
            $subscription.Save()
            $subscription.StartSynchronization()
            Wait-Sync $subscription 'synchronization of Windows 11 upgrades' 120
            # WSUS has the version as a feature update for each month ("Windows 11, version 25H2 x64 2026-09"), filed under that month's
            # cumulative update (KB5124008), not under the enablement package, whose file is one of the entry's: the target month's
            # entry, or else the newest one
            $entries = @($wsus.SearchUpdates($version) | Where-Object { $_.Title -match "^Windows 11, version $version x64\b" })
            $month = @($entries | Where-Object { $monthKbNumber -and @($_.KnowledgebaseArticles) -contains $monthKbNumber })
            $chosen = @(@($(if ($month) { $month } else { $entries })) | Sort-Object @{ e = { $_.IsSuperseded } }, @{ e = { $_.CreationDate }; Descending = $true } | Select-Object -First 1)
            Note "WSUS entries for ${version} x64: $($entries.Count); taking: $(@($chosen | ForEach-Object Title))$(if (-not $month) { ' (none for the target month)' })"
            $updates = @(foreach ($u in $chosen) {
                $files = @(foreach ($item in $u.GetInstallableItems()) { foreach ($f in $item.Files) { $f } })
                # The files named after the package's KB, and a sample of the others, which shows what else the entry brings
                $named = @($files | Where-Object { $_.Name -match $kbNumber })
                [pscustomobject]@{ Title = $u.Title; Kbs = @($u.KnowledgebaseArticles); Classification = $u.UpdateClassificationTitle
                                   Created = "$($u.CreationDate)"; Superseded = $u.IsSuperseded; Declined = $u.IsDeclined; FileCount = $files.Count
                                   Files = @($named | ForEach-Object { [pscustomobject]@{ Name = $_.Name; Size = [long]$_.TotalBytes; Uri = "$($_.OriginUri)"; WsusUri = "$($_.FileUri)" } })
                                   OtherFiles = @($files | Where-Object { $_.Name -notmatch $kbNumber } | Select-Object -First 20 | ForEach-Object { '{0} ({1:N0} bytes)' -f $_.Name, $_.TotalBytes }) }
            })
            Note "files named after KB${kbNumber}: $(@($updates | ForEach-Object { $_.Files }).Count)"
            [pscustomobject]@{ Log = $log; Updates = $updates; Error = $null } | ConvertTo-Json -Depth 6 -Compress
        } catch {
            [pscustomobject]@{ Log = $log; Updates = @(); Error = $_.Exception.Message } | ConvertTo-Json -Depth 6 -Compress
        }
    }
}

function Get-EnablementPackageFromWsus([string]$packageKb) {
    # The enablement package's own file, as WSUS lists it (Start-WsusLookup), downloaded from Microsoft's servers and copied into the VM.
    # Returns its path in the VM, or nothing when WSUS didn't get that far (then Windows Update's offer is tried instead). WSUS's entry
    # is the month's whole feature update (the cumulative update, the package and the files for new installations, 55 GB in all for
    # 2026-09), so only the package's own file is taken. What WSUS had is saved in wsus.json.
    if (-not $script:WsusJob) { Start-WsusLookup $packageKb }
    Log 'Waiting for the WSUS lookup'
    if (-not (Wait-Job $script:WsusJob -Timeout 2700)) {
        Log 'WSUS still isn''t done after 45 more minutes; trying Windows Update instead'
        return
    }
    $text = @(Receive-Job $script:WsusJob -ErrorAction SilentlyContinue) | Where-Object { $_ -is [string] -and $_.StartsWith('{') } | Select-Object -Last 1
    if (-not $text) { Log 'The WSUS lookup ended without a result; trying Windows Update instead'; return }
    try { $wsus = $text | ConvertFrom-Json } catch { Log "The WSUS lookup's result can't be read ($($_.Exception.Message)); trying Windows Update instead"; return }
    $wsus.Log | ForEach-Object { Log "WSUS: $_" }
    Save-Report 'wsus.json' $wsus
    if ($wsus.Error) { Log "WSUS failed: $($wsus.Error); trying Windows Update instead"; return }
    foreach ($u in @($wsus.Updates)) {
        Log "WSUS has: $($u.Title) [$($u.Classification), $($u.Created)$(if ($u.Superseded) { ', superseded' })$(if ($u.Declined) { ', declined' })], $($u.FileCount) files"
        @($u.Files) | ForEach-Object { Log ("    {0} ({1:N0} bytes) {2}" -f $_.Name, $_.Size, $_.Uri) }
        @($u.OtherFiles) | ForEach-Object { Log "    other: $_" }
    }
    # The package itself, for the VM's architecture, not Windows Update's metadata about it (names like EKBUpdateCompDB_KB5054156.xml.cab)
    $file = @($wsus.Updates | ForEach-Object { @($_.Files) }) | Where-Object {
        $_.Name -match "(?i)$packageKb" -and $_.Name -match '(?i)-x64[-_.]' -and $_.Name -match '(?i)\.(cab|msu)$' -and
        $_.Name -notmatch '(?i)\.xml\.cab$|CompDB|AggregatedMetadata|baseless' -and $_.Uri -match '^https?://[a-z0-9.-]*(windowsupdate\.com|microsoft\.com)/' } |
        Sort-Object Size | Select-Object -First 1
    if (-not $file) { Log "WSUS lists no x64 file of $packageKb; trying Windows Update instead"; return }
    $local = Join-Path $WorkDir $file.Name
    Log "Downloading $($file.Name) ($('{0:N0}' -f $file.Size) bytes) from $($file.Uri)"
    try { Invoke-WebRequest -Uri $file.Uri -OutFile $local -UseBasicParsing } catch { Log "The download failed ($($_.Exception.Message)); trying Windows Update instead"; return }
    if ((Get-Item $local).Length -ne $file.Size) { Log "The download is $((Get-Item $local).Length) bytes, not $($file.Size); trying Windows Update instead"; return }
    $inVm = "C:\scan-updates\$($file.Name)"
    Copy-ToVM $local $inVm
    return $inVm
}

function Install-TargetVersion {
    # The target version's enablement package, from WSUS or else from Windows Update (Microsoft doesn't publish enablement packages in
    # the Update Catalog), installed with DISM on its own: Windows Update's offer of the version brings the newest cumulative update
    # along, which would move a VM at an older one past its target build. Windows Update's target release version policy makes it offer
    # the version, though not every time. Returns whether the VM needs a restart.
    if ((Get-VmBuild).Split(' ')[1] -eq $Version) {
        Log "The VM is $Version already"
        return $false
    }
    if ($ImageChannels[$Version]) { throw "The VM isn't $Version ($(Get-VmBuild)), though it was made from the image of $Version's base build, and $Version has no enablement package" }
    Invoke-InVM -Retry -arguments $Version {
        param($version)
        $policy = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate'
        New-Item -Path $policy -Force | Out-Null
        Set-ItemProperty $policy -Name ProductVersion -Value 'Windows 11'
        Set-ItemProperty $policy -Name TargetReleaseVersion -Value 1 -Type DWord
        Set-ItemProperty $policy -Name TargetReleaseVersionInfo -Value $version
    }
    $packageKb = $EnablementPackageKbs[$Version]
    if (-not $packageKb) { return (Install-VersionOffer) }  # A version whose enablement package isn't known here yet
    $file = Get-KnownEnablementPackage $packageKb
    $source = 'its known link'
    if (-not $file) {
        $file = Get-EnablementPackageFromWsus $packageKb
        $source = 'WSUS'
    }
    if (-not $file) {
        $source = 'Windows Update'
        $file = Get-EnablementPackage $packageKb
        if ($file -eq 'not offered') { $file = Get-EnablementPackageFromNewestBuild $packageKb }
        if ($file -eq 'no package file') {
            Log "Windows Update's offer of $Version has no file named after ${packageKb}: installing all of it"
            return (Install-VersionOffer)
        }
    }
    if ($file -notmatch '^C:\\') { throw "Couldn't get the $Version enablement package from Windows Update: $file" }
    $result = Invoke-VmTask 'ScanEnablement' -timeoutMinutes 60 -script (@'
# DISM checks the package's signature before it installs it
Write-Log 'installing __FILE__ with DISM'
& dism.exe /English /Online /Add-Package "/PackagePath:__FILE__" /NoRestart | Select-Object -Last 4 | ForEach-Object { Write-Log $_ }
Write-Result $LASTEXITCODE
'@).Replace('__FILE__', $file)
    if ($result -notin '0', '3010') { throw "Installing the $Version enablement package ($file) failed: $result" }  # 3010: restart needed
    Save-Report 'enablement-package.json' @{ result = "installed $(Split-Path $file -Leaf) with DISM"; source = $source; kbs = @($packageKb) }
    return $true  # The package takes effect with a restart
}

function Invoke-WindowsUpdatePy([string[]]$arguments) {
    # windows_update.py on the runner: its progress (stderr) is logged, its JSON goes to the file its arguments name
    $ErrorActionPreference = 'Continue'  # Windows PowerShell turns a native command's error output into errors
    & python.exe (Join-Path $RepoDir 'scripts\windows_update.py') @arguments 2>&1 | ForEach-Object { if ($_ -is [System.Management.Automation.ErrorRecord]) { Log "$_" } }
    return $LASTEXITCODE
}

function Get-InsiderImage([string]$channel = $InsiderChannel, [switch]$ImageOnly, [string]$AppsChannel) {
    # The Insider build's own files, from Windows Update (windows_update.py image): a new installation's (the Pro edition image, the
    # package ESDs and WIMs that hold the files it refers to, the cabs of the features it has, and its apps), and the packages that
    # bring it to the build (the cumulative update with the checkpoint cumulative update it builds on, the enablement package and the
    # .NET Framework update). The VM can't be made from a released build's image instead: the channels' cumulative updates are built
    # on the channels' own baseline (ge_release_flt 26100.6, not 26100.1), which is why Microsoft's docs say a device joins a channel
    # by an in-place upgrade. With -ImageOnly, only the new installation's files: the base image of a version the Media Creation Tool
    # has none of ($ImageChannels), whose target cumulative update then comes from the Update Catalog, with its apps from the build of
    # -AppsChannel. Returns what image.json in the download folder says.
    $folder = Join-Path $WorkDir 'insider'
    $file = Join-Path $folder 'image.json'
    $arguments = @('image', '--channel', $channel, '--out', $folder, '--json-out', $file)
    if ($ImageOnly) { $arguments += '--no-packages' }
    if ($AppsChannel) { $arguments += @('--apps-channel', $AppsChannel) }
    elseif ($ExpectedBuild) { $arguments += @('--expected-build', $ExpectedBuild, '--or-newer-revision') }
    Remove-Item $file -ErrorAction SilentlyContinue
    $code = Invoke-WindowsUpdatePy $arguments
    if ($code -eq 3) { throw "Windows Update doesn't offer build $ExpectedBuild or a newer revision of it to a device in the $channel channel (see above for what it offers)" }
    if ($code -ne 0 -or -not (Test-Path $file)) { throw "Getting the $channel channel's build from Windows Update failed ($code)" }
    $image = Get-Content $file -Raw | ConvertFrom-Json
    if ($ImageOnly) {
        Log "Base image: $($image.image.image) of the build Windows Update gives the $channel channel, $($image.title)$(if ($image.apps.channel) { "; apps from the $($image.apps.channel) channel's build, $($image.apps.build)" })"
        return $image
    }
    if ($ExpectedBuild -and $image.build -ne $ExpectedBuild) {
        # A newer revision of the build than the release notes list yet (as 29712.1013 was for 29712.1000): the VM gets it, and it's
        # what the scan checks the VM's build against
        Log "Windows Update gives the $channel channel build $($image.build), a newer revision of $ExpectedBuild"
        $script:ExpectedBuild = $image.build
    }
    Log "The $channel channel's build: $($image.title) ($(if ($image.kb) { $image.kb } else { 'no KB' }), update $($image.updateId) revision $($image.revision))"
    return $image
}

function Get-InsiderReferences($image) {
    # The installation image refers to files it doesn't hold itself: those in the package ESDs and WIMs, and those in the cabs of the
    # features an installation has. DISM finds them by their hashes in the files /SWMFile names, so the ESDs and WIMs go in one folder
    # (as hard links), with a WIM of the cabs' files, unpacked by expand.exe (they're whole files, not deltas). Returns the installation
    # ESD's path in that folder, and the folder.
    $refs = Join-Path $WorkDir 'insider-references'
    $cabs = Join-Path $WorkDir 'insider-cabs'
    Remove-Item $refs, $cabs -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force $refs, $cabs | Out-Null
    foreach ($name in @($image.image.references)) { New-Item -ItemType HardLink -Path (Join-Path $refs $name) -Target (Join-Path $image.folder $name) | Out-Null }
    Log "Unpacking the $(@($image.image.cabs).Count) cabs of the installation's features"
    foreach ($name in @($image.image.cabs)) {
        $dir = Join-Path $cabs ([IO.Path]::GetFileNameWithoutExtension($name))
        New-Item -ItemType Directory -Force $dir | Out-Null
        & expand.exe -F:* (Join-Path $image.folder $name) $dir | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "expand.exe couldn't unpack $name ($LASTEXITCODE)" }
    }
    & dism.exe /English /Capture-Image "/ImageFile:$(Join-Path $refs 'unpacked-cabs.wim')" "/CaptureDir:$cabs" /Name:cabs /Compress:fast | Select-Object -Last 1 | ForEach-Object { Log $_ }
    if ($LASTEXITCODE -ne 0) { throw "DISM couldn't capture the cabs' files ($LASTEXITCODE)" }
    Remove-Item $cabs -Recurse -Force
    return (Join-Path $refs $image.image.image), $refs
}

function Set-InsiderImage($image, [string]$winRoot, [string]$efiRoot) {
    # The rest of an Insider build's disk, once its image is applied: the target edition, the apps, flight signing, and the packages
    # the VM installs once it's up (Install-InsiderBuild)
    $current = (Get-WindowsEdition -Path $winRoot).Edition
    if ($current -ne $Edition) {
        # As Microsoft's business images are made from the Pro image: Enterprise is one of its target editions (DISM /Get-TargetEditions)
        Log "Changing the edition from $current to $Edition"
        & dism.exe /English "/Image:$winRoot" "/Set-Edition:$Edition" | Select-Object -Last 1 | ForEach-Object { Log $_ }
        if ($LASTEXITCODE -ne 0) { throw "DISM couldn't change the edition to $Edition ($LASTEXITCODE)" }
    }
    Add-InsiderApps $image $winRoot
    # Insider builds are signed with Microsoft's development certificates (Microsoft Development PCA 2014), which Windows only trusts with
    # flight signing on: Microsoft documents `bcdedit /set {bootmgr} flightsigning on` and `bcdedit /set flightsigning on` "to trust
    # Windows Insider Preview builds that are signed with certificates that are not trusted by default", and Insider PCs have it on.
    # Their boot manager has Microsoft's production signature, so Secure Boot starts it, and it then starts the build's own boot loader.
    $sig = Get-AuthenticodeSignature "$($winRoot)Windows\System32\winload.efi"
    $chain = New-Object Security.Cryptography.X509Certificates.X509Chain
    $chain.ChainPolicy.RevocationMode = 'NoCheck'
    [void]$chain.Build($sig.SignerCertificate)
    $root = $chain.ChainElements[$chain.ChainElements.Count - 1].Certificate.Subject
    if ($root -match 'CN=Microsoft Development Root Certificate Authority') {
        Log 'Turning on flight signing: the build is signed for it'
        $store = "$($efiRoot)EFI\Microsoft\Boot\BCD"
        foreach ($entry in '{bootmgr}', '{default}') {
            & bcdedit.exe /store $store /set $entry flightsigning on | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "bcdedit couldn't turn on flight signing for $entry ($LASTEXITCODE)" }
        }
    }
    if (@($image.packages)) {  # (None for a base image alone, Get-InsiderImage -ImageOnly)
        $updates = "$($winRoot)scan-updates"
        New-Item -ItemType Directory -Force $updates | Out-Null
        foreach ($p in @($image.packages)) { Copy-Item (Join-Path $image.folder $p.name) $updates -Force }
        Log "The VM's disk has the build's packages: $((@($image.packages) | ForEach-Object { "$($_.role) $($_.kb)" }) -join ', ')"
    }
}

function Add-InsiderApps($image, [string]$winRoot) {
    # The apps a new installation has, which Microsoft's images come with but the update has as separate packages (Get-InsiderImage):
    # each provisioned with DISM, with the frameworks it requires and its license, from its folder in the download folder, where its
    # files are as its database places them (a bundle's packages next to it). One that can't be provisioned is noted in the build's
    # data (Add-ScanNotes), as a Store update that fails is.
    $licenses = Join-Path $WorkDir 'insider-licenses'
    New-Item -ItemType Directory -Force $licenses | Out-Null
    $apps = @($image.apps.apps)
    Log "Provisioning the $($apps.Count) apps that come with the build"
    $done = @(); $failed = @()
    foreach ($app in $apps) {
        $arguments = @("/Image:$winRoot", '/Add-ProvisionedAppxPackage', "/PackagePath:$(Join-Path $image.folder $app.main)", '/Region:all')
        foreach ($dependency in @($app.dependencies)) {
            foreach ($file in @($image.apps.frameworks.$dependency)) { if ($file) { $arguments += "/DependencyPackagePath:$(Join-Path $image.folder $file)" } }
        }
        if ($app.license) {
            $license = Join-Path $licenses "$($app.id).xml"
            Set-Content $license $app.license -Encoding UTF8
            $arguments += "/LicensePath:$license"
        } else {
            $arguments += '/SkipLicense'
        }
        $output = @(& dism.exe /English @arguments)
        if ($LASTEXITCODE -eq 0) {
            $done += $app.id
        } else {
            $failed += "$($app.id) ($LASTEXITCODE)"
            Log "  $($app.id) couldn't be provisioned ($LASTEXITCODE): $(($output | Where-Object { $_ -match 'Error|failed' } | Select-Object -First 2) -join ' ')"
        }
    }
    Log "Provisioned $($done.Count) of $($apps.Count) apps$(if ($failed) { "; not: $($failed -join ', ')" })"
    # (Apps from another channel's build, for a released build's image ($ImageChannels): which build, and the edition's apps it doesn't have)
    # (from only then: Windows PowerShell writes an empty $() as {}, which Add-ScanNotes took for a build's name)
    $report = @{ provisioned = $done; failed = $failed; missing = @($image.apps.missing | Where-Object { $_ }) }
    if ($image.apps.channel) { $report.from = "the build Windows Update gives the $($image.apps.channel) channel, $($image.apps.build)" }
    Save-Report 'insider-apps.json' $report
}

function Install-InsiderBuild {
    # The VM was made from the Insider build's own image (Get-InsiderImage, New-ScanDisk), with the build's packages on its disk. They're
    # installed with DISM, as a released build's are: the cumulative update, with the checkpoint cumulative update it builds on in the
    # same folder, then after a restart the enablement package that gives the build the channel's build number, and the build's .NET
    # Framework update. The VM isn't enrolled in the Insider program; flight signing, which the build is signed for, is on (Set-InsiderImage).
    # A build whose update has no cumulative update (as Future Platforms' 29708.1003 was a whole build) is its image already, so only the
    # .NET Framework update is installed.
    $file = Join-Path $WorkDir 'insider\image.json'
    if (-not (Test-Path $file)) { throw "No ${file}: the VM has to be made from the Insider build's own image (-Step Disk with -InsiderChannel)" }
    $image = Get-Content $file -Raw | ConvertFrom-Json
    $packages = @($image.packages)
    $cumulative = $packages | Where-Object role -eq 'cumulative' | Select-Object -First 1
    $build = (Get-VmBuild).Split(' ')[0]
    if ($cumulative -and $build -eq $image.build) {
        Log "The VM is at build $build already"
        return
    }
    if ($cumulative) {
        $result = Invoke-VmTask 'ScanInsiderLCU' -timeoutMinutes 150 -script (@'
Write-Log 'installing __FILE__ with DISM'
& dism.exe /English /Online /Add-Package "/PackagePath:C:\scan-updates\__FILE__" /NoRestart | Select-Object -Last 4 | ForEach-Object { Write-Log $_ }
Write-Result $LASTEXITCODE
'@).Replace('__FILE__', $cumulative.name)
        if ($result -notin '0', '3010') { throw "Installing the cumulative update $($cumulative.name) failed: $result" }  # 3010: done, restart needed
        Clear-ImageRebootPending
        Restart-ScanVM
        Set-VmNetwork
        Log "VM build after the cumulative update: $(Get-VmBuild)"
    }

    # Then the enablement package and the .NET Framework update, which take effect with a restart
    $others = @($packages | Where-Object { $_.role -in 'enablement', 'dotnet' } | ForEach-Object { $_.name })
    if ($others) {
        $result = Invoke-VmTask 'ScanInsiderPackages' -timeoutMinutes 60 -script (@'
$results = @()
foreach ($name in @(__NAMES__)) {
    Write-Log "installing $name with DISM"
    & dism.exe /English /Online /Add-Package "/PackagePath:C:\scan-updates\$name" /NoRestart | Select-Object -Last 4 | ForEach-Object { Write-Log $_ }
    $results += "${name}: $LASTEXITCODE"
    if ($LASTEXITCODE -notin 0, 3010) { break }
}
Write-Result ($results -join '; ')
'@).Replace('__NAMES__', (($others | ForEach-Object { "'$_'" }) -join ', '))
        Log "Installed: $result"
        $done = @($result -split '; ' | Where-Object { $_ -match ': (0|3010)$' })  # 3010: done, restart needed
        if ($done.Count -ne $others.Count) { throw "Installing the $InsiderChannel channel's packages failed: $result" }
        Clear-ImageRebootPending
        Restart-ScanVM
        Set-VmNetwork
    }
    Invoke-InVM -Retry { Remove-Item C:\scan-updates -Recurse -Force -ErrorAction SilentlyContinue }
    $build = (Get-VmBuild).Split(' ')[0]
    Log "VM build: $build"
    if ($build -ne $image.build) { throw "The VM is at build $build after installing the $InsiderChannel channel's packages, not $($image.build)" }
    Save-Report 'insider-build.json' @{ channel = $InsiderChannel; build = $build; title = $image.title; kb = $image.kb; updateId = $image.updateId
                                        revision = $image.revision; image = $image.image.image
                                        packages = @($packages | ForEach-Object { @{ name = $_.name; role = $_.role; kb = $_.kb; sha256 = $_.sha256 } }) }
}

function Save-Report([string]$name, $data) {
    $data | ConvertTo-Json -Depth 6 | Set-Content (Join-Path $OutputDir $name) -Encoding UTF8
}

function Install-OtherUpdates {
    # Everything else Windows Update offers the VM, as it would to any PC at this build: Defender and Windows Security platform updates,
    # .NET, the Malicious Software Removal Tool and the like, some of which replace files the scan reads. Left out: updates that would
    # change the build (cumulative and feature updates), optional ones (a PC only gets those when someone asks for them), drivers and
    # Defender's definition updates (several a day). Repeats, restarting the VM when an update asks for it, until Windows Update has
    # nothing left to offer.
    $installed = @(); $kbs = @(); $failedTitles = @()
    for ($round = 1; $round -le 5; $round++) {
        $r = (Invoke-VmTask 'ScanUpdates' -timeoutMinutes 120 -script @'
try {
    $session = New-Object -ComObject Microsoft.Update.Session
    $session.ClientApplicationID = 'FeatureScan'
    Write-Log 'searching Windows Update'
    $found = $session.CreateUpdateSearcher().Search("IsInstalled=0 and IsHidden=0 and Type='Software'").Updates
    $wanted = New-Object -ComObject Microsoft.Update.UpdateColl
    $leftOut = @()
    foreach ($u in $found) {
        $categories = @($u.Categories | ForEach-Object { $_.Name }) -join ', '
        # (The Windows Security platform update is filed under Definition Updates too, so only the definitions themselves are left out.)
        # An update whose title names an OS build changes the build, whichever way it's titled: "Cumulative Update for Windows 11, version
        # 25H2 ... (26200.9711)", or Windows Update's shorter "2026-10 Security Update (KB5127648) (26200.9711)".
        if ($u.BrowseOnly -or $u.Title -match 'Cumulative Update (Preview )?for Windows|Feature update|Windows 11, version|Insider Preview|Upgrade|Security Intelligence Update|\(\d{5}\.\d+\)') {
            $leftOut += "$($u.Title) [$categories$(if ($u.BrowseOnly) { ', optional' })]"
            continue
        }
        if (-not $u.EulaAccepted) { $u.AcceptEula() }
        [void]$wanted.Add($u)
        Write-Log "to install: $($u.Title)"
    }
    $leftOut | ForEach-Object { Write-Log "left out: $_" }
    $ok = @(); $failed = @(); $kbs = @(); $reboot = $false
    if ($wanted.Count) {
        $downloader = $session.CreateUpdateDownloader(); $downloader.Updates = $wanted; [void]$downloader.Download()
        $installer = $session.CreateUpdateInstaller(); $installer.Updates = $wanted; $result = $installer.Install()
        for ($i = 0; $i -lt $wanted.Count; $i++) {
            $one = $result.GetUpdateResult($i)
            Write-Log ("{0}: result {1}, 0x{2:X8}" -f $wanted.Item($i).Title, $one.ResultCode, $one.HResult)
            if ($one.ResultCode -in 2, 3) {  # 2 = succeeded, 3 = with errors
                $ok += $wanted.Item($i).Title
                $kbs += @($wanted.Item($i).KBArticleIDs | ForEach-Object { "KB$_" })
            } else { $failed += $wanted.Item($i).Title }
        }
        $reboot = $result.RebootRequired
    }
    Write-Result (@{ installed = $ok; kbs = $kbs; failed = $failed; reboot = $reboot; leftOut = $leftOut } | ConvertTo-Json -Compress)
} catch { Write-Result (@{ error = $_.Exception.Message } | ConvertTo-Json -Compress) }
'@) | ConvertFrom-Json
        if ($r.error) { throw "Windows Update failed: $($r.error)" }
        if (-not $r.installed -and -not $r.failed) {
            Save-Report 'windows-update.json' @{ installed = $installed; kbs = $kbs; leftOut = @($r.leftOut); notInstalled = @() }
            Log "Windows Update has nothing left to install ($($installed.Count) updates installed)"
            return
        }
        $installed += @($r.installed)
        $kbs += @($r.kbs)
        $failedTitles = @($r.failed)
        if ($r.reboot -or $r.failed) {
            # Also after a failure: a restart can clear what was in its way, and the next round tries again
            if ($r.failed) { Log "Failed: $($r.failed -join '; '); restarting the VM before trying again" }
            Restart-ScanVM
            Set-VmNetwork
        }
    }
    # These updates don't decide the build (the cumulative update and the enablement package do, and the checks look at those), so
    # this doesn't stop the scan; the build's data notes it (Add-ScanNotes)
    Save-Report 'windows-update.json' @{ installed = $installed; kbs = $kbs; leftOut = @($r.leftOut); notInstalled = $failedTitles }
    Log "WARNING: Windows Update still has updates it couldn't install after 5 rounds: $($failedTitles -join '; ')"
}

function Add-ScanNotes {
    # Notes for the build's data (update-data.py copies them from summary.json): updates the VM couldn't install, and the Insider
    # channel of an Insider build
    $notes = @()
    $store = Join-Path $OutputDir 'store-apps.json'
    if (Test-Path $store) {
        $r = Get-Content $store -Raw | ConvertFrom-Json
        $left = @(@($r.left) + @($r.errors) | Where-Object { $_ })
        if ($left) { $notes += "Store apps that couldn't be updated, so the scan saw an older version: $($left -join '; ')" }
    }
    $wu = Join-Path $OutputDir 'windows-update.json'
    if (Test-Path $wu) {
        $r = Get-Content $wu -Raw | ConvertFrom-Json
        $left = @(@($r.notInstalled) | Where-Object { $_ })
        if ($left) { $notes += "Updates Windows Update offered that couldn't be installed: $($left -join '; ')" }
    }
    $apps = Join-Path $OutputDir 'insider-apps.json'
    if (Test-Path $apps) {
        $r = Get-Content $apps -Raw | ConvertFrom-Json
        $left = @(@($r.failed) | Where-Object { $_ })
        if ($left) { $notes += "Apps that come with the build that couldn't be provisioned: $($left -join '; ')" }
        # (Only a build's name: an Insider build's own apps were written as {} until December 2026)
        if ($r.from -is [string] -and $r.from) { $notes += "The apps that come with Windows were provisioned from $($r.from), since the released build's update has none, then updated by the Microsoft Store" }
        $missing = @(@($r.missing) | Where-Object { $_ })
        if ($missing) { $notes += "Apps the edition comes with that weren't provisioned, since that build doesn't have them: $($missing -join '; ')" }
    }
    $fields = @()
    if ($InsiderChannel) { $fields += '"insiderChannel": ' + (ConvertTo-Json $InsiderChannel -Compress) }
    if ($notes) { $fields += '"notes": ' + (ConvertTo-Json @($notes) -Compress) }
    if (-not $fields) { return }
    $summary = Join-Path $OutputDir 'summary.json'
    $text = (Get-Content $summary -Raw -Encoding UTF8) -replace '^\s*\{', ('{' + ($fields -join ', ').Replace('$', '$$') + ', ')
    Set-Content $summary $text -Encoding UTF8
    $notes | ForEach-Object { Log "Note for the build's data: $_" }
}

function Update-StoreApps {
    # The apps that come with Windows (Windows Security, the Windows App Runtime, Photos and so on) are updated by the Microsoft Store,
    # not by Windows Update, so an image keeps the versions it was made with. The Store's own update search, the one a PC runs
    # by itself, brings them to the versions a PC gets today. On a PC some of these updates wait for a convenient time, and one for an
    # app that's running waits until it's closed. Here they're started right away; once the others are done, each one that failed
    # because something was in use is tried again after closing what the deployment log names. Every change is logged as it
    # happens. Done when a search finds nothing more; if one still does, or an update still fails, the VM is restarted and it all
    # runs once more.
    $script = @'
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
    function Wait-Async($operation, [Type]$type) { $task = $asTask.MakeGenericMethod($type).Invoke($null, @($operation)); [void]$task.Wait(-1); $task.Result }
    [void][Windows.ApplicationModel.Store.Preview.InstallControl.AppInstallManager, Windows.ApplicationModel.Store.Preview, ContentType = WindowsRuntime]
    $listType = [System.Collections.Generic.IReadOnlyList[Windows.ApplicationModel.Store.Preview.InstallControl.AppInstallItem]]
    $manager = New-Object Windows.ApplicationModel.Store.Preview.InstallControl.AppInstallManager

    $seen = @{}; $changed = @{}
    function Watch-Queue([string]$only) {
        # Waits until the queue's updates (or only the one for the app $only) have finished or failed, logging every change and
        # starting background updates that sit waiting. Returns $false if nothing changed for 10 minutes.
        $lastChange = Get-Date
        while ($true) {
            Start-Sleep -Seconds 15
            $active = 0
            foreach ($item in @($manager.AppInstallItems)) {
                $name = $item.PackageFamilyName
                $status = $item.GetCurrentStatus()
                $state = "$($status.InstallState)"
                $key = "$state $([int]($status.PercentComplete / 25))"
                if ($seen[$name] -ne $key) {
                    $seen[$name] = $key; $changed[$name] = Get-Date; $lastChange = Get-Date
                    Write-Log "  ${name}: $state$(if ($state -eq 'Error') { " - $($status.ErrorCode)" } elseif ($status.PercentComplete) { " $([int]$status.PercentComplete)%" })"
                }
                if ($state -in 'Completed', 'Canceled', 'Error' -or ($only -and $name -ne $only)) { continue }
                $active++
                if ($state -in 'ReadyToDownload', 'Paused' -and ((Get-Date) - $changed[$name]).TotalSeconds -ge 60) {
                    $item.Restart()
                    $changed[$name] = Get-Date
                    Write-Log "  ${name}: started ($state)"
                }
            }
            if (-not $active) { return $true }
            if (((Get-Date) - $lastChange).TotalMinutes -ge 10) {
                Write-Log "no progress for 10 minutes: $((@($manager.AppInstallItems) | ForEach-Object { "$($_.PackageFamilyName) ($($_.GetCurrentStatus().InstallState))" }) -join ', ')"
                return $false
            }
        }
    }

    function Close-AppsInTheWay([string]$family) {
        # For error 0x80073D02, the deployment log (event 404) names what has to be closed: "AppX Deployment operation failed for
        # package <package> with error 0x80073D02. ... Unable to install because the following apps need to be closed <packages>."
        # The newest such event for the app since the VM started counts; the Store may have tried it by itself before this task.
        $familyOf = { param($fullName) $parts = $fullName -split '_'; "$($parts[0])_$($parts[-1])" }  # Name_Version_Arch_Resource_Publisher
        $boot = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime
        $names = @()
        foreach ($event in @(Get-WinEvent -FilterHashtable @{ LogName = 'Microsoft-Windows-AppXDeploymentServer/Operational'; Id = 404; StartTime = $boot } -ErrorAction SilentlyContinue)) {
            $message = $event.Message -replace '\s+', ' '  # Newest first
            if ($message -match 'failed for package (\S+) with error 0x80073D02.*need to be closed (.+?)\.?\s*$' -and (& $familyOf $Matches[1]) -eq $family) {
                $names = @($Matches[2] -split '[,\s]+' | Where-Object { $_ })
                break
            }
        }
        if (-not $names) { Write-Log "  ${family}: the deployment log names nothing to close"; return }
        foreach ($name in $names) {
            $location = (Get-AppxPackage -AllUsers | Where-Object { $_.PackageFullName -eq $name } | Select-Object -First 1).InstallLocation
            $processes = @(Get-Process | Where-Object { $_.Path -and $location -and $_.Path.StartsWith($location + '\', [StringComparison]::OrdinalIgnoreCase) })
            Write-Log "  ${family}: closing $name ($(if ($processes) { ($processes | ForEach-Object { "$($_.ProcessName) $($_.Id)" }) -join ', ' } else { 'none of its processes is running' }))"
            $processes | Stop-Process -Force -ErrorAction SilentlyContinue
        }
    }

    $before = @{}
    Get-AppxPackage -AllUsers | ForEach-Object { $before[$_.PackageFullName] = $true }
    for ($round = 1; $round -le 4; $round++) {
        $items = @(Wait-Async ($manager.SearchForAllUpdatesAsync()) $listType)
        Write-Log "search ${round}: $($items.Count) updates"
        if (-not $items.Count) { break }
        $items | ForEach-Object { Write-Log "  $($_.PackageFamilyName)" }
        [void](Watch-Queue)
        # Then the ones that failed, one at a time, once nothing else is installing
        foreach ($item in @($manager.AppInstallItems | Where-Object { "$($_.GetCurrentStatus().InstallState)" -eq 'Error' })) {
            $family = $item.PackageFamilyName
            for ($try = 1; $try -le 3 -and "$($item.GetCurrentStatus().InstallState)" -eq 'Error'; $try++) {
                if ("$($item.GetCurrentStatus().ErrorCode)" -match '80073D02') { Close-AppsInTheWay $family }
                Write-Log "  ${family}: trying again ($try)"
                $item.Restart()
                [void](Watch-Queue $family)
            }
        }
    }
    # The final state: what a new search still finds, and what's still failing
    $left = @(Wait-Async ($manager.SearchForAllUpdatesAsync()) $listType | ForEach-Object { $_.PackageFamilyName })
    $failed = @(@($manager.AppInstallItems) | Where-Object { "$($_.GetCurrentStatus().InstallState)" -eq 'Error' } | ForEach-Object { "$($_.PackageFamilyName): $($_.GetCurrentStatus().ErrorCode)" })
    $new = @(Get-AppxPackage -AllUsers | Where-Object { -not $before[$_.PackageFullName] } | ForEach-Object { $_.PackageFullName })
    $new | ForEach-Object { Write-Log "installed: $_" }
    Write-Result (@{ installed = $new; left = $left; errors = $failed } | ConvertTo-Json -Compress)
} catch { Write-Result (@{ error = $_.Exception.Message } | ConvertTo-Json -Compress) }
'@
    $installed = @()
    for ($pass = 1; $pass -le 2; $pass++) {
        $r = (Invoke-VmTask 'ScanApps' -timeoutMinutes 150 -script $script) | ConvertFrom-Json
        if ($r.error) { throw "Updating the Store apps failed: $($r.error)" }
        $installed += @($r.installed)
        Save-Report 'store-apps.json' @{ installed = $installed; left = @($r.left); errors = @($r.errors); passes = $pass }
        if (-not $r.left -and -not $r.errors) {
            Log "The Store has no app updates left ($($installed.Count) packages installed)"
            return
        }
        if ($pass -eq 1) {
            Log "Store apps not all up to date ($((@($r.left) + @($r.errors)) -join '; ')); restarting the VM and trying again"
            Restart-ScanVM
            Set-VmNetwork
        }
    }
    # Apps don't decide the build, so this doesn't stop the scan; the build's data notes it (Add-ScanNotes)
    Log "WARNING: the Store apps aren't all up to date, even after a restart: $((@($r.left) + @($r.errors)) -join '; ')"
}

function Get-VmFileHashes([string[]]$paths) {
    # The SHA-256 of each of these files in the VM, by path ('' for one that isn't there: a string, as nothing comes back from the VM
    # as an empty object, which isn't $null)
    $hashes = @{}
    if ($paths) {
        $found = Invoke-InVM -Retry -arguments (, $paths) {
            param($paths)
            foreach ($p in $paths) { [pscustomobject]@{ Path = $p; Sha256 = if (Test-Path -LiteralPath $p) { (Get-FileHash -LiteralPath $p).Hash } else { '' } } }
        }
        foreach ($f in @($found)) { $hashes[$f.Path] = $f.Sha256 }
    }
    return $hashes
}

function Read-SfcFindings([string]$folder, [long]$start, [scriptblock]$hashesOf, [string]$imageListing, [string]$storedList) {
    # What sfc /verifyonly found, read here from the files the VM's health check saved, copied whole into $folder: sfc's own output,
    # and its lines in the CBS log, from where the log was before sfc ran ($start, in bytes; all of it if the log was started anew
    # meanwhile). $hashesOf gives the SHA-256 of files in the VM by path. ok: sfc found nothing, or only what isn't a violation:
    # - A file that's the same as its _preview variant, which sfc doesn't flag: after its first start, a Future Platforms build runs
    #   eBPF's <name>_preview files as <name> (System32\ebpfapi.dll is then ebpfapi_preview.dll), while the component store has <name>
    #   as it was.
    # - Files only sfc's check of the drivers Windows has deployed (PnP) flags, each exactly as in Microsoft's image ($imageListing, the
    #   list of the image's files made before Windows first started): Microsoft's 24H2 image of September 2024 has bthmodem.sys in
    #   System32\drivers as it was deployed (26100.1), while its driver package, updated in the image, has 26100.1301.
    # - Images (no code) the component store lists another version of, each byte for byte one Microsoft shipped: exactly as in
    #   Microsoft's image, or an image an earlier scanned build has (the scanner stores each image file once in the assets branch, in
    #   images\, named by the first 16 or 20 hex digits of its SHA-256; $storedList is the branch's file list). The Beta and Experimental
    #   builds of December 4, 2026 (26320.10137 and 26340.10147) list a new StoreLogo.png for the MicrosoftWindows.Client.* system apps,
    #   but Windows keeps the one every earlier build has, on users' PCs too (sfc flags it again after repairing it).
    $r = [ordered]@{ ok = [IO.File]::ReadAllText((Join-Path $folder 'sfc.txt')) -match 'did not find any integrity violations'
                     details = @(); flagged = @(); variants = @(); pnp = @(); images = @(); pnpAsImage = $false; imagesAsImage = $false; imagesStored = $false
                     hashes = @{} }
    if ($r.ok) { return $r }
    $log = New-Object IO.MemoryStream
    $gz = New-Object IO.Compression.GZipStream ([IO.File]::OpenRead((Join-Path $folder 'CBS.log.gz'))), ([IO.Compression.CompressionMode]::Decompress)
    try { $gz.CopyTo($log) } finally { $gz.Close() }
    $from = if ($start -le $log.Length) { $start } else { 0 }
    $lines = [Text.Encoding]::UTF8.GetString($log.GetBuffer(), [int]$from, [int]($log.Length - $from)) -split '\r?\n'
    $details = @($lines | Where-Object { $_ -match '\[SR\] (Repairing file|Cannot repair)|Hashes for file member|^\s+(Expected|Actual):|\[Pnp\] Corrupt file:' })
    $r.pnp = @($details | ForEach-Object { if ($_ -match '\[Pnp\] Corrupt file: (.+)$') { $Matches[1].Trim() } } | Select-Object -Unique)
    $r.flagged = @($details | ForEach-Object { if ($_ -match '\[SR\] Repairing file \\\?\?\\(.+?) from store') { $Matches[1] -replace '\\\\', '\' } } | Select-Object -Unique)
    $variantOf = @{}
    foreach ($f in $r.flagged) {
        $variantOf[$f] = [IO.Path]::Combine([IO.Path]::GetDirectoryName($f), [IO.Path]::GetFileNameWithoutExtension($f) + '_preview' + [IO.Path]::GetExtension($f))
    }
    $r.hashes = & $hashesOf @(@($r.flagged) + @($variantOf.Values) + @($r.pnp) | Select-Object -Unique)
    $r.variants = @($r.flagged | Where-Object { $v = $variantOf[$_]; $r.hashes[$v] -and $v -notin $r.flagged -and $r.hashes[$_] -eq $r.hashes[$v] })
    $cannot = @($details -match 'Cannot repair').Count -gt 0
    $others = @($r.flagged | Where-Object { $_ -notin $r.variants })
    if ($r.flagged -and -not $others -and -not $r.pnp -and -not $cannot) { $r.ok = $true }
    if ($others -and -not $r.pnp -and -not $cannot -and
        -not @($others | Where-Object { [IO.Path]::GetExtension($_) -notin '.png', '.jpg', '.jpeg', '.gif', '.bmp', '.ico' })) { $r.images = $others }
    $pnpOnly = $r.pnp.Count -gt 0 -and -not @($details | Where-Object { $_ -notmatch '\[Pnp\] Corrupt file:' })
    $asImage = @(if ($pnpOnly) { $r.pnp } else { $r.images })
    if ($asImage -and (Test-Path $imageListing)) {
        $image = @{}
        $reader = New-Object IO.StreamReader (New-Object IO.Compression.GZipStream ([IO.File]::OpenRead($imageListing)), ([IO.Compression.CompressionMode]::Decompress))
        try { foreach ($row in ($reader.ReadToEnd() | ConvertFrom-Csv)) { $image[($row.path -replace '^[A-Za-z]:\\', '').ToLower()] = $row.sha256 } } finally { $reader.Close() }
        $unlike = @($asImage | Where-Object { $h = $image[($_ -replace '^[A-Za-z]:\\', '').ToLower()]; -not ($h -and $r.hashes[$_] -and $h -eq $r.hashes[$_]) })
        if (-not $unlike) {
            if ($pnpOnly) { $r.pnpAsImage = $true } else { $r.imagesAsImage = $true }
            $r.ok = $true
        }
    }
    if ($r.images -and -not $r.ok -and $storedList -and (Test-Path $storedList)) {
        $stored = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
        foreach ($p in [IO.File]::ReadLines($storedList)) { if ($p -match '^images/[^/]+/[0-9a-f]/([0-9a-f]{16}|[0-9a-f]{20})\.[a-z]+$') { [void]$stored.Add($Matches[1]) } }
        $unseen = @($r.images | Where-Object { $h = [string]$r.hashes[$_]; -not ($h.Length -eq 64 -and ($stored.Contains($h.Substring(0, 16)) -or $stored.Contains($h.Substring(0, 20)))) })
        if (-not $unseen) {
            $r.imagesStored = $true
            $r.ok = $true
        }
    }
    if (-not $details) { $details = @($lines | Where-Object { $_ -match '\[SR\]' } | Select-Object -Last 50) }
    $r.details = @($details | Select-Object -First 50)
    return $r
}

function Test-VmInstallation([string[]]$kbs) {
    # Checks, before the scan, that the VM's Windows is complete for its build. Any failure stops the run, so nothing is recorded.
    #   1. Windows' servicing: the build's cumulative update is installed, and no update is half installed or waiting for a restart
    #   2. DISM /ScanHealth: the files in the component store match their manifests, which Microsoft signs
    #   3. sfc /verifyonly: so do the installed system files
    #   4. verify-windows-files.py: the installed files against the SHA-256 hashes in Microsoft's file lists for the update (see there)
    $build = (Get-VmBuild).Split(' ')[0]
    if ($ExpectedBuild -and $build -ne $ExpectedBuild) { throw "The VM is at build $build, not $ExpectedBuild" }
    $ubr = [int]$build.Split('.')[1]
    $query = {
        param($imageRebootPending)
        $packages = @(Get-WindowsPackage -Online)
        $cbs = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing'
        $rebootPending = Test-Path "$cbs\RebootPending"
        @{ Rollups = @($packages | Where-Object { $_.PackageName -like 'Package_for_RollupFix~*' -and "$($_.PackageState)" -eq 'Installed' } | ForEach-Object { $_.PackageName })
           Unfinished = @($packages | Where-Object { "$($_.PackageState)" -in 'InstallPending', 'UninstallPending', 'PartiallyInstalled' } | ForEach-Object { "$($_.PackageName) ($($_.PackageState))" })
           RestartPending = ($rebootPending -and -not $imageRebootPending) -or (Test-Path "$cbs\PackagesPending") -or (Test-Path "$cbs\RebootInProgress")
           ImageRestartPending = $rebootPending -and $imageRebootPending  # (As Microsoft's image leaves it; see $script:ImageRebootPending)
           Packages = $packages.Count }
    }
    $servicing = Invoke-InVM -Retry -arguments $script:ImageRebootPending $query
    if ($servicing.RestartPending -or $servicing.Unfinished) {
        # Windows' setup leaves servicing work for the first restart, as on a new PC; a restart has to finish it
        Log 'Windows has servicing work pending until a restart; restarting the VM first'
        Restart-ScanVM
        Set-VmNetwork
        $servicing = Invoke-InVM -Retry -arguments $script:ImageRebootPending $query
    }
    # The cumulative update's package is named after the build it brings, in the shared base build (26100.9818 for 26300.9818)
    $rollup = @($servicing.Rollups | Where-Object { $_ -match "~~\d+\.$ubr\." })
    Log "Servicing: $($servicing.Packages) packages; cumulative update package $(if ($rollup) { $rollup[0] } else { 'missing' }); $($servicing.Unfinished.Count) unfinished; restart pending: $($servicing.RestartPending)$(if ($servicing.ImageRestartPending) { ' (not counting the one Microsoft''s image leaves pending)' })"

    # DISM /ScanHealth and sfc /verifyonly run in the VM, which saves what they wrote and the whole CBS log as files; the host copies
    # them whole (to health\ in the output, kept with the run's artifacts) and reads them itself (Read-SfcFindings)
    $health = (Invoke-VmTask 'ScanHealth' -timeoutMinutes 150 -script @'
try {
    New-Item -ItemType Directory -Force C:\scan\health | Out-Null
    Write-Log 'DISM /Cleanup-Image /ScanHealth'
    $dism = @(& dism.exe /English /Online /Cleanup-Image /ScanHealth)
    $dismCode = $LASTEXITCODE
    [IO.File]::WriteAllLines('C:\scan\health\dism.txt', [string[]]$dism)
    $dism | Where-Object { $_.Trim() } | Select-Object -Last 2 | ForEach-Object { Write-Log $_.Trim() }
    Write-Log 'sfc /verifyonly'
    $cbsLog = 'C:\Windows\Logs\CBS\CBS.log'
    $start = if (Test-Path $cbsLog) { (Get-Item $cbsLog).Length } else { 0 }  # (Where sfc's lines start in the CBS log)
    $sfc = ((& sfc.exe /verifyonly) -join "`n") -replace "`0", ''  # sfc writes UTF-16
    $sfcCode = $LASTEXITCODE
    [IO.File]::WriteAllText('C:\scan\health\sfc.txt', $sfc)
    $sfc -split "`n" | Where-Object { $_.Trim() } | Select-Object -Last 2 | ForEach-Object { Write-Log $_.Trim() }
    # The whole CBS log, gzipped, read with the sharing that lets CBS go on writing to it
    $in = [IO.File]::Open($cbsLog, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]'ReadWrite, Delete')
    try {
        $out = New-Object IO.Compression.GZipStream ([IO.File]::Create('C:\scan\health\CBS.log.gz')), ([IO.Compression.CompressionMode]::Compress)
        try { $in.CopyTo($out) } finally { $out.Close() }
    } finally { $in.Close() }
    Write-Result (@{ dismCode = $dismCode; sfcCode = $sfcCode; cbsLogStart = $start } | ConvertTo-Json -Compress)
} catch { Write-Result (@{ error = $_.Exception.Message } | ConvertTo-Json -Compress) }
'@) | ConvertFrom-Json
    $dismOk = $false
    $sfcFindings = $null
    if (-not $health.error) {
        $healthDir = Join-Path $OutputDir 'health'
        New-Item -ItemType Directory -Force $healthDir | Out-Null
        $s = Get-VmSession
        foreach ($f in 'dism.txt', 'sfc.txt', 'CBS.log.gz') { Copy-Item -FromSession $s -Path "C:\scan\health\$f" -Destination $healthDir -Force -ErrorAction Stop }
        $dismOk = [IO.File]::ReadAllText((Join-Path $healthDir 'dism.txt')) -match 'No component store corruption detected'
        $sfcFindings = Read-SfcFindings $healthDir ([long]$health.cbsLogStart) ${function:Get-VmFileHashes} (Join-Path $WorkDir 'image-files.csv.gz') $ResourcesKnown
    }

    $files = $null
    if ($kbs) {
        Copy-ScannerToVM
        # The other updates installed in the VM replace files too: the .NET Framework update that comes with the enablement package,
        # what the Windows Update pass installed, and what the image came with. Windows lists them all as installed updates.
        $installed = @(Invoke-InVM -Retry { Get-HotFix | ForEach-Object { $_.HotFixID } })
        $others = @(@($installed) + @(foreach ($report in 'enablement-package.json', 'windows-update.json') {
            $path = Join-Path $OutputDir $report
            if (Test-Path $path) { @((Get-Content $path -Raw | ConvertFrom-Json).kbs) }
        }) | Where-Object { $_ -match '^KB\d+$' -and $_ -notin $kbs } | Select-Object -Unique)
        $arguments = @($kbs | ForEach-Object { "--kb $_" }) + @($others | ForEach-Object { "--other-kb $_" })
        $image = Join-Path $WorkDir 'image-files.csv.gz'
        if (Test-Path $image) {
            Copy-ToVM $image 'C:\scan\image-files.csv.gz'
            $arguments += '--image C:\scan\image-files.csv.gz'
        } else {
            Log "No list of the image's files ($image); files no update lists can't be checked"
        }
        $code = Invoke-VmTask 'ScanFiles' -timeoutMinutes 180 -script (@'
try {
    Set-Location C:\scan
    # Python checks certificates against the Windows certificate store, which fetches the root certificates it lacks only when
    # Windows itself connects, so connect once from PowerShell
    foreach ($url in 'https://learn.microsoft.com/', 'https://support.microsoft.com/', 'https://go.microsoft.com/', 'https://download.microsoft.com/') {
        try { Invoke-WebRequest $url -UseBasicParsing -Method Head -TimeoutSec 60 | Out-Null } catch { }
    }
    & C:\scan\python\python.exe verify-windows-files.py check __ARGUMENTS__ --cache-dir C:\scan\kb --out C:\scan\verification-files.json --inventory C:\scan\files.csv.gz 2>&1 | ForEach-Object { Write-Log "$_" }
    Write-Result $LASTEXITCODE
} catch { Write-Result "error $($_.Exception.Message)" }
'@).Replace('__ARGUMENTS__', ($arguments -join ' '))
        $s = Get-VmSession
        foreach ($f in 'verification-files.json', 'files.csv.gz') { Copy-Item -FromSession $s -Path "C:\scan\$f" -Destination $OutputDir -Force -ErrorAction SilentlyContinue }
        $files = @{ exitCode = $code; report = 'verification-files.json' }
    } else {
        Log $(if ($InsiderChannel) { "No file lists to check the files against (Microsoft doesn't publish them for Insider builds)" } else { 'No update to check the files against (the build has no cumulative update of its own)' })
    }

    if ($sfcFindings.variants) { Log "sfc: these files are the _preview variants the build has next to them, as Windows runs them: $($sfcFindings.variants -join ', ')" }
    if ($sfcFindings.pnpAsImage) { Log "sfc: only its check of deployed drivers flags files, each exactly as in Microsoft's image: $($sfcFindings.pnp -join ', ')" }
    if ($sfcFindings.imagesAsImage) { Log "sfc: only images (no code) differ from what the component store lists, each exactly as in Microsoft's image: $($sfcFindings.images -join ', ')" }
    if ($sfcFindings.imagesStored) { Log "sfc: only images (no code) differ from what the component store lists, each byte for byte one an earlier scanned build has: $($sfcFindings.images -join ', ')" }
    Save-Report 'verification.json' @{ build = $build; servicing = $servicing; cumulativeUpdatePackage = $rollup; health = $health; dism = $dismOk; sfc = $sfcFindings; files = $files }
    $failures = @()
    # (An Insider build installed as a feature update can be all in its base packages, with no cumulative update of its own)
    if (-not $rollup -and -not $InsiderChannel) { $failures += "no installed cumulative update package for build $build" }
    if ($servicing.Unfinished) { $failures += "unfinished packages: $($servicing.Unfinished -join ', ')" }
    if ($servicing.RestartPending) { $failures += 'a restart is pending' }
    if ($health.error) { $failures += "health checks failed: $($health.error)" }
    else {
        if (-not $dismOk) { $failures += "DISM /ScanHealth found problems (exit code $($health.dismCode)); see health\dism.txt" }
        if (-not $sfcFindings.ok) { $failures += "sfc /verifyonly found integrity violations: $($sfcFindings.details -join ' | ') (the whole CBS log is health\CBS.log.gz)" }
    }
    if ($files -and $files.exitCode -ne '0') { $failures += "the file check found problems or failed ($($files.exitCode)); see verification-files.json" }
    if ($failures) { throw "The VM's Windows isn't what build $build should be: $($failures -join '; ')" }
    Log "Verified build $build"
}

# ---------------------------------------------------------------------------
# Scan inside the VM
# ---------------------------------------------------------------------------

function Copy-ToVM([string]$path, [string]$destination) {
    # Copy-VMFile goes through the VM's guest service interface, which is much faster than a PowerShell Direct session (about 3 MB/s)
    try {
        Copy-VMFile -Name $VmName -SourcePath $path -DestinationPath $destination -CreateFullPath -FileSource Host -Force
    } catch {
        Log "Copy-VMFile failed ($($_.Exception.Message)); copying through PowerShell Direct instead"
        Copy-Item -ToSession (Get-VmSession) -Path $path -Destination $destination -Force
    }
}

function Copy-ScannerToVM {
    # The VM gets the runner's Python and the scanner's files, for the checks and the scan. Python goes in as one zip with what the
    # scanner needs: the interpreter and the standard library, without tests, Tcl/Tk, IDLE, installed packages and the like (6,000
    # files otherwise).
    if (-not (Invoke-InVM -Retry { Test-Path C:\scan\python\python.exe })) {
        $python = Split-Path -Parent (Get-Command python.exe).Source
        $stage = Join-Path $WorkDir 'python-stage'
        $zip = Join-Path $WorkDir 'python.zip'
        Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
        Remove-Item $zip -Force -ErrorAction SilentlyContinue
        & robocopy.exe $python $stage /E /NFL /NDL /NJH /NJS /NP /XD test tests idlelib tkinter turtledemo tcl site-packages ensurepip __pycache__ Doc include libs Scripts | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "Copying Python failed (robocopy exit code $LASTEXITCODE)" }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::CreateFromDirectory($stage, $zip)
        Log ("Copying Python ({0} from {1}, {2:N0} MB zipped) into the VM" -f (& "$python\python.exe" --version), $python, ((Get-Item $zip).Length / 1MB))
        Invoke-InVM -Retry { Remove-Item C:\scan -Recurse -Force -ErrorAction SilentlyContinue; New-Item -ItemType Directory -Force C:\scan | Out-Null }
        Copy-ToVM $zip 'C:\scan\python.zip'
        Invoke-InVM {
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            [IO.Compression.ZipFile]::ExtractToDirectory('C:\scan\python.zip', 'C:\scan\python')
            Remove-Item C:\scan\python.zip
        }
    }
    foreach ($f in 'scan-symbols.py', 'scan-features.ps1', 'download-vivetool.ps1', 'verify-windows-files.py', 'microsoft_learn.py', 'run-super-god-mode.ps1', 'trace-features.ps1', 'summarize-trace.py') {
        Copy-Item -ToSession (Get-VmSession) -Path (Join-Path $RepoDir "scripts\$f") -Destination C:\scan\ -Force
    }
}

function Invoke-TraceInVM {
    # Which features Windows checks while it runs (trace-features.ps1), from a restart on so that boot and sign-in are in the trace, and
    # then what opening Super God Mode's pages and folders checks. It comes in addition to the scan, so a failure only means the build's
    # data has no trace. It runs after the scan and Super God Mode, since the restart and what the trace opens change the VM.
    try {
        $prepared = Invoke-VmTask 'TracePrepare' -timeoutMinutes 10 -script @'
try { & C:\scan\trace-features.ps1 -Prepare *>&1 | ForEach-Object { Write-Log "$_" }; Write-Result 'ok' } catch { Write-Result "error $($_.Exception.Message)" }
'@
        if ($prepared -ne 'ok') { throw $prepared }
        Restart-ScanVM -AnyPending
        Set-VmNetwork
        $trace = Invoke-VmTask 'FeatureTrace' -timeoutMinutes 130 -script @'
try {
    & C:\scan\trace-features.ps1 -OutputDir C:\scan\output-temp\trace -SuperGodModeDir C:\scan\output-temp\super-god-mode -Python C:\scan\python\python.exe *>&1 | ForEach-Object { Write-Log "$_" }
    Write-Result 'ok'
} catch { Write-Result "error $($_.Exception.Message)" }
'@
        if ($trace -ne 'ok') { Log "The feature trace didn't run: $trace" }
    } catch {
        Log "The feature trace didn't run: $($_.Exception.Message)"
    }
}

function Invoke-ScanInVM([string]$resultsCache) {
    # The scan runs the way the regular workflow runs it on the runner (with -TraceOnly, only Super God Mode and the trace)
    Copy-ScannerToVM
    if ($TraceOnly) {
        Log 'No scan (-TraceOnly): Super God Mode, for the trace''s targets, and the feature trace'
    } else {
    if ($resultsCache -and (Test-Path $resultsCache)) { Copy-ToVM $resultsCache 'C:\scan\symbol-cache.json' }

    Log 'Running the scan inside the VM'
    $result = Invoke-VmTask 'ScanFeatures' -timeoutMinutes 240 -script @'
try {
    Set-Location C:\scan
    $env:PATH = "C:\scan\python;C:\scan\python\Scripts;$env:PATH"
    & .\download-vivetool.ps1 *>&1 | Select-Object -Last 2 | ForEach-Object { Write-Log "$_" }
    & python.exe scan-symbols.py --component-store --results-cache symbol-cache.json --names-out extracted-names.txt --json-out symbol-features.json 2>&1 | ForEach-Object { Write-Log "$_" }
    if ($LASTEXITCODE -ne 0) { throw "scan-symbols.py failed ($LASTEXITCODE)" }
    & .\scan-features.ps1 *>&1 | Select-Object -Last 5 | ForEach-Object { Write-Log "$_" }
    if (-not (Test-Path C:\scan\output-temp\summary.json)) { throw 'scan-features.ps1 wrote no summary.json' }
    Write-Result 'ok'
} catch { Write-Result "error $($_.Exception.Message)" }
'@
    if ($result -ne 'ok') { throw "The scan inside the VM failed: $result" }
    }

    # Super God Mode's statistics, as the VM's user would get them. They come in addition to the scan, so a failure only means the
    # build's data has none (run-super-god-mode.ps1 reports its own failures in run.json and still succeeds).
    try {
        $godMode = Invoke-VmTask 'SuperGodMode' -AsUser -timeoutMinutes 60 -script @'
try {
    & C:\scan\run-super-god-mode.ps1 -OutputDir C:\scan\output-temp\super-god-mode *>&1 | ForEach-Object { Write-Log "$_" }
    Write-Result 'ok'
} catch { Write-Result "error $($_.Exception.Message)" }
'@
        if ($godMode -ne 'ok') { Log "Super God Mode didn't run: $godMode" }
    } catch {
        Log "Super God Mode didn't run: $($_.Exception.Message)"
    }

    if (-not $SkipTrace) { Invoke-TraceInVM }

    Log "Copying the results to $OutputDir"
    $s = Get-VmSession
    Copy-Item -FromSession $s -Path C:\scan\output-temp\* -Destination $OutputDir -Recurse -Force
    if ($TraceOnly) {
        # Which build the trace is of, for the workflow and update-data.py, which adds only the trace to the build's data
        if (-not (Test-Path (Join-Path $OutputDir 'trace\trace.json'))) { throw 'The feature trace inside the VM made no trace.json (see above)' }
        @{ fullBuild = (Get-VmBuild).Split(' ')[0]; architecture = 'AMD64'; traceOnly = $true } | ConvertTo-Json | Set-Content (Join-Path $OutputDir 'summary.json') -Encoding UTF8
        return
    }
    foreach ($f in 'symbol-features.json', 'extracted-names.txt') { Copy-Item -FromSession $s -Path "C:\scan\$f" -Destination $OutputDir -Force }
    if ($resultsCache) { Copy-Item -FromSession $s -Path C:\scan\symbol-cache.json -Destination $resultsCache -Force }
    Add-ScanNotes
}

function Invoke-ResourceScan([string]$build) {
    # What the build's files hold besides code (scan-resources.py: icons, UI text, APIs, policies, registry keys, ...), read from the
    # VM's disk on the runner once Windows has shut down, which also makes the registry hives and the scheduled tasks readable. The
    # list of every file that the VM's check made (files.csv.gz) goes with it. Outside -ResourcesOnly, a failure only means the
    # build has no resource data this time.
    try {
        # The scheduled tasks this script ran its steps with (Invoke-VmTask's, whose scripts are in C:\scan-tasks, and the trace's, in
        # C:\scan) are the scan's, not the build's: they're removed first, or the build's scheduled tasks would include them
        $removed = Invoke-InVM -Retry {
            $tasks = @(Get-ScheduledTask -TaskPath '\' | Where-Object { @($_.Actions | Where-Object { $_.Arguments -match 'C:\\scan(-tasks)?\\' }).Count })
            $tasks | Unregister-ScheduledTask -Confirm:$false
            $tasks | ForEach-Object { $_.TaskName }
        }
        Log "Removed the scan's own scheduled tasks: $(@($removed) -join ', ')"
        Close-VmSession
        Log 'Shutting Windows down to read the VM''s disk'
        Stop-VM -Name $VmName -Force  # A shutdown through Windows, not a power-off
        $vhd = (Get-VMHardDiskDrive -VMName $VmName | Select-Object -First 1).Path
        for ($attempt = 1; ; $attempt++) {
            # Hyper-V can hold on to the disk for a moment after the VM has stopped
            try { $disk = Mount-VHD -Path $vhd -ReadOnly -Passthru -ErrorAction Stop | Get-Disk; break } catch {
                if ($attempt -ge 12) { throw }
                Start-Sleep -Seconds 5
            }
        }
        try {
            $part = Get-Partition -DiskNumber $disk.Number | Where-Object Type -eq 'Basic' | Sort-Object Size -Descending | Select-Object -First 1
            if (-not $part.DriveLetter -or $part.DriveLetter -eq [char]0) {
                $part | Add-PartitionAccessPath -AssignDriveLetter
                $part = Get-Partition -DiskNumber $disk.Number -PartitionNumber $part.PartitionNumber
            }
            $root = "$($part.DriveLetter):\"
            $arguments = @('--root', $root, '--build', "$build-AMD64", '--out', (Join-Path $OutputDir 'resources'))
            $inventory = Join-Path $OutputDir 'files.csv.gz'
            if (Test-Path $inventory) { $arguments += @('--inventory', $inventory) }
            if ($ResourcesKnown -and (Test-Path $ResourcesKnown)) { $arguments += @('--known', $ResourcesKnown) }
            Log "Reading the resource data from the VM's disk ($root)"
            $ErrorActionPreference = 'Continue'  # Windows PowerShell turns a native command's error output into errors
            & python.exe (Join-Path $RepoDir 'scripts\scan-resources.py') @arguments 2>&1 | ForEach-Object { Log "$_" }
            $code = $LASTEXITCODE
            $ErrorActionPreference = 'Stop'
            if ($code -ne 0) { throw "scan-resources.py failed ($code)" }
        } finally {
            Dismount-VHD -Path $vhd
        }
    } catch {
        if ($ResourcesOnly) { throw }
        Log "No resource data for this build: $($_.Exception.Message)"
        # (Also on the run's page. The step ends with the exit code of the last program it ran, scan-resources.py's, which would fail the
        # job and lose the build's other data with it, as it did 29728.1002's on December 15)
        Write-Host "::warning::No resource data for ${build}: $($_.Exception.Message)"
        $global:LASTEXITCODE = 0
    }
}

# ---------------------------------------------------------------------------

$esd = $null; $updateUrls = $null; $insiderImage = $null
if ($Step -in 'All', 'Image', 'Disk') {
    if ($InsiderChannel) { $insiderImage = Get-InsiderImage }
    elseif ($ImageChannels[$Version]) { $insiderImage = Get-InsiderImage $ImageChannels[$Version].Image -ImageOnly -AppsChannel $ImageChannels[$Version].Apps }  # (26H1)
    else { $esd = Get-BaseImage }
}
if ($Step -eq 'All' -and $esd -and -not $InsiderChannel -and $EnablementPackageKbs[$Version] -and
    -not $KnownEnablementPackages[$EnablementPackageKbs[$Version]] -and
    (-not $ExpectedBuild -or ($ExpectedBuild -split '\.')[0] -ne ((Split-Path $esd -Leaf) -split '\.')[0])) {
    Start-WsusLookup $EnablementPackageKbs[$Version]  # The image isn't the target version, so the VM will need the enablement package
}
if ($Step -in 'All', 'Download', 'Install', 'Verify' -and $Kb) { $updateUrls = Get-CumulativeUpdate }  # A version's first release can be its enablement package alone
if ($Step -in 'All', 'Disk') { New-ScanDisk $esd $insiderImage | Out-Null }
if ($Step -in 'All', 'VM', 'Install', 'FeatureUpdate', 'Updates', 'Apps', 'Verify', 'Scan', 'Trace', 'Resources') {
    $firstStart = -not (Get-VM -Name $VmName -ErrorAction SilentlyContinue)  # (New-ScanDisk removes the VM of the old disk)
    Start-ScanVM
    $script:VmSession = Wait-ScanVM
    if ($firstStart) { Save-ImageRebootPending }
    Set-VmNetwork
    Log "VM build: $(Get-VmBuild)"
}
if ($Step -in 'All', 'Install' -and $updateUrls) {
    $current = (Get-VmBuild).Split(' ')[0]
    if ($ExpectedBuild -and [version]$current -ge [version]$ExpectedBuild) {
        Log "The VM is at build $current already"
    } else {
        Install-CumulativeUpdate $updateUrls
        Clear-ImageRebootPending
        Restart-ScanVM
        Set-VmNetwork
        Log "VM build after the cumulative update: $(Get-VmBuild)"
    }
}
if ($Step -in 'All', 'FeatureUpdate') {
    if ($InsiderChannel) {
        Install-InsiderBuild
    } elseif (Install-TargetVersion) {
        Clear-ImageRebootPending
        Restart-ScanVM
        Set-VmNetwork
    }
    Log "VM build after the feature update: $(Get-VmBuild)"
}
if ($Step -in 'All', 'Updates') { Install-OtherUpdates }
if ($Step -in 'All', 'Apps' -and -not $ResourcesOnly) { Update-StoreApps }  # (Store apps' files aren't in the resource data)
if ($Step -in 'All', 'Verify') {
    # A last restart after all the updates, as a PC gets, so the checks and then the scan see Windows as it starts from now on
    # (restarting after the checks could change what they checked)
    Restart-ScanVM
    Set-VmNetwork
    # The target update first, then the checkpoint updates the Microsoft Update Catalog lists with it
    $kbs = @(@(if ($Kb) { $Kb.ToUpper() }) + @($updateUrls | ForEach-Object { if ($_ -match '-(kb\d+)-') { $Matches[1].ToUpper() } }) | Where-Object { $_ } | Select-Object -Unique)
    Test-VmInstallation $kbs
}
if ($Step -in 'All', 'Scan', 'Resources') {
    $build = (Get-VmBuild).Split(' ')[0]
    if ($ExpectedBuild -and $build -ne $ExpectedBuild) { throw "The VM is at build $build, not $ExpectedBuild" }
}
if ($Step -in 'All', 'Scan' -and -not $ResourcesOnly) { Invoke-ScanInVM (Join-Path $RepoDir 'data\symbol-cache-AMD64.json') }
if ($Step -in 'All', 'Resources' -and -not $TraceOnly) {
    Invoke-ResourceScan $build
    if ($ResourcesOnly) {
        # Which build the resource data is of, for the workflow (nothing of the build's feature data changes)
        @{ fullBuild = $build; architecture = 'AMD64'; resourcesOnly = $true } | ConvertTo-Json | Set-Content (Join-Path $OutputDir 'summary.json') -Encoding UTF8
    }
}
if ($Step -eq 'Trace') {
    # Only the feature trace (the scan has its own), with what's in the VM: Super God Mode's statistics if the scan made them
    Copy-ScannerToVM
    Invoke-TraceInVM
    Copy-Item -FromSession (Get-VmSession) -Path C:\scan\output-temp\trace -Destination $OutputDir -Recurse -Force -ErrorAction SilentlyContinue
}
Log "Done: $Step"
