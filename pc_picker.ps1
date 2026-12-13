[CmdletBinding()]
param(
    [ValidateSet('files','folder')]
    [string]$Mode = 'files'
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)

$paths = @()
if ($Mode -eq 'folder') {
    $dlg = New-Object System.Windows.Forms.FolderBrowserDialog
    $dlg.Description = 'Choose a folder containing media'
    $dlg.ShowNewFolderButton = $false
    $result = $dlg.ShowDialog()
    if ($result -eq [System.Windows.Forms.DialogResult]::OK) {
        $paths = @($dlg.SelectedPath)
    }
} else {
    $dlg = New-Object System.Windows.Forms.OpenFileDialog
    $dlg.Title = 'Choose photos, videos or audio'
    $dlg.Multiselect = $true
    $dlg.CheckFileExists = $true
    $dlg.CheckPathExists = $true
    $dlg.RestoreDirectory = $true
    $dlg.Filter = 'Media files|*.jpg;*.jpeg;*.heic;*.heif;*.png;*.gif;*.webp;*.bmp;*.tif;*.tiff;*.dng;*.mov;*.mp4;*.m4v;*.3gp;*.avi;*.mkv;*.mts;*.m2ts;*.mp3;*.m4a;*.aac;*.wav;*.flac;*.alac;*.aiff;*.aif|All files|*.*'
    $result = $dlg.ShowDialog()
    if ($result -eq [System.Windows.Forms.DialogResult]::OK) {
        $paths = @($dlg.FileNames)
    }
}

[pscustomobject]@{ ok=$true; mode=$Mode; paths=$paths } | ConvertTo-Json -Compress
