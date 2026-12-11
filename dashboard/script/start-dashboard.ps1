param(
    [switch]$Restart
)

$ErrorActionPreference = "Stop"

$dashboardRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$python = Join-Path $dashboardRoot ".venv\Scripts\python.exe"
$hostAddress = if ($env:FINANCE_DASHBOARD_HOST) { $env:FINANCE_DASHBOARD_HOST } else { "0.0.0.0" }
$port = if ($env:FINANCE_DASHBOARD_PORT) { $env:FINANCE_DASHBOARD_PORT } else { "63000" }
$stateDir = Join-Path $env:LOCALAPPDATA "FinanceDashboard"
$logDir = Join-Path $stateDir "logs"
$pidFile = Join-Path $stateDir "dashboard.pid"
$stdoutLog = Join-Path $logDir "dashboard.log"
$stderrLog = Join-Path $logDir "dashboard-error.log"
$launcherLog = Join-Path $stateDir "launcher.log"
$healthUrl = "http://127.0.0.1:$port/__finance_dashboard_health"
$healthMarker = "finance-dashboard-uv-v2"
$startTimeoutSeconds = 30

New-Item -ItemType Directory -Force -Path $stateDir, $logDir | Out-Null

function Write-LauncherLog([string]$Message) {
    $stamp = (Get-Date).ToString("yyyy-MM-ddTHH:mm:ss")
    try {
        Add-Content -LiteralPath $launcherLog -Value ("[{0}] {1}" -f $stamp, $Message) -Encoding UTF8
    }
    catch {
        # Logging must never break the launcher.
    }
}

function Get-DashboardHealth {
    try {
        return Invoke-RestMethod -Uri $healthUrl -TimeoutSec 2
    }
    catch {
        return $null
    }
}

function Test-SameStartTime([string]$Expected, $Process) {
    if (-not $Expected) { return $false }
    try {
        $expectedTime = [datetime]::Parse($Expected, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::RoundtripKind)
        $actualTime = $Process.StartTime.ToUniversalTime()
        return ([math]::Abs(($actualTime - $expectedTime.ToUniversalTime()).TotalSeconds) -lt 2)
    }
    catch {
        return $false
    }
}

# Returns the live process recorded in the pid file, but only when that PID still
# belongs to this dashboard's Python. Windows reuses PIDs, so a stale pid file can
# otherwise point at an unrelated process (e.g. svchost) and make the launcher
# believe the dashboard is already running.
function Get-RecordedProcess {
    if (-not (Test-Path -LiteralPath $pidFile -PathType Leaf)) { return $null }

    $raw = Get-Content -LiteralPath $pidFile -Raw -ErrorAction SilentlyContinue
    if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
    $raw = $raw.Trim()

    $recordPid = $null
    $recordStarted = $null
    if ($raw -match '^\d+$') {
        # Legacy format: the PID alone.
        $recordPid = [int]$raw
    }
    else {
        try { $record = $raw | ConvertFrom-Json }
        catch { return $null }
        if (-not $record.pid) { return $null }
        $recordPid = [int]$record.pid
        if ($record.started) { $recordStarted = [string]$record.started }
    }

    $process = Get-Process -Id $recordPid -ErrorAction SilentlyContinue
    if (-not $process) { return $null }

    $exePath = $null
    try { $exePath = $process.Path }
    catch { $exePath = $null }

    $sameExe = $false
    if ($exePath) {
        try { $sameExe = ([IO.Path]::GetFullPath($exePath) -eq [IO.Path]::GetFullPath($python)) }
        catch { $sameExe = $false }
    }

    $verified = $false
    if ($sameExe) {
        # Both checks must agree when a start time is available.
        $verified = if ($recordStarted) { Test-SameStartTime $recordStarted $process } else { $true }
    }
    elseif ($recordStarted) {
        # Executable path is not readable (protected process); fall back to start time.
        $verified = Test-SameStartTime $recordStarted $process
    }

    if (-not $verified) { return $null }
    return $process
}

function Save-PidRecord($Process) {
    $started = $null
    try {
        $Process.Refresh()
        $started = $Process.StartTime.ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ss.fffZ", [Globalization.CultureInfo]::InvariantCulture)
    }
    catch {
        $started = $null
    }
    $payload = [ordered]@{
        pid     = $Process.Id
        started = $started
        exe     = $python
    }
    ($payload | ConvertTo-Json -Compress) | Set-Content -LiteralPath $pidFile -Encoding ASCII -Force
}

function Get-PortOwnerPid {
    try {
        $connection = Get-NetTCPConnection -LocalPort ([int]$port) -State Listen -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($connection) { return [int]$connection.OwningProcess }
    }
    catch {
    }
    try {
        $match = netstat -ano -p TCP |
            Select-String -Pattern "LISTENING" |
            Select-String -Pattern ":$port\s" |
            Select-Object -First 1
        if ($match) { return [int](($match.Line -split '\s+')[-1]) }
    }
    catch {
    }
    return $null
}

function Stop-DashboardProcess([int]$ProcessId) {
    $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if (-not $process) { return }
    Stop-Process -Id $ProcessId -Force
    for ($attempt = 0; $attempt -lt 100; $attempt++) {
        if (-not (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue)) { return }
        Start-Sleep -Milliseconds 100
    }
    throw "Finance dashboard PID $ProcessId did not stop."
}

Write-LauncherLog ("launch requested (restart={0}, port={1})" -f [bool]$Restart, $port)

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    Write-LauncherLog "virtual environment missing: $python"
    throw "Dashboard virtual environment not found. Run 'uv sync' in $dashboardRoot first."
}

$recorded = Get-RecordedProcess
$health = Get-DashboardHealth

if ($health -eq $healthMarker) {
    if (-not $Restart) {
        if (-not $recorded) {
            # The server answers but the pid file is stale/missing: heal it.
            $ownerPid = Get-PortOwnerPid
            if ($ownerPid) {
                $owner = Get-Process -Id $ownerPid -ErrorAction SilentlyContinue
                if ($owner) { Save-PidRecord $owner; $recorded = $owner }
            }
        }
        $runningId = if ($recorded) { $recorded.Id } else { "unknown" }
        Write-Host "Finance dashboard is already running with PID $runningId."
        Write-Host "Finance dashboard is already responding at http://127.0.0.1:$port/."
        Write-LauncherLog ("already running (pid {0})" -f $runningId)
        exit 0
    }

    $targetPid = if ($recorded) { $recorded.Id } else { Get-PortOwnerPid }
    if (-not $targetPid) {
        throw "Finance dashboard is responding on port $port, but its PID could not be found. Stop that process explicitly before restarting."
    }
    Write-LauncherLog ("restart: stopping pid {0}" -f $targetPid)
    Stop-DashboardProcess $targetPid
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
}
elseif ($recorded) {
    # Our Python is alive but not answering. It may still be booting, so give it a
    # short grace period before treating it as hung.
    $recentlyStarted = $false
    try { $recentlyStarted = (((Get-Date) - $recorded.StartTime).TotalSeconds -lt 90) }
    catch { $recentlyStarted = $false }

    if ($recentlyStarted) {
        for ($attempt = 0; $attempt -lt 15; $attempt++) {
            Start-Sleep -Seconds 1
            $health = Get-DashboardHealth
            if ($health -eq $healthMarker) { break }
        }
        if ($health -eq $healthMarker) {
            Write-Host "Finance dashboard is already running with PID $($recorded.Id)."
            Write-Host "Finance dashboard is already responding at http://127.0.0.1:$port/."
            Write-LauncherLog ("already running (pid {0})" -f $recorded.Id)
            exit 0
        }
    }

    Write-LauncherLog ("pid {0} is alive but not responding; restarting it" -f $recorded.Id)
    Write-Host "Finance dashboard PID $($recorded.Id) is not responding; restarting it."
    Stop-DashboardProcess $recorded.Id
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
}

# Anything left in the pid file at this point is stale (PID reused by another
# process). Clear it so it cannot mask future starts.
if (Test-Path -LiteralPath $pidFile -PathType Leaf) {
    Write-LauncherLog "discarding stale pid file"
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
}

$portInUse = $false
$portCheck = [Net.Sockets.TcpClient]::new()
try {
    $portCheck.Connect("127.0.0.1", [int]$port)
    $portInUse = $true
}
catch [Net.Sockets.SocketException] {
}
finally {
    $portCheck.Dispose()
}
if ($portInUse) {
    Write-LauncherLog "port $port is already in use"
    throw "Port $port is already in use by another service."
}

$dashboard = Start-Process `
    -FilePath $python `
    -ArgumentList "dashboard_server.py", "--host", $hostAddress, "--port", $port, "--no-browser" `
    -WorkingDirectory $dashboardRoot `
    -RedirectStandardOutput $stdoutLog `
    -RedirectStandardError $stderrLog `
    -WindowStyle Hidden `
    -PassThru
Save-PidRecord $dashboard

for ($attempt = 0; $attempt -lt $startTimeoutSeconds; $attempt++) {
    try {
        $health = Invoke-RestMethod -Uri $healthUrl -TimeoutSec 2
        if ($health -eq $healthMarker) {
            Write-Host "Finance dashboard started with PID $($dashboard.Id) at http://127.0.0.1:$port/."
            Write-Host "Logs: $stdoutLog and $stderrLog"
            Write-LauncherLog ("started pid {0} on port {1}" -f $dashboard.Id, $port)
            exit 0
        }
    }
    catch {
        $dashboard.Refresh()
        if ($dashboard.HasExited) {
            break
        }
    }
    Start-Sleep -Seconds 1
}

# Keep the pid record while the process is still alive: a slow cold start can
# answer after this timeout, and the next launch can then recover it instead of
# leaking an untracked process on the port.
if ($dashboard.HasExited) {
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
}
Write-LauncherLog ("start failed; see {0}" -f $stderrLog)
throw "Finance dashboard failed to start. Check $stdoutLog and $stderrLog."
