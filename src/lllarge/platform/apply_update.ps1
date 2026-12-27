# Packaged with the application. No shell expansion of paths or application arguments.
$ErrorActionPreference = 'Stop'
$target = $env:LLLARGE_UPDATE_TARGET
$stage = $env:LLLARGE_UPDATE_STAGE
$candidate = [IO.Path]::Combine($stage, 'candidate.exe')
$backup = [IO.Path]::Combine($stage, 'previous.exe')
$ready = [IO.Path]::Combine($stage, 'helper.ready')
$marker = $env:LLLARGE_UPDATE_FAILURE
$oldHash = $env:LLLARGE_UPDATE_OLD_SHA
$newHash = $env:LLLARGE_UPDATE_SHA
$reason = 'prepare'
$swapped = $false
$started = $null
$success = $false

function Get-UpdateDigest([string]$path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::OpenRead($path)
        try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') }
        finally { $stream.Dispose() }
    } finally { $sha.Dispose() }
}

function Replace-UpdateFile([string]$source, [string]$sourceHash, [string]$destinationHash, [string]$saveAs) {
    # A scanner or a closing one-file bootloader can still hold an image handle.
    $elapsed = [Diagnostics.Stopwatch]::StartNew()
    do {
        try {
            if ((Get-UpdateDigest $target) -ne $destinationHash -or
                (Get-UpdateDigest $source) -ne $sourceHash) { throw 'changed' }
            [IO.File]::Replace($source, $target, $saveAs, $true)
            return
        } catch [IO.IOException], [UnauthorizedAccessException] {
            if ([IO.File]::Exists($saveAs) -or $elapsed.ElapsedMilliseconds -ge 12000) { throw }
            [Threading.Thread]::Sleep(250)
        }
    } while ($true)
}

try {
    # Capture handles before acknowledging. A recycled PID must never block an update.
    $owner = [Diagnostics.Process]::GetProcessById([int]$env:LLLARGE_UPDATE_PID)
    $null = $owner.Handle
    $loader = $null
    try {
        $parentProcess = [Diagnostics.Process]::GetProcessById([int]$env:LLLARGE_UPDATE_PARENT)
        if ($parentProcess.MainModule.FileName -eq $target) {
            $null = $parentProcess.Handle
            $loader = $parentProcess
        }
    } catch { } # The parent may already have exited or belong to a different user.
    $name = 'Local\lllarge-update-' + [Guid]::NewGuid().ToString('N')
    $signal = [Threading.EventWaitHandle]::new($false, 'ManualReset', $name)
    [IO.File]::WriteAllText($ready, 'ready')
    $reason = 'shutdown-timeout'
    if (-not $owner.WaitForExit(60000)) { throw 'timeout' }
    if ($loader -and -not $loader.WaitForExit(60000)) { throw 'timeout' }

    $reason = 'busy'
    Replace-UpdateFile $candidate $newHash $oldHash $backup
    $swapped = $true
    $reason = 'validation-failed'
    if ((Get-UpdateDigest $target) -ne $newHash) { throw 'changed' }
    if ($env:LLLARGE_UPDATE_RESTART -eq '0') {
        # Explicit full exit: verify the replacement and leave the app closed.
        $success = $true
        return
    }

    $reason = 'launch-failed'
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = $target
    $start.Arguments = $env:LLLARGE_UPDATE_ARGS
    $start.WorkingDirectory = [Environment]::CurrentDirectory
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    foreach ($key in @($start.EnvironmentVariables.Keys)) {
        if ($key -like 'LLLARGE_UPDATE_*') { $start.EnvironmentVariables.Remove($key) }
    }
    $start.EnvironmentVariables['LLLARGE_UPDATE_READY'] = $name
    $started = [Diagnostics.Process]::Start($start)
    $timer = [Diagnostics.Stopwatch]::StartNew()
    while (-not $signal.WaitOne(200)) {
        if ($started.HasExited) {
            if ($signal.WaitOne(0)) { break }
            throw 'exited'
        }
        if ($timer.ElapsedMilliseconds -ge 90000) {
            $reason = 'startup-timeout'
            throw 'timeout'
        }
    }
    $success = $true
} catch {
    if ($reason -eq 'prepare') { exit 1 }
    if ($_.Exception.Message -eq 'changed') { $reason = 'validation-failed' }
    try {
        if ([IO.File]::Exists($backup) -and (Get-UpdateDigest $backup) -eq $oldHash) {
            if (-not [IO.File]::Exists($target)) {
                [IO.File]::Move($backup, $target)
            } elseif ($swapped -and (-not $started -or $started.HasExited)) {
                Replace-UpdateFile $backup $oldHash $newHash $candidate
            }
        }
    } catch { $reason = 'rollback-failed' }
    try {
        $log = [IO.File]::Open($marker, 'CreateNew', 'Write')
        try {
            $bytes = [Text.Encoding]::ASCII.GetBytes($reason)
            $log.Write($bytes, 0, $bytes.Length)
        } finally { $log.Dispose() }
    } catch { } # Preserve an earlier failure marker if present.
} finally {
    if ($signal) { $signal.Dispose() }
    if ($success) {
        try { [IO.File]::Delete($backup) } catch { }
        try { [IO.File]::Delete($marker) } catch { }
    }
    try { [IO.File]::Delete($candidate) } catch { }
    try { [IO.File]::Delete($ready) } catch { }
    try { [IO.Directory]::Delete($stage, $false) } catch { }
}
if (-not $success) {
    if ($env:LLLARGE_UPDATE_SILENT -ne '1') {
        Add-Type -AssemblyName System.Windows.Forms
        $message = switch ($reason) {
            'shutdown-timeout' { 'Приложение ещё работает. Закройте его и повторите обновление.' }
            'busy' { 'Не удалось заменить приложение. Закройте все окна lllarge и повторите обновление.' }
            'startup-timeout' { 'Запуск не подтверждён. Предыдущая версия сохранена рядом с приложением.' }
            'rollback-failed' { 'Не удалось восстановить приложение. Резервная копия сохранена рядом с ним.' }
            default { 'Обновление не установлено. Снова откройте lllarge и повторите установку в настройках.' }
        }
        $null = [Windows.Forms.MessageBox]::Show($message, 'lllarge', 'OK', 'Warning')
    }
    exit 1
}
