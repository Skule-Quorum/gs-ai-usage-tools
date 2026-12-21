<#
.SYNOPSIS
  Sets cleanupPeriodDays to 180 in the current user's Claude Code settings.json.

.DESCRIPTION
  - Edits only the "cleanupPeriodDays" key; all other settings are preserved.
  - Creates a timestamped backup of settings.json before changing it.
  - Does nothing if the value is already 180 or higher.
  - Use -DryRun to see what would change without writing anything.
  - Works in Windows PowerShell 5.1 and PowerShell 7+.
  - Does not recover logs already deleted; it only stops further deletion.

.EXAMPLE
  .\Set-ClaudeRetention.ps1 -DryRun
  .\Set-ClaudeRetention.ps1
  .\Set-ClaudeRetention.ps1 -Days 365
#>
[CmdletBinding()]
param(
    [int]$Days = 180,
    [string]$SettingsPath = (Join-Path $env:USERPROFILE ".claude\settings.json"),
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$key = "cleanupPeriodDays"

# Load existing settings, or start empty if the file does not exist.
if (Test-Path -LiteralPath $SettingsPath) {
    $raw = Get-Content -LiteralPath $SettingsPath -Raw
    if ([string]::IsNullOrWhiteSpace($raw)) {
        $settings = [pscustomobject]@{}
    } else {
        try {
            $settings = $raw | ConvertFrom-Json
        } catch {
            throw "Could not parse $SettingsPath as JSON. Fix the file first; nothing was changed. $_"
        }
    }
} else {
    Write-Host "No settings file at $SettingsPath; it will be created."
    $settings = [pscustomobject]@{}
}

$current = $null
if ($settings.PSObject.Properties.Name -contains $key) { $current = $settings.$key }

if ($null -ne $current -and [int]$current -ge $Days) {
    Write-Host "$key is already $current (>= $Days). No change needed."
    return
}

Write-Host ("{0}: {1} -> {2}" -f $key, $(if ($null -eq $current) { "(not set, tool default)" } else { $current }), $Days)

if ($DryRun) {
    Write-Host "Dry run: nothing written."
    return
}

# Backup, then write.
$dir = Split-Path -Parent $SettingsPath
if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir | Out-Null }

if (Test-Path -LiteralPath $SettingsPath) {
    $backup = "$SettingsPath.bak-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
    Copy-Item -LiteralPath $SettingsPath -Destination $backup
    Write-Host "Backup: $backup"
}

if ($settings.PSObject.Properties.Name -contains $key) {
    $settings.$key = $Days
} else {
    $settings | Add-Member -NotePropertyName $key -NotePropertyValue $Days
}

$json = $settings | ConvertTo-Json -Depth 20
# Write UTF-8 without BOM.
[System.IO.File]::WriteAllText($SettingsPath, $json, (New-Object System.Text.UTF8Encoding($false)))
Write-Host "Updated $SettingsPath. Restart Claude Code sessions to be safe."
