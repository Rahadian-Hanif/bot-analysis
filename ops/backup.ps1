# Run under the Windows account that owns the SSH profile and the DPAPI keys.
[CmdletBinding()]
param([string]$Server = 'vps-techcraft')
$ErrorActionPreference = 'Stop'
if ($Server -notmatch '^[a-zA-Z0-9][a-zA-Z0-9.-]*$') { throw 'Use an SSH host alias.' }
Add-Type -AssemblyName System.Security
Add-Type -AssemblyName System.IO.Compression
$folder = Join-Path $env:LOCALAPPDATA 'BotAnalysis\Backups'
[void][IO.Directory]::CreateDirectory($folder)
$stamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')
$target = Join-Path $folder "core-$stamp.zip.dpapi"
$process = New-Object Diagnostics.Process
$process.StartInfo.FileName = Join-Path $env:SystemRoot 'System32\OpenSSH\ssh.exe'
$process.StartInfo.Arguments = "-T -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=12 -o ServerAliveInterval=30 -o ServerAliveCountMax=3 $Server python3 -B -"
$process.StartInfo.UseShellExecute = $false
$process.StartInfo.RedirectStandardInput = $true
$process.StartInfo.RedirectStandardOutput = $true
$buffer = New-Object IO.MemoryStream
try {
    [void]$process.Start()
    $script = [IO.File]::ReadAllBytes((Join-Path $PSScriptRoot 'backup_core.py'))
    $process.StandardInput.BaseStream.Write($script, 0, $script.Length)
    $process.StandardInput.Close()
    $process.StandardOutput.BaseStream.CopyTo($buffer)
    $process.WaitForExit()
    if ($process.ExitCode -ne 0 -or $buffer.Length -lt 4) { throw 'Snapshot or isolated restore failed.' }
    $scope = [Security.Cryptography.DataProtectionScope]::CurrentUser
    $encrypted = [Security.Cryptography.ProtectedData]::Protect($buffer.ToArray(), $null, $scope)
    [IO.File]::WriteAllBytes("$target.part", $encrypted)
    $plain = [Security.Cryptography.ProtectedData]::Unprotect([IO.File]::ReadAllBytes("$target.part"), $null, $scope)
    $hash = [Security.Cryptography.SHA256]::Create()
    $buffer.Position = 0
    if ([Convert]::ToBase64String($hash.ComputeHash($buffer)) -ne [Convert]::ToBase64String($hash.ComputeHash($plain))) {
        throw 'Encrypted copy did not verify.'
    }
    $archive = [IO.Compression.ZipArchive]::new([IO.MemoryStream]::new($plain), [IO.Compression.ZipArchiveMode]::Read)
    try {
        foreach ($member in 'live/live.db','data/bot.db','data/monitor.db','profit/performance.db','users.copy','auth.sql') {
            if ($archive.GetEntry($member).Length -le 0) { throw "Missing $member" }
        }
    } finally { $archive.Dispose() }
    [IO.File]::Move("$target.part", $target)
    Write-Output "Verified $target"
} finally {
    $buffer.Dispose()
    $process.Dispose()
}
