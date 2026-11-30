<#
.SYNOPSIS
    Прокси без VPN для окна и тела Праксис: SSH-туннель до машины с tinyproxy.

.DESCRIPTION
    Берёт настройки сервера из start_server_proxy.bat проекта (или из параметров), кладёт их
    в %LOCALAPPDATA%\Praxis\DesktopWindow\proxy\config.json, находит или скачивает plink.exe
    (только официальный, с проверкой подписи), проверяет туннель пробным запуском хранителя
    и запускает хранитель насовсем. Тот же приём, что у Джарвиса в Hélène («Helene Relay Proxy»).
    Задачу «Praxis Proxy» при входе в Windows заводит само окно Праксис («Система -> Это окно»).

    Тело Праксис (praxis-body) о прокси не знает. С -Dial хранитель открывает ещё и прозрачный
    выход: всё, что пришло на 127.0.0.1:443, уходит через туннель к серверу Праксис под его
    настоящим именем (TLS, WebSocket — без изменений). Телу остаётся набирать сначала этот
    адрес — это делает proxy\body-dial.ps1 (нужны права администратора).

.PARAMETER Bat
    Путь к start_server_proxy.bat проекта. С 30.11 батник ходит до сервера Праксис по ключу
    (ssh_key_server207_tinyproxy_forward_only, ключ машины — строкой known_hosts): эта дорога
    становится первой. Батник прежнего вида (пароль до машины с tinyproxy) тоже читается.
.PARAMETER FallbackBat
    Батник прежнего вида — запасной дорогой: в одной сети отрезан один сервер, в другой другой.
.PARAMETER Server
    Машина с tinyproxy (SSH), если батник не указан.
.PARAMETER User
    SSH-учётная запись туннеля.
.PARAMETER Password
    Её пароль — дорога по паролю. Лучше не писать в командной строке: без него скрипт спросит.
.PARAMETER HostKey
    Отпечаток ключа машины (SHA256:...) для дороги по паролю. Без него скрипт откажется: не совпал — не входить.
.PARAMETER Identity
    Дорога по ключу: закрытый ключ OpenSSH (тогда пароль не нужен, туннель поднимает штатный ssh.exe).
.PARAMETER KnownHosts
    Файл со строкой known_hosts — закреплённым ключом этой машины. Для дороги по ключу обязательно.
.PARAMETER ListenPort
    Местный HTTP-порт прокси (по умолчанию 18890).
.PARAMETER Dial
    Открыть прозрачный выход для тела Праксис (DialListen -> DialTarget через туннель).
.PARAMETER DialTarget
    Куда вести прозрачный выход: «адрес:443» сервера Праксис. Без него берётся сервер окна
    из electron\server.json.
.PARAMETER Plink
    Готовый plink.exe. Без него берётся plink.exe рядом с батником, затем из папки инструментов,
    затем скачивается с официального сайта PuTTY.
.PARAMETER Exe
    praxis.exe установленной программы (для пробного запуска и хранителя).
.PARAMETER SkipTest
    Не запускать пробный запуск хранителя (хранитель всё равно перезапускается).
.PARAMETER Remove
    Убрать настройки прокси (вместе с паролем) и остановить хранителя.

.EXAMPLE
    pwsh -File proxy\install-proxy.ps1 -Bat C:\Users\you\Downloads\Praxis\start_server_proxy.bat -Dial
.EXAMPLE
    pwsh -File proxy\install-proxy.ps1 -Bat C:\Users\you\Downloads\Praxis\start_server_proxy.bat -FallbackBat C:\path\to\start_server_proxy.password.bat -Dial
#>
param(
    [string]$Bat,
    [string]$Server,
    [int]$Port = 22,
    [string]$User,
    [string]$Password,
    [string]$HostKey,
    [string]$Identity,
    [string]$KnownHosts,
    [string]$FallbackBat,
    [int]$ListenPort = 18890,
    [string]$RemoteHost = '127.0.0.1',
    [int]$RemotePort = 8888,
    [switch]$Dial,
    [string]$DialListen = '127.0.0.1:443',
    [string]$DialTarget = '',
    [string]$Plink,
    [string]$Exe,
    [switch]$SkipTest,
    [switch]$Remove
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8

$Local = $env:LOCALAPPDATA
$Folder = Join-Path $Local 'Praxis\DesktopWindow\proxy'
$ConfigFile = Join-Path $Folder 'config.json'
$StatusFile = Join-Path $Folder 'status.json'
$ToolDir = Join-Path $Local 'Praxis\Proxy'
$ToolPlink = Join-Path $ToolDir 'plink.exe'

function Stop-Keeper {
    if (!(Test-Path -LiteralPath $StatusFile)) { return }
    try { $status = Get-Content -LiteralPath $StatusFile -Raw | ConvertFrom-Json } catch { return }
    if (!$status.pid) { return }
    $process = Get-Process -Id ([int]$status.pid) -ErrorAction SilentlyContinue
    if (!$process) { return }
    New-Item -ItemType Directory -Path $Folder -Force | Out-Null
    New-Item -ItemType File -Path (Join-Path $Folder 'stop') -Force | Out-Null     # хранитель читает его раз в секунду
    if (!$process.WaitForExit(8000)) { Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue }
    if ($status.plink_pid) { Stop-Process -Id ([int]$status.plink_pid) -Force -ErrorAction SilentlyContinue }
}

if ($Remove) {
    Stop-Keeper
    foreach ($file in @($ConfigFile, (Join-Path $Folder 'plink.pw'))) {
        if (Test-Path -LiteralPath $file) { Remove-Item -LiteralPath $file -Force }
    }
    Write-Host 'Настройки прокси убраны: окно снова ходит напрямую.'
    return
}

# --- что записано в батнике: одна строка «$Имя = "значение"»
function Read-BatValue([string]$Text, [string]$Name) {
    $match = [regex]::Match($Text, '(?m)^\s*\$' + [regex]::Escape($Name) + '\s*=\s*"?([^"\r\n]+)"?')
    if ($match.Success) { return $match.Groups[1].Value.Trim() }
    return $null
}
# --- ключ дороги, как его ищет сам батник: переменная SERVER_PROXY_KEY, папка батника, .ssh профиля
function Find-BatKey([string]$Folder, [string]$Name) {
    if ($env:SERVER_PROXY_KEY) {
        $configured = [Environment]::ExpandEnvironmentVariables($env:SERVER_PROXY_KEY)
        if (Test-Path -LiteralPath $configured -PathType Leaf) { return (Get-Item -LiteralPath $configured).FullName }
    }
    $beside = Join-Path $Folder $Name
    if (Test-Path -LiteralPath $beside -PathType Leaf) { return (Get-Item -LiteralPath $beside).FullName }
    $own = Join-Path (Join-Path $env:USERPROFILE '.ssh') $Name
    if (Test-Path -LiteralPath $own -PathType Leaf) { return (Get-Item -LiteralPath $own).FullName }
    throw "Ключ $Name не найден: положи его рядом с батником или в $env:USERPROFILE\.ssh, либо задай SERVER_PROXY_KEY."
}
$fallback = $null
if ($FallbackBat) {
    # батник прежнего вида: пароль до машины с tinyproxy и отпечаток её ключа
    $old = [IO.File]::ReadAllText($FallbackBat)
    $fallbackServer = Read-BatValue $old 'Server'; $fallbackUser = Read-BatValue $old 'SshUser'
    $fallbackPassword = Read-BatValue $old 'SshPassword'; $fallbackHostKey = Read-BatValue $old 'ServerHostKey'
    $fallbackPort = 22; if (Read-BatValue $old 'SshPort') { $fallbackPort = [int](Read-BatValue $old 'SshPort') }
    if (!$fallbackServer -or !$fallbackUser -or !$fallbackPassword -or !$fallbackHostKey) { throw "В $FallbackBat нет пароля или отпечатка ключа машины: это не батник прежнего вида." }
    $fallback = [ordered]@{ server = $fallbackServer; port = $fallbackPort; user = $fallbackUser; password = $fallbackPassword; hostkey = $fallbackHostKey }
}
if ($Bat) {
    $text = [IO.File]::ReadAllText($Bat)
    foreach ($pair in @(@('Server', 'Server'), @('SshUser', 'User'))) {
        $value = Read-BatValue $text $pair[0]
        if ($null -ne $value) { Set-Variable -Name $pair[1] -Value $value }
    }
    if ($null -ne (Read-BatValue $text 'SshPort')) { $Port = [int](Read-BatValue $text 'SshPort') }
    $pinnedLine = Read-BatValue $text 'ServerHostKey'
    $keyName = Read-BatValue $text 'SshKeyName'
    if ($keyName) {
        # батник ходит по ключу: ключ машины в нём — строка known_hosts, а не отпечаток
        $Identity = Find-BatKey (Split-Path -Parent $Bat) $keyName
        $KnownHosts = $null
        $Password = $null
    } else {
        $Password = Read-BatValue $text 'SshPassword'
    }
    if ($pinnedLine) { $HostKey = $pinnedLine }
}
if (!$Server -or !$User) { throw 'Нужны сервер и учётная запись (-Bat подставляет их из start_server_proxy.bat).' }
if ($Server -notmatch '^[0-9a-z.:-]+$' -or $User -notmatch '^[0-9a-z_-]+$') { throw 'Сервер и учётная запись записаны знаками, которых там быть не должно.' }
if ($Identity) {
    # дорога по ключу: ключ машины должен быть закреплён строкой для этого сервера
    if (!(Test-Path -LiteralPath $Identity -PathType Leaf)) { throw "Ключа нет: $Identity" }
    if ($HostKey -and $HostKey -notmatch '^sha256:') {
        $pinFolder = Join-Path $Local 'Praxis\Proxy'
        New-Item -ItemType Directory -Path $pinFolder -Force | Out-Null
        $KnownHosts = Join-Path $pinFolder ('known_hosts_' + $Server)
        [IO.File]::WriteAllText($KnownHosts, $HostKey + "`n", (New-Object Text.ASCIIEncoding))
    }
    if (!$KnownHosts -or !(Test-Path -LiteralPath $KnownHosts -PathType Leaf)) { throw 'Для дороги по ключу нужен файл с закреплённым ключом машины (строка known_hosts): -KnownHosts.' }
    $pinnedName = if ($Port -eq 22) { $Server } else { '[' + $Server + ']:' + $Port }
    if (!(Select-String -LiteralPath $KnownHosts -Pattern ('^\s*' + [regex]::Escape($pinnedName) + '\s+(ssh-ed25519|rsa|ecdsa-sha2-nistp\d+)\s+\S+') -Quiet)) { throw "В $KnownHosts нет строки known_hosts для ${pinnedName}: без закреплённого ключа машины не вхожу." }
    $Password = $null
} else {
    if (!$HostKey) { throw 'Нужен отпечаток ключа машины (SHA256:...) или ключ дороги (-Identity с -KnownHosts).' }
    if ($HostKey -notmatch '^sha256:[0-9a-z+/]+={0,2}$') { throw "Отпечаток ключа выглядит не так: $HostKey (нужно SHA256:...). Без пина не вхожу." }
}
if ($Dial) {
    if (!$DialTarget) {
        # Куда вести — сервер Праксис из electron\server.json (адрес окна); без него — параметром -DialTarget.
        $own = Join-Path $PSScriptRoot '..\electron\server.json'
        if (Test-Path -LiteralPath $own) {
            try { $DialTarget = ([uri]([IO.File]::ReadAllText($own) | ConvertFrom-Json).server).DnsSafeHost + ':443' } catch { $DialTarget = '' }
        }
    }
    if (!$DialTarget) { throw 'Не задано, куда вести прозрачный выход: нет electron\server.json — укажи -DialTarget «адрес:443» сервера Праксис.' }
    if ($DialListen -notmatch '^[0-9a-z.]+:[0-9]{1,5}$' -or $DialTarget -notmatch '^[0-9a-z.]+:[0-9]{1,5}$') { throw 'Прозрачный выход задаётся парой «адрес:порт»: где слушать и куда вести.' }
    if ($DialTarget.Split(':')[-1] -ne '443') { throw "Куда вести должно быть на порту 443: тело Праксис набирает только порт своего сервера ($DialTarget)." }
}
if (!$Identity -and !$Password) {
    $secure = Read-Host -Prompt "Пароль учётной записи $User на $Server" -AsSecureString
    $Password = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
}
if (!$Identity -and !$Password) { throw 'Без пароля туннель не открыть.' }
# по паролю ходит plink; по ключу — штатный ssh.exe. plink нужен, только если есть дорога по паролю
$needPlink = (!$Identity) -or [bool]$fallback

# --- прежний хранитель снимается сразу: у него в памяти прежние настройки, и он держит plink.exe
Stop-Keeper

# --- plink: только официальный, подписанный автором PuTTY
function Test-PlinkSignature([string]$Path) {
    if (!(Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    $signature = Get-AuthenticodeSignature -LiteralPath $Path
    return ($signature.Status -eq 'Valid' -and $signature.SignerCertificate -and $signature.SignerCertificate.Subject -match 'CN=Simon Tatham')
}
if ($Plink) {
    if (!(Test-PlinkSignature $Plink)) { throw "plink.exe не подписан автором PuTTY: $Plink" }
} elseif ($Bat) {
    $beside = Join-Path (Split-Path -Parent $Bat) 'plink.exe'
    if (Test-Path -LiteralPath $beside) { $Plink = $beside }
}
if (!$Plink -and (Test-PlinkSignature $ToolPlink)) { $Plink = $ToolPlink }
if (!$Plink -and $needPlink) {
    $arch = if ([Environment]::Is64BitOperatingSystem) { 'w64' } else { 'w32' }
    New-Item -ItemType Directory -Path $ToolDir -Force | Out-Null
    $download = Join-Path $ToolDir ('plink-' + [guid]::NewGuid().ToString() + '.exe')
    try {
        Write-Host 'Качаю plink.exe с официального сайта PuTTY...'
        Invoke-WebRequest -UseBasicParsing -Uri "https://the.earth.li/~sgtatham/putty/latest/$arch/plink.exe" -OutFile $download
        if (!(Test-PlinkSignature $download)) { throw 'Скачанный plink.exe не подписан автором PuTTY.' }
        Move-Item -LiteralPath $download -Destination $ToolPlink -Force
    } finally {
        if (Test-Path -LiteralPath $download) { Remove-Item -LiteralPath $download -Force }
    }
    $Plink = $ToolPlink
}
if ($Plink -and $Plink -ne $ToolPlink) {
    New-Item -ItemType Directory -Path $ToolDir -Force | Out-Null
    $wanted = (Get-FileHash -LiteralPath $Plink -Algorithm SHA256).Hash
    $current = if (Test-Path -LiteralPath $ToolPlink) { (Get-FileHash -LiteralPath $ToolPlink -Algorithm SHA256).Hash } else { '' }
    if ($current -ne $wanted) { Copy-Item -LiteralPath $Plink -Destination $ToolPlink -Force }
}

# --- настройки: папка только владельцу и системе (в ней лежит пароль туннеля)
New-Item -ItemType Directory -Path $Folder -Force | Out-Null
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
& icacls $Folder /inheritance:r /grant:r "${me}:(OI)(CI)F" /grant:r 'SYSTEM:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE) { Write-Host "Не удалось сузить права на папку $Folder — она осталась с прежними правами." }
$config = [ordered]@{
    server = $Server; port = $Port; user = $User
    listen_port = $ListenPort; remote_host = $RemoteHost; remote_port = $RemotePort; plink = $ToolPlink
}
if ($Identity) {
    $config['identity'] = $Identity; $config['known_hosts'] = $KnownHosts
    $how = 'по ключу ' + (Split-Path -Leaf $Identity) + '; ключ машины закреплён'
} else {
    $config['password'] = $Password; $config['hostkey'] = $HostKey
    $how = 'по паролю; ключ машины закреплён отпечатком'
}
if ($fallback) { $config['fallback'] = $fallback }
if ($Dial) { $config['dial_listen'] = $DialListen; $config['dial_target'] = $DialTarget }
[IO.File]::WriteAllText($ConfigFile, ($config | ConvertTo-Json -Depth 4), (New-Object Text.UTF8Encoding $false))
Write-Host "Настройки прокси записаны: туннель $User@$Server`:$Port -> 127.0.0.1:$ListenPort ($how)."
if ($fallback) { Write-Host "Запасная дорога: $($fallback.user)@$($fallback.server) (по паролю) — ей хранитель идёт, если первая отрезана." }
if ($Dial) { Write-Host "Прозрачный выход для тела Праксис: $DialListen -> $DialTarget через туннель." }

# --- пробный запуск: хранитель 20 секунд держит туннель и говорит, отвечал ли прокси
if (!$Exe) {
    $candidate = Join-Path $Local 'Programs\Praxis\praxis.exe'
    if (Test-Path -LiteralPath $candidate) { $Exe = $candidate }
}
if ($SkipTest) {
    Write-Host 'Пробный запуск пропущен.'
} elseif (!$Exe) {
    Write-Host 'praxis.exe не найден: пробный запуск пропущен (-Exe задаёт путь).'
} else {
    $out = Join-Path $Folder 'install-test.out'
    $err = Join-Path $Folder 'install-test.err'
    $process = Start-Process -FilePath $Exe -ArgumentList '--proxy-keeper', '--proxy-test=20' -PassThru -WindowStyle Hidden -RedirectStandardOutput $out -RedirectStandardError $err
    if (!$process.WaitForExit(60000)) { Stop-Process -Id $process.Id -Force; throw 'Пробный запуск хранителя не закончился за минуту.' }
    $text = ''
    if (Test-Path -LiteralPath $out) { $text = [IO.File]::ReadAllText($out).Trim() }
    foreach ($file in @($out, $err)) { if (Test-Path -LiteralPath $file) { Remove-Item -LiteralPath $file -Force } }
    if ($process.ExitCode -ne 0) { throw "Через туннель прокси не ответил. Журнал: $(Join-Path $Folder 'keeper.log'). $text" }
    Write-Host "Прокси отвечает через туннель без VPN: http://127.0.0.1:$ListenPort"
}
if ($Exe) {
    Start-Process -FilePath $Exe -ArgumentList '--proxy-keeper' -WindowStyle Hidden | Out-Null
    Write-Host 'Хранитель туннеля запущен. Задачу «Praxis Proxy» при входе в Windows заведёт само окно (Система -> Это окно -> Прокси без VPN).'
}
if ($Dial) {
    # Прокси на самом сервере Праксис — телу первой нужна прямая дорога, а выход хранителя — запасом
    # (иначе туннель до сервера был бы кружением); на отдельной машине — наоборот, выход первым.
    $direct = ($DialTarget.Split(':')[0] -eq $Server)
    $mode = if ($direct) { '-Elevate -DirectFirst' } else { '-Elevate' }
    Write-Host "Теперь телу Праксис: proxy\body-dial.ps1 — с правами администратора (перезапускает его службу).  Запусти: pwsh -File proxy\body-dial.ps1 $mode"
}
