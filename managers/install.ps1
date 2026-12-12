# Установщик обновления SaveMedia. Его запускает прежняя версия (скрипт
# читается из файла и выполняется как scriptblock). Все параметры — переменные
# окружения SAVEMEDIA_UPD_*: путей в тексте нет, апострофы и [ ] в именах
# папок не становятся кодом.
#   1. отметиться «started» — приложение выходит только после этого;
#   2. дождаться выхода приложения;
#   3. копия заменяемых и удаляемых файлов — для отката;
#   4. robocopy поверх (/E), лог в UNILOG (кириллица сохраняется); удаляются
#      только файлы из списка прежнего релиза (SaveMedia.files), которых нет в
#      новом: чужое в папке установки не трогается;
#   5. запустить новую версию и ждать её отметок «жива» (main.py, до окна) и
#      «готова» (после показа окна); нет отметки или копирование не удалось —
#      откат и метка update_failed.json;
#   6. после отката — запустить прежнюю версию.
# Ход работы — в транскрипте (отдельный файл: лог robocopy занят им самим).
$ErrorActionPreference = 'Stop'
$new = $env:SAVEMEDIA_UPD_NEW
$install = $env:SAVEMEDIA_UPD_INSTALL
$work = $env:SAVEMEDIA_UPD_WORK
$log = $env:SAVEMEDIA_UPD_LOG
$transcript = $env:SAVEMEDIA_UPD_TRANSCRIPT
$marker = $env:SAVEMEDIA_UPD_MARKER
$retries = $env:SAVEMEDIA_UPD_RETRIES
$startedFlag = $env:SAVEMEDIA_UPD_STARTED
$appId = [int]$env:SAVEMEDIA_UPD_PID
$ack = $env:SAVEMEDIA_UPD_ACK
$ackEnv = $env:SAVEMEDIA_UPD_ACK_ENV
$ackTimeout = [double]$env:SAVEMEDIA_UPD_ACK_TIMEOUT
$ready = "$ack.ready"
$readyTimeout = [double]$env:SAVEMEDIA_UPD_READY_TIMEOUT
$exe = [IO.Path]::Combine($install, $env:SAVEMEDIA_UPD_EXE)
$fileList = $env:SAVEMEDIA_UPD_FILE_LIST
$keepFiles = @($env:SAVEMEDIA_UPD_KEEP_FILES -split '\|' | Where-Object { $_ })
$keepDirs = @($env:SAVEMEDIA_UPD_KEEP_DIRS -split '\|' | Where-Object { $_ })
# robocopy — системный, по полному пути: не одноимённый exe из рабочей папки.
$robocopy = [IO.Path]::Combine($env:SystemRoot, 'System32', 'robocopy.exe')
# PSModulePath приложения до запуска PowerShell (Windows PowerShell дописывает
# свои пути) — запускаемому exe возвращаем исходный.
$modulePath = $env:SAVEMEDIA_UPD_PSMODULEPATH
# Переменные установщика приложению не нужны — убираем до любого запуска exe
# (дочерний процесс наследует окружение).
Get-ChildItem Env: | Where-Object { $_.Name -like 'SAVEMEDIA_UPD_*' } |
    ForEach-Object { [Environment]::SetEnvironmentVariable($_.Name, $null) }

# Дескриптор процесса приложения — ДО отметки «started»: увидев её, приложение
# выходит, и его PID может достаться чужому процессу. .NET открывает дескриптор
# лениво — берём его явно.
$p = Get-Process -Id $appId -ErrorAction SilentlyContinue
if ($p) { try { $null = $p.Handle } catch { $p = $null } }
[IO.File]::WriteAllText($startedFlag, 'started')
try { Start-Transcript -LiteralPath $transcript -Force | Out-Null }
catch { Write-Output "transcript unavailable: $($_.Exception.Message)" }

$backup = [IO.Path]::Combine($work, 'backup')
$replaced = New-Object System.Collections.Generic.List[string]
$removed = New-Object System.Collections.Generic.List[string]
$created = New-Object System.Collections.Generic.List[string]
# Папки, которых не было до копирования (новый пакет) — откат их убирает.
$newDirs = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)

# Функции получают всё параметрами — никаких переменных скрипта внутри.
function Save-Backup([string]$Source, [string]$Rel, [string]$Backup) {
    $bak = [IO.Path]::Combine($Backup, $Rel)
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($bak))
    [IO.File]::Copy($Source, $bak, $true)
}

function Restore-Previous([string]$Install, [string]$Backup, [string[]]$Saved,
                          [string[]]$Created, [string[]]$NewDirs) {
    # Откат: прежние файлы (заменённые и удалённые зеркалом) — на место,
    # добавленные — прочь, папки, которых не было, — тоже (пустая папка
    # пакета в site-packages импортировалась бы как пакет-пространство).
    # Каждый файл отдельно: занятый (причина сбоя) не должен остановить
    # остальные.
    foreach ($rel in $Saved) {
        try {
            $dst = [IO.Path]::Combine($Install, $rel)
            [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($dst))
            [IO.File]::Copy([IO.Path]::Combine($Backup, $rel), $dst, $true)
        } catch { Write-Output "rollback failed: $rel" }
    }
    foreach ($rel in $Created) {
        try {
            $added = [IO.Path]::Combine($Install, $rel)
            if ([IO.File]::Exists($added)) { [IO.File]::Delete($added) }
        } catch { Write-Output "rollback failed: $rel" }
    }
    # Глубже — первыми; папка, где появилось чужое (не __pycache__), остаётся.
    foreach ($rel in @($NewDirs | Sort-Object { $_.Length } -Descending)) {
        $full = [IO.Path]::Combine($Install, $rel)
        if (-not [IO.Directory]::Exists($full)) { continue }
        $rest = @(Get-ChildItem -LiteralPath $full -Force |
            Where-Object { $_.Name -ne '__pycache__' -or -not $_.PSIsContainer })
        if ($rest.Count -eq 0) {
            try { Remove-Item -LiteralPath $full -Recurse -Force } catch { Write-Output "rollback failed: $rel" }
        }
    }
}

function Get-FullPath([string]$Path) {
    # Полный путь без завершающего «\» — кроме корня диска: «C:» без него —
    # относительный путь (текущая папка диска C:).
    $full = [IO.Path]::GetFullPath((Get-Item -LiteralPath $Path).FullName)
    if ($full -ne [IO.Path]::GetPathRoot($full)) { $full = $full.TrimEnd('\') }
    return $full
}

function Get-RelativeList([string]$Path) {
    # Список файлов релиза (SaveMedia.files): относительные пути. Нет файла —
    # пусто (установка 1.8.0 и раньше, локальная сборка): тогда ничего не удаляется.
    if (-not [IO.File]::Exists($Path)) { return @() }
    return @([IO.File]::ReadAllLines($Path) | ForEach-Object { $_.Trim() } | Where-Object { $_ })
}

function Test-OwnPath([string]$Rel, [string[]]$KeepFiles, [string[]]$KeepDirs) {
    # Строка списка, которую можно удалить: относительная, без «..», не данные
    # пользователя (keepFiles в корне, keepDirs).
    if (-not $Rel -or [IO.Path]::IsPathRooted($Rel) -or $Rel.Contains(':')) { return $false }
    $parts = $Rel -split '[\\/]'
    if ($parts -contains '..') { return $false }
    if ($parts.Count -gt 1) { return -not ($KeepDirs -contains $parts[0]) }
    return -not ($KeepFiles | Where-Object { $Rel -like $_ })
}

function Clear-EmptyFolder([string]$Install, [string[]]$Removed, $Incoming) {
    # Папки, опустевшие после удаления по списку, — тоже прочь (и с одним
    # __pycache__): пустая папка в site-packages импортировалась бы как пакет.
    # Папку, где есть файлы нового релиза (хоть в __pycache__), не трогаем.
    $dirs = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
    foreach ($rel in $Removed) {
        $dir = [IO.Path]::GetDirectoryName($rel)
        while ($dir) { [void]$dirs.Add($dir); $dir = [IO.Path]::GetDirectoryName($dir) }
    }
    foreach ($rel in @($dirs | Sort-Object { $_.Length } -Descending)) {
        $full = [IO.Path]::Combine($Install, $rel)
        if (-not [IO.Directory]::Exists($full)) { continue }
        $prefix = $rel.TrimEnd('\') + '\'
        if (@($Incoming | Where-Object { $_.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) }).Count) { continue }
        $rest = @(Get-ChildItem -LiteralPath $full -Force | Where-Object { $_.Name -ne '__pycache__' -or -not $_.PSIsContainer })
        if ($rest.Count -eq 0) {
            try { Remove-Item -LiteralPath $full -Recurse -Force } catch { Write-Output "cleanup failed: $rel" }
        }
    }
}

function Write-Failure($Code, [string]$Shown, [string]$Marker, [string]$Log,
                       [string]$Transcript) {
    # Метка сбоя — в своём try: занятый файл метки не должен оставить
    # пользователя без приложения.
    try {
        @{ code = $Code; log = $Shown; robocopy_log = $Log; transcript = $Transcript } |
            ConvertTo-Json | Set-Content -LiteralPath $Marker -Encoding UTF8
    } catch { Write-Output "marker failed: $($_ | Out-String)" }
}

function Open-App([string]$Exe, [string]$Install, [string]$AckEnv, [string]$AckPath,
                  [string]$ModulePath) {
    # Не Start-Process: он разбирает [ ] в пути как шаблон.
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Exe
    $psi.WorkingDirectory = $Install
    $psi.UseShellExecute = $false
    # -ExecutionPolicy Bypass этого скрипта PowerShell держит в окружении —
    # приложению и его дочерним процессам он не достаётся.
    $psi.EnvironmentVariables.Remove('PSExecutionPolicyPreference')
    if ($ModulePath) { $psi.EnvironmentVariables['PSModulePath'] = $ModulePath }
    else { $psi.EnvironmentVariables.Remove('PSModulePath') }
    if ($AckPath) { $psi.EnvironmentVariables[$AckEnv] = $AckPath }
    return [System.Diagnostics.Process]::Start($psi)
}

# Что бы ни случилось — без приложения пользователь не остаётся.
$relaunch = $true
try {
    $rc = -1; $failure = ''
    try {
        # exe и DLL заняты, пока приложение работает: ждём его выхода.
        if ($p -and -not $p.WaitForExit(60000)) {
            try { $p.Kill() } catch { Write-Output "kill failed: $($_.Exception.Message)" }
            $p.WaitForExit(10000) | Out-Null
        }
        $newFull = Get-FullPath -Path $new
        $installFull = Get-FullPath -Path $install
        # Список прежнего релиза — до копирования: /E заменит его новым.
        $oldList = Get-RelativeList -Path ([IO.Path]::Combine($installFull, $fileList))
        $newList = Get-RelativeList -Path ([IO.Path]::Combine($newFull, $fileList))
        # Время записи новых файлов — «сейчас»: файл с тем же размером и временем
        # robocopy относит к Same/Modified и пропускает (/IM есть не во всех Windows).
        $now = Get-Date
        $files = @(Get-ChildItem -LiteralPath $newFull -Recurse -File -Force)
        foreach ($f in $files) {
            try { $f.LastWriteTime = $now } catch { Write-Output "touch failed: $($f.FullName)" }
        }
        # Копия заменяемых файлов и список добавляемых — для отката.
        $incoming = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
        foreach ($f in $files) {
            $rel = $f.FullName.Substring($newFull.Length).TrimStart('\')
            [void]$incoming.Add($rel)
            if ($rel.Contains('\')) {
                if ($keepDirs -contains $rel.Split('\')[0]) { continue }
            } elseif ($keepFiles | Where-Object { $rel -like $_ }) { continue }
            $dst = [IO.Path]::Combine($installFull, $rel)
            if ([IO.File]::Exists($dst)) {
                Save-Backup -Source $dst -Rel $rel -Backup $backup
                $replaced.Add($rel)
            } else { $created.Add($rel) }
        }
        # Папки релиза, которых ещё нет (и пустые: robocopy /E создаёт их тоже), —
        # для отката.
        foreach ($d in @(Get-ChildItem -LiteralPath $newFull -Recurse -Directory -Force)) {
            $rel = $d.FullName.Substring($newFull.Length).TrimStart('\')
            if ($keepDirs -contains $rel.Split('\')[0]) { continue }
            if (-not [IO.Directory]::Exists([IO.Path]::Combine($installFull, $rel))) {
                [void]$newDirs.Add($rel)
            }
        }
        # Файлы прежнего релиза, которых нет в новом дереве, удаляются (иначе
        # модули копились бы от версии к версии) — только по его списку: чужое
        # в общей папке не трогается. Сравнение без учёта регистра:
        # переименование регистром — не удаление. Нет любого из списков —
        # ничего не удаляем. Удаляемое — в копию для отката.
        if ($oldList.Count -and $newList.Count) {
            foreach ($rel in $oldList) {
                $own = Test-OwnPath -Rel $rel -KeepFiles $keepFiles -KeepDirs $keepDirs
                if ($incoming.Contains($rel) -or -not $own) { continue }
                $old = [IO.Path]::Combine($installFull, $rel)
                if (-not [IO.File]::Exists($old)) { continue }
                Save-Backup -Source $old -Rel $rel -Backup $backup
                $removed.Add($rel)
            }
        }
        # Корень — поверх, ничего не удаляя (/E). Исключения — путями ИСТОЧНИКА:
        # имя без пути совпало бы на любой глубине, путь назначения действует
        # лишь на /PURGE. Маски robocopy с полным путём не принимает —
        # разворачиваем по источнику.
        $xd = @($keepDirs | ForEach-Object { [IO.Path]::Combine($newFull, $_) })
        $xf = @(foreach ($k in $keepFiles) {
            if ($k.Contains('*')) {
                Get-ChildItem -LiteralPath $newFull -File -Filter $k | ForEach-Object { $_.FullName }
            } else { [IO.Path]::Combine($newFull, $k) }
        })
        $common = @('/IS', '/IT', "/R:$retries", '/W:1', '/NP', '/NFL', '/NDL')
        $robo = @($newFull, $installFull, '/E') + $common + @("/UNILOG:$log", '/XD') + $xd + @('/XF') + $xf
        & $robocopy @robo | Out-Null
        $rc = $LASTEXITCODE
        if ($rc -lt 8) {
            foreach ($rel in $removed) { [IO.File]::Delete([IO.Path]::Combine($installFull, $rel)) }
            Clear-EmptyFolder -Install $installFull -Removed $removed -Incoming $incoming
        }
    } catch {
        $failure = ($_ | Out-String)
        Write-Output $failure
    }
    $saved = @($replaced) + @($removed)
    if (($failure -ne '') -or ($rc -ge 8) -or ($rc -lt 0)) {
        Restore-Previous -Install $install -Backup $backup -Saved $saved -Created $created `
            -NewDirs @($newDirs)
        $code = if ($rc -ge 0) { $rc } else { 'error' }
        $shown = if ($rc -ge 8) { $log } else { $transcript }
        Write-Failure -Code $code -Shown $shown -Marker $marker -Log $log -Transcript $transcript
    } else {
        # Новая версия отмечается первым делом при старте (main.py). Нет
        # отметки — значит, она не запускается: откат и прежняя версия.
        Write-Output "start new version: $exe"
        # Не запустилась вовсе (антивирус, SmartScreen, битый файл) — то же,
        # что «не отметилась»: откат ниже.
        $app = $null
        $launch = @{ Exe = $exe; Install = $install; AckEnv = $ackEnv; ModulePath = $modulePath }
        try { $app = Open-App @launch -AckPath $ack } catch { Write-Output "new version did not start: $($_.Exception.Message)" }
        $relaunch = $false
        # «Жива» — сразу после импортов (до 120 с: холодный старт под
        # антивирусом), «готова» — после показа окна. Вышла раньше «готова»
        # (упала при инициализации) или не дошла до неё — откат. Второй
        # экземпляр ставит «готова» перед выходом.
        $deadline = (Get-Date).AddSeconds($ackTimeout)
        while ($app -and -not [IO.File]::Exists($ack) -and -not $app.HasExited -and
               (Get-Date) -lt $deadline) {
            Start-Sleep -Milliseconds 200
        }
        if ([IO.File]::Exists($ack)) {
            $deadline = (Get-Date).AddSeconds($readyTimeout)
            while ($app -and -not [IO.File]::Exists($ready) -and -not $app.HasExited -and
                   (Get-Date) -lt $deadline) {
                Start-Sleep -Milliseconds 200
            }
        }
        if ([IO.File]::Exists($ready)) {
            Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
        } else {
            Write-Output 'new version did not report it is ready: rolling back'
            # Файлы зависшей версии заняты, пока она жива: снять и дождаться
            # выхода (антивирус может держать процесс) — иначе откат половинчатый.
            if ($app -and -not $app.HasExited) {
                try { $app.Kill() } catch { Write-Output "kill failed: $($_.Exception.Message)" }
                if (-not $app.WaitForExit(30000)) { Write-Output 'new version is still running' }
            }
            Restore-Previous -Install $install -Backup $backup -Saved $saved -Created $created `
                -NewDirs @($newDirs)
            $failed = @{ Code = 'not_started'; Shown = $transcript; Marker = $marker
                         Log = $log; Transcript = $transcript }
            Write-Failure @failed
            $relaunch = $true
        }
    }
} finally {
    if ($relaunch) { Write-Output "relaunch: $exe" }
    try { Stop-Transcript | Out-Null } catch { Write-Output 'transcript was not running' }
    if ($relaunch) {
        $launch = @{ Exe = $exe; Install = $install; AckEnv = $ackEnv; ModulePath = $modulePath }
        try { Open-App @launch -AckPath '' | Out-Null } catch { Write-Output "relaunch failed: $($_.Exception.Message)" }
    }
}
exit 0
