from __future__ import annotations

from copy import deepcopy
from getpass import getpass
import logging
from pathlib import Path
import stat

from .errors import ConfigError
from .config import save_common_settings
from .credentials import PlaintextSecret, migrate_credentials
from .retention import backup_retention_days
from .sftp_client import HostKeyConfirmationError, connect_sftp
from .yaml_edit import read_yaml, save_config


def local_device_path(config_path: Path, argument: str | None) -> Path:
    if argument is None:
        return config_path.with_name("device.yaml")
    path = Path(argument).expanduser()
    return path if path.is_absolute() else config_path.parent / path


def answer(label: str, default: str = "") -> str:
    prompt = f"{label} [{default}]: " if default else f"{label}: "
    return (input(prompt).strip() or default).strip('"').strip("'")


def confirm_server(host: str, fingerprint: str) -> bool:
    print(f"Ключ SSH-сервера {host} ещё не сохранён на этом устройстве.")
    print(f"Отпечаток сервера: {fingerprint}")
    print("Сравните отпечаток с данными на сервере или уточните его у владельца сервера.")
    try:
        return input("Отпечаток совпадает? Сохранить сервер? [да/нет]: ").strip().lower() in {"да", "yes", "y"}
    except (EOFError, OSError) as exc:
        raise HostKeyConfirmationError(
            "Не удалось получить подтверждение ключа сервера. "
            "Откройте run.bat / run.sh или manage_games.bat / manage_games.sh "
            "и ответьте на вопрос об отпечатке сервера.") from exc


def ensure_connection_setup(config_path: Path, device_argument: str | None = None, *, allow_prompt=True):
    device_path = local_device_path(config_path, device_argument)
    migrate_credentials(config_path, device_path)
    device = read_yaml(device_path)
    if device.get("setup", {}).get("configured", True):
        return
    if not allow_prompt:
        raise ConfigError("Откройте manage_games двойным щелчком и ответьте на вопросы о подключении.")
    settings = deepcopy(device)
    common = read_yaml(config_path)
    print("\nНастройка SyncMySaves. Ответьте на несколько вопросов.")
    print("Все ваши устройства должны подключаться к одной папке с сохранениями.")
    print("  1. Папка на этом компьютере или подключённый сетевой диск")
    print("  2. Другой компьютер по SSH (SFTP)")
    default = "1" if settings.get("storage", {}).get("mode") == "local" else "2"
    choice = answer("Способ подключения", default)
    if choice == "1":
        value = answer("Общая папка (скопируйте её путь из файлового менеджера)")
        if not value:
            raise ConfigError("Укажите путь к общей папке.")
        path = Path(value).expanduser()
        if not path.is_dir():
            raise ConfigError("Папка не найдена. Создайте или подключите её и повторите запуск.")
        settings.setdefault("storage", {})["mode"] = "local"
        settings.setdefault("paths", {})["local_sync_root"] = str(path.resolve())
    elif choice == "2":
        sftp = {**common.get("sftp", {}), **settings.get("sftp", {})}
        sftp["host"] = answer("IP-адрес или имя сервера", str(sftp.get("host", "")))
        sftp["username"] = answer("Имя пользователя на сервере", str(sftp.get("username", "")))
        port = answer("Порт SSH", str(sftp.get("port", 22)))
        if not sftp["host"] or not sftp["username"] or not port.isdecimal() or not 1 <= int(port) <= 65535:
            raise ConfigError("Укажите адрес сервера, пользователя и порт от 1 до 65535.")
        sftp["port"] = int(port)
        remote = answer("Папка на сервере", "saves")
        print("Вход: 1 — пароль; 2 — личный SSH-ключ (рекомендуется, если уже создан).")
        auth_choice = answer("Способ входа", "1")
        auth = {"known_hosts_file": "~/.ssh/known_hosts", "allow_unknown_host": False}
        if auth_choice == "1":
            auth.update(type="password", password=PlaintextSecret(getpass("Пароль пользователя сервера (ввод скрыт): ")))
        elif auth_choice == "2":
            key = Path(answer("Файл личного ключа", "~/.ssh/syncmysaves_ed25519")).expanduser()
            if not key.is_file():
                raise ConfigError("Файл ключа не найден. Выберите существующий личный ключ или вход по паролю.")
            auth.update(type="key", key_file=str(key), passphrase=PlaintextSecret(getpass("Кодовая фраза ключа (Enter, если нет): ")) or None)
        else:
            raise ConfigError("Выберите 1 или 2.")
        sftp["auth"] = auth
        ssh = client = None
        try:
            print("Проверка подключения…")
            ssh, client = connect_sftp({**sftp, "retries": 1}, logging.getLogger("syncmysaves.setup"),
                                       confirm_host_key=confirm_server)
            remote = client.normalize(remote)
            if not stat.S_ISDIR(client.stat(remote).st_mode):
                raise ConfigError("Выбранный путь на сервере не является папкой.")
        finally:
            try:
                if client is not None:
                    client.close()
            finally:
                if ssh is not None:
                    ssh.close()
        settings.setdefault("storage", {})["mode"] = "sftp"
        settings.setdefault("paths", {})["sftp_sync_root"] = remote
        shared_sftp = common.setdefault("sftp", {})
        local_sftp = settings.setdefault("sftp", {})
        for key in ("host", "port", "username"):
            shared_sftp[key] = sftp[key]
            local_sftp.pop(key, None)
        local_sftp["auth"] = auth
        # Connection setup on a new device must not publish an empty catalogue
        # over the existing server copy just because it was edited today.
        save_common_settings(config_path, common, retention_days=backup_retention_days(common, settings))
    else:
        raise ConfigError("Выберите 1 или 2.")
    settings.setdefault("setup", {})["configured"] = True
    save_config(device_path, settings, filter_hints=False, retention_days=backup_retention_days(common, settings))
    print("Настройки сохранены. Адрес, порт и пользователь SSH передаются в общем конфиге;")
    print("авторизация и пути этого устройства остаются локальными. Каталог игр загрузится автоматически.")
