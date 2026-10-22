param(
    [ValidateSet('finish', 'runtime_missing', 'ui_runtime_missing', 'python_missing', 'install_failed')]
    [string]$Action = 'finish',
    [int]$Code = 0
)

# UTF-8 with BOM lets Windows PowerShell 5 read Russian independently of cmd's code page.
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [Console]::OutputEncoding
$missingRuntime = 'Сначала запустите install.bat в основной папке.'

switch ($Action) {
    'runtime_missing' { [Console]::WriteLine('[SyncMySaves] ' + $missingRuntime); return }
    'ui_runtime_missing' {
        Add-Type -AssemblyName System.Windows.Forms
        [void][System.Windows.Forms.MessageBox]::Show($missingRuntime, 'SyncMySaves', 'OK', 'Error')
        return
    }
    'python_missing' {
        [Console]::WriteLine('[SyncMySaves] Python не найден.')
        [Console]::WriteLine('Установите обычный Python 3.14: https://www.python.org/downloads/windows/')
        [Console]::WriteLine('Затем снова откройте install.bat.')
        return
    }
    'install_failed' {
        [Console]::WriteLine('[SyncMySaves] Установка не завершена. Причина указана выше.')
        return
    }
}

[Console]::WriteLine()
if ($Code -ne 0) {
    [Console]::WriteLine("[SyncMySaves] Операция завершилась с ошибкой (код $Code).")
    [Console]::WriteLine('Исправьте указанную выше ошибку и повторите запуск.')
    [Console]::Write('Нажмите Enter, чтобы закрыть окно... ')
    [void][Console]::ReadLine()
    return
}

[Console]::WriteLine('[SyncMySaves] Готово. Окно закроется автоматически через 5 секунд.')
[Console]::Write('Нажмите Enter, чтобы закрыть сейчас... ')
if ([Console]::IsInputRedirected) {
    Start-Sleep -Seconds 5
    return
}
$timer = [System.Diagnostics.Stopwatch]::StartNew()
while ($timer.Elapsed.TotalSeconds -lt 5) {
    if ([Console]::KeyAvailable) {
        $key = [Console]::ReadKey($true)
        if ($key.Key -eq [ConsoleKey]::Enter) { return }
    }
    Start-Sleep -Milliseconds 50
}
