# SaveSync

SaveSync — двусторонняя синхронизация игровых сохранений между Windows и SteamOS. Каждое устройство может работать с общим хранилищем локально или через SFTP; более новый файл по `mtime` копируется на другую сторону, перезаписываемая версия резервируется, а запись выполняется атомарно с опциональной SHA256-проверкой.

## Установка

Windows:

```powershell
.\install.bat
```

SteamOS Desktop Mode:

```bash
chmod +x install.sh run.sh
./install.sh
```

Установщик создаёт два файла:

- `config.yaml` — общий конфиг игр и синхронизации; его можно одинаковым использовать на обоих устройствах;
- `device.yaml` — локальная роль, способ доступа и секреты. Этот файл не синхронизируется и исключён из Git.

Старый единый конфиг с `runtime.platform` и `paths.windows_sync_root` продолжает поддерживаться.

## Роль и способ подключения

Windows с локальной общей папкой:

```yaml
runtime:
  platform: windows
storage:
  mode: local
paths:
  local_sync_root: 'D:\sftpuser\saves'
```

Windows или SteamOS через SFTP:

```yaml
runtime:
  platform: windows  # или steamos
storage:
  mode: sftp
sftp:
  auth:
    type: key
    key_file: 'C:\Users\User\.ssh\id_ed25519'
    known_hosts_file: 'C:\Users\User\.ssh\known_hosts'
    allow_unknown_host: false
```

Адрес сервера, пользователь и SFTP-корень находятся в общем `config.yaml`. Пароль, ключи и локальные пути храните только в `device.yaml`. Оба устройства могут независимо выбрать `local` или `sftp` — роль ОС больше не определяет транспорт.

## Игры и файловые фильтры

```yaml
games:
  bg3:
    name: "Baldur's Gate 3"
    enabled: true
    windows: 'C:\Users\User\...\PlayerProfiles'
    steamos: '/home/deck/.../PlayerProfiles'
    filters:
      include:
        files: ['Savegames/Profile/save.lsv']
        glob: ['**/*.lsv', '*.lsv']
        regex: ['(^|/)Savegames/.*\.lsv$']
      exclude:
        glob: ['**/Cache/**', '**/*.tmp']
        regex: ['(^|/)backup-[0-9]+\.sav$']
```

`files` — точное перечисление относительных путей, `glob` — маски, `regex` — регулярные выражения. Достаточно совпадения с любым правилом `include`; после этого любое совпадение `exclude` исключает файл. Если `include` отсутствует, разрешены все файлы кроме исключённых.

Добавить игру без ручного редактирования YAML можно кроссплатформенной утилитой:

```powershell
.\add_game.bat
```

```bash
./add_game.sh
```

Утилита определяет текущую платформу из `device.yaml`. Если в конфиге уже есть игры, у которых заполнен путь только для другого устройства, она покажет их списком. Можно выбрать существующую игру и ввести только недостающий путь — название, ID и уже заполненный адрес повторно вводить не потребуется.

При создании новой игры неизвестный путь для другой платформы можно оставить пустым, нажав Enter: Windows требует только `windows`, а SteamOS — только `steamos`. Перед первым запуском игры на второй платформе соответствующий путь нужно заполнить. ID строится автоматически из согласных латинских букв и цифр, а при совпадении добавляется числовой суффикс. Есть и неинтерактивный режим:

```bash
./add_game.sh --name "Cyberpunk 2077" --windows "C:\Saves" --steamos "/home/deck/saves"
```

Для дополнения конкретной существующей игры без меню используйте `--game-id`, например:

```bash
./add_game.sh --game-id cybrpnk2077 --steamos "/home/deck/saves"
```

При запуске `install.sh`, `add_game.sh` или консольного `run.sh` из Dolphin скрипт автоматически открывает Konsole с режимом `--hold`: весь вывод и ошибки остаются на экране. При запуске из уже открытого терминала дополнительное окно не создаётся.

## Синхронизация общего конфига

После того как доступ к общему хранилищу проверен на обоих устройствах, можно включить:

```yaml
config_sync:
  enabled: true
  directory: '.savesync'
  filename: 'config.yaml'
```

Перед синхронизацией игр SaveSync сравнит локальный `config.yaml` с копией в общем хранилище и перенесёт более новый. Загруженная версия применяется в том же запуске, а прежняя сохраняется как `config.yaml.savesync.bak`. `device.yaml` не передаётся, поэтому роль, локальный транспорт и секреты не попадут на другое устройство. SaveSync не разрешит включить эту функцию без `device.yaml` или пока `sftp.auth` остаётся в общем конфиге.

## Запуск и интерфейс

Консольный запуск:

```powershell
.\run.bat --dry-run
.\run.bat
```

```bash
./run.sh --dry-run
./run.sh
```

SteamOS автоматически открывает полноэкранное controller-friendly окно в Game Mode. На Windows для запуска без консольного окна используйте `run_ui.vbs`. Если Xbox-оболочка принимает только EXE, укажите `C:\Windows\System32\wscript.exe`, а в аргументах — полный путь к `run_ui.vbs`.

```powershell
wscript.exe .\run_ui.vbs
```

`run_ui.bat` оставлен как совместимый ярлык, но при запуске самого `.bat` Windows может кратковременно показать консоль до передачи управления скрытому launcher-у.

Во время работы полноэкранное окно показывает игру, текущий файл, число обработанных файлов, полосу прогресса и среднюю скорость фактически переданных данных. Системные уведомления в UI-режиме отключены, чтобы toast не перекрывал интерфейс. После результата окно закрывается автоматически; его также можно закрыть любой кнопкой контроллера, Enter, Escape, Space, касанием или мышью.

## Безопасность и служебные данные

```yaml
sync:
  mtime_tolerance_seconds: 2
  verify_sha256: true
  backup_before_overwrite: true
  delete_missing_files: false
  temp_suffix: '.savesync.tmp'
```

Удаления по умолчанию не распространяются. При `delete_missing_files: true` они применяются только при наличии состояния прошлого успешного запуска. Журналы находятся в `logs/`, резервные копии — в `backups/`, состояние — в `state/`.

SFTP host key рекомендуется заранее добавить в `known_hosts`; `allow_unknown_host: true` используйте только в доверенной сети. Проверка уведомлений: `run.bat --test-notification` или `run.sh --test-notification`.

Для графического интерфейса используется `pygame-ce`, импортируемый в коде как `pygame`. В отличие от старого `pygame 2.6.1`, пакет содержит готовые Windows wheels для актуальных версий Python и не требует Visual Studio Build Tools.
