[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)]
    [ValidateSet('status','list','walk','walkstream','copy','delete','open','thumbnail')]
    [string]$Action,
    [string]$RelativePath = '',
    [string]$Destination = '',
    [Int64]$ExpectedSize = 0
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Set-StrictMode -Version 2.0
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$OutputEncoding = [Console]::OutputEncoding

$MediaExtRegex = '(?i)\.(jpg|jpeg|heic|heif|png|gif|webp|bmp|tif|tiff|dng|mov|mp4|m4v|3gp|avi|mkv|mts|m2ts|mp3|m4a|aac|wav|flac|alac|aiff|aif)$'

function Emit-Json([object]$Object) {
    $Object | ConvertTo-Json -Depth 8 -Compress | Write-Output
}

function Get-IPhoneRoot {
    $shell = New-Object -ComObject Shell.Application
    $thisPC = $shell.Namespace(17) # ssfDRIVES / This PC
    if ($null -eq $thisPC) { return $null }

    $phones = @()
    foreach ($item in @($thisPC.Items())) {
        try {
            $name = [string]$item.Name
            if ($name -match '(?i)iPhone') {
                $phones += $item
            }
        } catch {}
    }
    if ($phones.Count -eq 0) { return $null }
    return [pscustomobject]@{ Shell = $shell; Item = $phones[0]; Name = [string]$phones[0].Name }
}

function Get-FolderItems([object]$Folder) {
    $out = @()
    foreach ($i in @($Folder.Items())) { $out += $i }
    return @($out)
}

function Get-ItemSize([object]$Item) {
    try {
        $v = $Item.ExtendedProperty('System.Size')
        if ($null -ne $v -and "$v" -ne '') { return [Int64]$v }
    } catch {}
    try {
        if ($null -ne $Item.Size) { return [Int64]$Item.Size }
    } catch {}
    return [Int64]0
}

function Get-ItemModified([object]$Item) {
    try {
        $v = $Item.ExtendedProperty('System.DateModified')
        if ($null -eq $v -or "$v" -eq '') { return $null }
        $dt = [DateTime]$v
        return $dt.ToUniversalTime().ToString('o')
    } catch {}
    try {
        $v = $Item.ModifyDate
        if ($null -ne $v) {
            $dt = [DateTime]$v
            return $dt.ToUniversalTime().ToString('o')
        }
    } catch {}
    return $null
}

function Join-DevicePath([string]$Base, [string]$Name) {
    if ([string]::IsNullOrWhiteSpace($Base)) { return $Name }
    return ($Base.TrimEnd('\') + '\' + $Name)
}

function Split-DevicePath([string]$Path) {
    if ([string]::IsNullOrWhiteSpace($Path)) { return @() }
    return @($Path -split '\\' | Where-Object { $_ -ne '' })
}

function Resolve-IPhonePath([object]$Phone, [string]$Path) {
    $folder = $Phone.Item.GetFolder
    if ($null -eq $folder) { return $null }
    $parts = @(Split-DevicePath $Path)
    if ($parts.Count -eq 0) {
        return [pscustomobject]@{ Item = $Phone.Item; Folder = $folder; ParentFolder = $null }
    }

    $parent = $null
    $matched = $null
    for ($p = 0; $p -lt $parts.Count; $p++) {
        $part = $parts[$p]
        $matched = $null
        foreach ($candidate in @(Get-FolderItems $folder)) {
            try {
                if ([string]$candidate.Name -eq $part) { $matched = $candidate; break }
            } catch {}
        }
        if ($null -eq $matched) { return $null }
        $parent = $folder
        if ($p -lt ($parts.Count - 1)) {
            $isFolder = $false
            try { $isFolder = [bool]$matched.IsFolder } catch {}
            if (-not $isFolder) { return $null }
            $folder = $matched.GetFolder
            if ($null -eq $folder) { return $null }
        }
    }

    $childFolder = $null
    try { if ([bool]$matched.IsFolder) { $childFolder = $matched.GetFolder } } catch {}
    return [pscustomobject]@{ Item = $matched; Folder = $childFolder; ParentFolder = $parent }
}

function Item-ToRecord([object]$Item, [string]$BasePath) {
    $isFolder = $false
    try { $isFolder = [bool]$Item.IsFolder } catch {}
    $name = [string]$Item.Name
    return [pscustomobject]@{
        name = $name
        relative_path = (Join-DevicePath $BasePath $name)
        is_folder = $isFolder
        size = $(if ($isFolder) { [Int64]0 } else { Get-ItemSize $Item })
        modified = $(Get-ItemModified $Item)
    }
}

function Find-DefaultMediaPath([object]$Phone) {
    try {
        $root = $Phone.Item.GetFolder
        foreach ($storage in @(Get-FolderItems $root)) {
            $isFolder = $false
            try { $isFolder = [bool]$storage.IsFolder } catch {}
            if (-not $isFolder) { continue }
            $storageName = [string]$storage.Name
            $sf = $storage.GetFolder
            foreach ($child in @(Get-FolderItems $sf)) {
                try {
                    if ([bool]$child.IsFolder -and ([string]$child.Name -eq 'DCIM')) {
                        return ($storageName + '\DCIM')
                    }
                } catch {}
            }
        }
    } catch {}
    return ''
}

function Get-DeleteVerb([object]$Item) {
    try {
        foreach ($verb in @($Item.Verbs())) {
            $name = ([string]$verb.Name).Replace('&','').Trim()
            if ($name -match '^(?i)(delete|remove|eliminar|supprimer|löschen|excluir|cancella)$') { return $verb }
        }
    } catch {}
    return $null
}

try {
    $phone = Get-IPhoneRoot

    if ($Action -eq 'status') {
        if ($null -eq $phone) {
            Emit-Json ([pscustomobject]@{
                ok = $true
                connected = $false
                name = $null
                default_path = ''
                message = 'No iPhone found. Unlock it, tap Trust if asked, and reconnect USB.'
            })
            exit 0
        }
        Emit-Json ([pscustomobject]@{
            ok = $true
            connected = $true
            name = $phone.Name
            default_path = (Find-DefaultMediaPath $phone)
            message = 'Connected'
        })
        exit 0
    }

    if ($null -eq $phone) {
        throw 'No iPhone found in This PC. Unlock the iPhone, tap Trust if asked, and reconnect USB.'
    }

    if ($Action -eq 'list') {
        $resolved = Resolve-IPhonePath $phone $RelativePath
        if ($null -eq $resolved -or $null -eq $resolved.Folder) {
            throw "Cannot open iPhone folder: $RelativePath"
        }
        $items = @()
        foreach ($item in @(Get-FolderItems $resolved.Folder)) {
            $items += Item-ToRecord $item $RelativePath
        }
        Emit-Json ([pscustomobject]@{ ok=$true; path=$RelativePath; items=@($items) })
        exit 0
    }

    if ($Action -eq 'walk') {
        $resolved = Resolve-IPhonePath $phone $RelativePath
        if ($null -eq $resolved -or $null -eq $resolved.Folder) {
            throw "Cannot open iPhone folder: $RelativePath"
        }
        $result = New-Object System.Collections.ArrayList
        function Walk-Folder([object]$Folder, [string]$BasePath) {
            foreach ($item in @(Get-FolderItems $Folder)) {
                $isFolder = $false
                try { $isFolder = [bool]$item.IsFolder } catch {}
                $name = [string]$item.Name
                $childPath = Join-DevicePath $BasePath $name
                if ($isFolder) {
                    try { Walk-Folder $item.GetFolder $childPath } catch {}
                } elseif ($name -match $MediaExtRegex) {
                    [void]$result.Add((Item-ToRecord $item $BasePath))
                }
            }
        }
        Walk-Folder $resolved.Folder $RelativePath
        Emit-Json ([pscustomobject]@{ ok=$true; path=$RelativePath; items=@($result) })
        exit 0
    }

    if ($Action -eq 'walkstream') {
        $resolved = Resolve-IPhonePath $phone $RelativePath
        if ($null -eq $resolved -or $null -eq $resolved.Folder) {
            throw "Cannot open iPhone folder: $RelativePath"
        }

        # NDJSON streaming scan. Sending batches keeps the COM walk in ONE PowerShell
        # process while allowing the local web UI to show progress and persist results
        # incrementally instead of waiting for one giant JSON document at the end.
        $script:scanBatch = New-Object System.Collections.ArrayList
        $script:scanCount = [Int64]0
        $script:scanBytes = [Int64]0
        $script:lastProgress = [DateTime]::UtcNow

        function Flush-ScanBatch([bool]$Force = $false) {
            if ($script:scanBatch.Count -le 0) { return }
            if ((-not $Force) -and $script:scanBatch.Count -lt 64) { return }
            $payload = @($script:scanBatch.ToArray())
            $script:scanBatch.Clear()
            Emit-Json ([pscustomobject]@{
                type = 'batch'
                items = $payload
                count = $script:scanCount
                bytes = $script:scanBytes
            })
        }

        function Walk-StreamFolder([object]$Folder, [string]$BasePath) {
            foreach ($item in @(Get-FolderItems $Folder)) {
                $isFolder = $false
                try { $isFolder = [bool]$item.IsFolder } catch {}
                $name = [string]$item.Name
                $childPath = Join-DevicePath $BasePath $name
                if ($isFolder) {
                    try { Walk-StreamFolder $item.GetFolder $childPath } catch {}
                } elseif ($name -match $MediaExtRegex) {
                    $record = Item-ToRecord $item $BasePath
                    [void]$script:scanBatch.Add($record)
                    $script:scanCount++
                    $script:scanBytes += [Int64]$record.size
                    Flush-ScanBatch $false
                    if ((([DateTime]::UtcNow - $script:lastProgress).TotalSeconds) -ge 1.0) {
                        Emit-Json ([pscustomobject]@{
                            type = 'progress'
                            count = $script:scanCount
                            bytes = $script:scanBytes
                            path = $record.relative_path
                        })
                        $script:lastProgress = [DateTime]::UtcNow
                    }
                }
            }
        }

        Emit-Json ([pscustomobject]@{ type='start'; path=$RelativePath })
        Walk-StreamFolder $resolved.Folder $RelativePath
        Flush-ScanBatch $true
        Emit-Json ([pscustomobject]@{
            type = 'done'
            path = $RelativePath
            count = $script:scanCount
            bytes = $script:scanBytes
        })
        exit 0
    }

    if ($Action -eq 'open') {
        if ([string]::IsNullOrWhiteSpace($RelativePath)) {
            $phone.Item.InvokeVerb('open')
        } else {
            $resolved = Resolve-IPhonePath $phone $RelativePath
            if ($null -eq $resolved) { throw "Cannot find iPhone item: $RelativePath" }
            $resolved.Item.InvokeVerb('open')
        }
        Emit-Json ([pscustomobject]@{ ok=$true; opened=$true })
        exit 0
    }


    if ($Action -eq 'thumbnail') {
        if ([string]::IsNullOrWhiteSpace($Destination)) { throw 'Thumbnail destination path is required.' }
        $resolved = Resolve-IPhonePath $phone $RelativePath
        if ($null -eq $resolved) { throw "Cannot find iPhone item: $RelativePath" }
        $isFolder = $false
        try { $isFolder = [bool]$resolved.Item.IsFolder } catch {}
        if ($isFolder) { throw 'Cannot get a thumbnail for a folder.' }

        $parent = Split-Path -Parent $Destination
        if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
        try { Remove-Item -Force -LiteralPath $Destination -ErrorAction SilentlyContinue } catch {}

        # Windows Shell often exposes the device-provided MTP/WPD thumbnail stream.
        # This avoids copying an entire large video just to show its preview frame.
        $streamObj = $null
        try { $streamObj = $resolved.Item.ExtendedProperty('System.ThumbnailStream') } catch {}
        if ($null -eq $streamObj) {
            Emit-Json ([pscustomobject]@{ ok=$true; thumbnail=$false; reason='No Shell thumbnail stream was exposed for this item.' })
            exit 0
        }

        $fs = $null
        $readPtr = [IntPtr]::Zero
        try {
            $stream = [System.Runtime.InteropServices.ComTypes.IStream]$streamObj
            $fs = [System.IO.File]::Open($Destination, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)
            $buffer = New-Object byte[] 65536
            $readPtr = [System.Runtime.InteropServices.Marshal]::AllocCoTaskMem(4)
            while ($true) {
                [System.Runtime.InteropServices.Marshal]::WriteInt32($readPtr, 0)
                $stream.Read($buffer, $buffer.Length, $readPtr)
                $read = [System.Runtime.InteropServices.Marshal]::ReadInt32($readPtr)
                if ($read -le 0) { break }
                $fs.Write($buffer, 0, $read)
            }
            $fs.Flush()
            $fs.Dispose(); $fs = $null
            $length = [Int64](Get-Item -LiteralPath $Destination).Length
            if ($length -le 0) {
                Remove-Item -Force -LiteralPath $Destination -ErrorAction SilentlyContinue
                Emit-Json ([pscustomobject]@{ ok=$true; thumbnail=$false; reason='The Shell thumbnail stream was empty.' })
                exit 0
            }
            Emit-Json ([pscustomobject]@{ ok=$true; thumbnail=$true; path=$Destination; size=$length })
            exit 0
        } catch {
            try { if ($null -ne $fs) { $fs.Dispose() } } catch {}
            try { Remove-Item -Force -LiteralPath $Destination -ErrorAction SilentlyContinue } catch {}
            Emit-Json ([pscustomobject]@{ ok=$true; thumbnail=$false; reason=$_.Exception.Message })
            exit 0
        } finally {
            if ($readPtr -ne [IntPtr]::Zero) { [System.Runtime.InteropServices.Marshal]::FreeCoTaskMem($readPtr) }
        }
    }

    if ($Action -eq 'copy') {
        if ([string]::IsNullOrWhiteSpace($Destination)) { throw 'Destination staging folder is required.' }
        $resolved = Resolve-IPhonePath $phone $RelativePath
        if ($null -eq $resolved) { throw "Source file is no longer visible on the iPhone: $RelativePath" }
        $isFolder = $false
        try { $isFolder = [bool]$resolved.Item.IsFolder } catch {}
        if ($isFolder) { throw 'Cannot stage a folder as a file.' }

        if ($ExpectedSize -le 0) { $ExpectedSize = Get-ItemSize $resolved.Item }
        New-Item -ItemType Directory -Force -Path $Destination | Out-Null
        $stagePath = Join-Path $Destination ([string]$resolved.Item.Name)

        if (Test-Path -LiteralPath $stagePath) {
            $existing = [Int64](Get-Item -LiteralPath $stagePath).Length
            if ($ExpectedSize -gt 0 -and $existing -eq $ExpectedSize) {
                Write-Output ("PROGRESS|{0}|{1}" -f $existing, $ExpectedSize)
                $payload = [pscustomobject]@{ ok=$true; path=$stagePath; size=$existing; reused=$true }
                Write-Output ('RESULT|' + ($payload | ConvertTo-Json -Depth 4 -Compress))
                exit 0
            }
            Remove-Item -Force -LiteralPath $stagePath
        }

        $dest = $phone.Shell.Namespace($Destination)
        if ($null -eq $dest) { throw "Cannot open local staging folder: $Destination" }
        # 4=silent, 16=yes-to-all, 1024=no-error-UI. Device-specific Windows dialogs may still appear.
        $dest.CopyHere($resolved.Item, (4 + 16 + 1024))

        $last = -1L
        $stable = 0
        $started = Get-Date
        while ($true) {
            $len = 0L
            if (Test-Path -LiteralPath $stagePath) {
                try { $len = [Int64](Get-Item -LiteralPath $stagePath).Length } catch { $len = 0L }
            }
            Write-Output ("PROGRESS|{0}|{1}" -f $len, $ExpectedSize)
            if ($len -eq $last -and $len -gt 0) { $stable++ } else { $stable = 0 }
            $last = $len

            if ($ExpectedSize -gt 0 -and $len -eq $ExpectedSize -and $stable -ge 2) { break }
            if ($ExpectedSize -le 0 -and $len -gt 0 -and $stable -ge 5) { break }
            if (((Get-Date) - $started).TotalHours -gt 6) { throw 'Copy did not finish within 6 hours.' }
            Start-Sleep -Seconds 1
        }
        $payload = [pscustomobject]@{ ok=$true; path=$stagePath; size=$last; reused=$false }
        Write-Output ('RESULT|' + ($payload | ConvertTo-Json -Depth 4 -Compress))
        exit 0
    }

    if ($Action -eq 'delete') {
        $resolved = Resolve-IPhonePath $phone $RelativePath
        if ($null -eq $resolved) {
            Emit-Json ([pscustomobject]@{ ok=$true; deleted=$true; already_missing=$true })
            exit 0
        }
        $invoked = $false
        try {
            $resolved.Item.InvokeVerb('delete')
            $invoked = $true
        } catch {}
        if (-not $invoked) {
            $verb = Get-DeleteVerb $resolved.Item
            if ($null -ne $verb) {
                try { $verb.DoIt(); $invoked = $true } catch {}
            }
        }
        if (-not $invoked) {
            Emit-Json ([pscustomobject]@{ ok=$false; deleted=$false; error='Windows did not expose a Delete action for this iPhone item.' })
            exit 0
        }

        for ($i = 0; $i -lt 60; $i++) {
            Start-Sleep -Seconds 1
            $fresh = Get-IPhoneRoot
            if ($null -eq $fresh) { throw 'iPhone disconnected while waiting for deletion.' }
            if ($null -eq (Resolve-IPhonePath $fresh $RelativePath)) {
                Emit-Json ([pscustomobject]@{ ok=$true; deleted=$true; already_missing=$false })
                exit 0
            }
        }
        Emit-Json ([pscustomobject]@{ ok=$false; deleted=$false; error='The iPhone item still exists 60 seconds after Windows requested deletion. If a confirmation appeared, accept it and retry.' })
        exit 0
    }

    throw "Unknown action: $Action"
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
