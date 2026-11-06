# SSH-сервер и ключи

SSH нужен только для подключения к общей папке на другом компьютере. Сервер настраивается один раз на том компьютере, где лежат сохранения.

## Сервер Linux: Ubuntu / Debian

На сервере откройте терминал и вставьте:

```bash
sudo apt update && sudo apt install -y openssh-server
sudo systemctl enable --now ssh
mkdir -p "$HOME/saves"
```

Если включён UFW, разрешите SSH: `sudo ufw allow OpenSSH`.

В мастере SyncMySaves на остальных устройствах укажите адрес этого компьютера, имя вашего пользователя Linux, порт **22** и папку **saves**. Пароль — пароль этого пользователя. Папка находится в его домашнем каталоге. [Инструкция Ubuntu](https://ubuntu.com/server/docs/openssh-server/).

## Сервер Windows

Откройте **PowerShell от имени администратора** на сервере и вставьте:

```powershell
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Set-Service sshd -StartupType Automatic
Start-Service sshd
if (-not (Get-NetFirewallRule -Name OpenSSH-Server-In-TCP -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -Name OpenSSH-Server-In-TCP -DisplayName 'OpenSSH Server' -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22
}
Enable-NetFirewallRule -Name OpenSSH-Server-In-TCP
```

Если установка попросит перезагрузку, перезагрузите компьютер и повторите команды начиная с `Set-Service`.

В проводнике откройте папку своего пользователя, например `C:\Users\Anna`, и создайте в ней папку **saves**. В мастере SyncMySaves на остальных устройствах укажите адрес сервера, имя этого пользователя Windows, порт **22**, папку **saves** и пароль учётной записи. PIN для входа по SSH не подходит. Удобно использовать отдельного обычного локального пользователя с паролем. [Установка OpenSSH от Microsoft](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_install_firstuse).

## Проверить сервер при первом подключении

При подключении к ещё не сохранённому адресу мастер, `run` или `manage_games` покажет отпечаток сервера. Посмотрите его непосредственно на сервере:

Linux:

```bash
for key in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf "$key"; done
```

Windows, PowerShell:

```powershell
Get-ChildItem "$env:ProgramData\ssh\ssh_host_*_key.pub" | ForEach-Object { ssh-keygen -lf $_.FullName }
```

Подтвердите, только если показанный отпечаток совпадает с одним из отпечатков сервера. SyncMySaves запомнит сервер и продолжит работу; повторять это при обычной синхронизации не нужно. После смены IP хранилища новый адрес подтверждается таким же вопросом в `run` или `manage_games`. Если ключ по уже сохранённому адресу изменится, соединение будет остановлено.

## Вместо пароля: личный ключ устройства

Для начала можно использовать пароль. Ключ удобнее для постоянной работы: на каждом устройстве свой ключ, и доступ одного устройства можно отозвать отдельно. Закрытый ключ остаётся у вас, на сервер копируется только файл **.pub**.

На каждом Linux/SteamOS-устройстве откройте терминал и вставьте:

```bash
mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
ssh-keygen -t ed25519 -f "$HOME/.ssh/syncmysaves_ed25519" -C SyncMySaves
```

На каждом Windows-устройстве откройте обычный PowerShell:

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.ssh" | Out-Null
ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\syncmysaves_ed25519" -C SyncMySaves
```

Если команда `ssh-keygen` на Windows не найдена, добавьте **Клиент OpenSSH** в дополнительных компонентах Windows. Если файл ключа уже есть, не перезаписывайте его. Для входа подходит существующий ключ с любым именем: укажите его настоящий путь в мастере. При генерации можно задать кодовую фразу; мастер SyncMySaves сохраняет её локально в зашифрованном виде.

### Передать публичный ключ серверу Linux

С Linux/SteamOS, заменив пользователя и адрес сервера:

```bash
ssh-copy-id -i "$HOME/.ssh/syncmysaves_ed25519.pub" USER@192.168.1.10
```

С Windows, в PowerShell:

```powershell
Get-Content "$env:USERPROFILE\.ssh\syncmysaves_ed25519.pub" | ssh USER@192.168.1.10 'umask 077; mkdir -p ~/.ssh; cat >> ~/.ssh/authorized_keys'
```

При первом входе потребуется пароль сервера. [Ключи OpenSSH на Linux](https://ubuntu.com/server/docs/openssh-server/#key-based-authentication).

### Передать публичный ключ серверу Windows

Откройте файл `syncmysaves_ed25519.pub` на своём устройстве и скопируйте всю строку `ssh-ed25519 ...`. На сервере откройте обычный PowerShell под пользователем, которым будет подключаться SyncMySaves, и вставьте:

```powershell
$publicKey = Read-Host 'Вставьте публичный ключ целиком'
$sshDir = Join-Path $env:USERPROFILE '.ssh'
New-Item -ItemType Directory -Force $sshDir | Out-Null
$keyFile = Join-Path $sshDir 'authorized_keys'
Add-Content -Encoding ascii $keyFile $publicKey
$account = "$env:USERDOMAIN\$env:USERNAME"
icacls.exe $sshDir /inheritance:r /grant:r "${account}:(OI)(CI)F" '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F'
icacls.exe $keyFile /inheritance:r /grant:r "${account}:F" '*S-1-5-18:F' '*S-1-5-32-544:F'
```

Если этот пользователь входит в группу **Администраторы**, вместо предыдущего блока выполните в PowerShell администратора:

```powershell
$publicKey = Read-Host 'Вставьте публичный ключ целиком'
$keyFile = Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
Add-Content -Encoding ascii $keyFile $publicKey
icacls.exe $keyFile /reset
icacls.exe $keyFile /inheritance:r /grant:r '*S-1-5-32-544:F' '*S-1-5-18:F'
```

Каждый публичный ключ добавляется отдельной строкой. [Пояснения Microsoft](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_keymanagement).

### Выбрать ключ в SyncMySaves

В `config/device.yaml` установите `setup.configured: false`, затем откройте `manage_games` двойным щелчком. В мастере выберите SSH и вход по ключу, укажите файл **без .pub**, например `~/.ssh/syncmysaves_ed25519`, и кодовую фразу, если задавали её.
