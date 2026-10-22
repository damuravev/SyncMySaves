"""Explicit, local-only brand migration. Remote operations are strictly reads."""
from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import shutil
import stat

from .config import LOCAL_FIELDS, LOCAL_SECTIONS, load_config, resolve_from_config
from .credentials import RECOVERY_MESSAGE, write_private
from .errors import ConfigError
from .lock import SingleInstanceLock
from .transport_factory import create_shared_transport, game_namespace
from .yaml_edit import editor, read_yaml


RECEIPT = ".syncmysaves-migration.json"
SERVER_MARKER = ".syncmysaves/migration-v1"
BARRIER = b"SyncMySaves migration barrier v1\n"
SERVER_VERSION = b"SyncMySaves migration v1\n"
INSTRUCTION = ("Нужен переход с SaveSync. Выполните инструкцию "
               "docs/MIGRATION_SAVESYNC_TO_SYNCMYSAVES.md, затем запустите "
               "run.bat / run.sh --migration-check и --migrate-from-savesync.")


def legacy_settings(data):
    for section, key, old in (("config_sync", "directory", ".savesync"),
                              ("sync", "temp_suffix", ".savesync.tmp"),
                              ("runtime", "lock_file", ".savesync.lock")):
        value = data.get(section, {}).get(key)
        if value is not None and str(value).replace("\\", "/").rstrip("/").split("/")[-1] == old:
            yield section, key, old


def require_current_brand(common, device):
    if list(legacy_settings(common)) or list(legacy_settings(device)):
        raise ConfigError(INSTRUCTION)


def require_completed_local_migration(path):
    receipt = path.parent / RECEIPT
    if receipt.exists():
        try:
            data = json.loads(receipt.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("status") == "complete":
                return
        except (ValueError, OSError):
            pass
        raise ConfigError("Переход не завершён. " + INSTRUCTION)


def storage_identity(config):
    if config.storage_mode == "local":
        return ["local", str(Path(config.local_sync_root).resolve())]
    sftp = config.section("sftp")
    return ["sftp", str(sftp.get("host", "")), int(sftp.get("port", 22)),
            str(sftp.get("username", "")), str(config.section("paths")["sftp_sync_root"])]


def fresh_device(config):
    # Installer timestamps a brand-new catalogue at the epoch. Never infer a
    # clean install from an empty state directory or a missing receipt alone.
    return (config.config_path.stat().st_mtime <= 1 and not config.games
            and config.device_raw.get("games") == {}
            and not list(legacy_settings(config.common_raw))
            and not list(legacy_settings(config.device_raw)))


def protect_migration_archives(config_dir):
    receipt = config_dir / RECEIPT
    if not receipt.exists():
        return False
    try:
        data = json.loads(receipt.read_text(encoding="utf-8"))
        return not isinstance(data, dict) or data.get("preserve_legacy_data", True) is not False
    except (ValueError, OSError):
        return True


def _read(transport, name, limit=16 * 1024 * 1024):
    with transport.open_read(name) as stream:
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ConfigError("Файл проверки миграции слишком большой.")
    return value


def check_server_barrier(config, sftp_client, *, migration=False):
    root = create_shared_transport(config, sftp_client)
    try:
        old = root.exists(".savesync")
        if old and (root.file_info(".savesync") is None or _read(root, ".savesync", 1024) != BARRIER):
            raise ConfigError("Старый служебный каталог не закрыт для SaveSync. " + INSTRUCTION)
        migrated = root.file_info(SERVER_MARKER) is not None
        if migrated:
            if not old or _read(root, SERVER_MARKER, 1024) != SERVER_VERSION:
                raise ConfigError("Повреждена преграда для старых клиентов или отметка перехода. " + INSTRUCTION)
            if not migration:
                if not (config.config_dir / RECEIPT).exists() and fresh_device(config):
                    return True
                require_completed_local_migration(config.config_path)
                try:
                    receipt = json.loads((config.config_dir / RECEIPT).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raise ConfigError(INSTRUCTION) from None
                if receipt.get("storage") != storage_identity(config):
                    raise ConfigError("Изменилось хранилище после перехода. " + INSTRUCTION)
        elif migration or old:
            raise ConfigError("На сервере нет проверенной отметки перехода. " + INSTRUCTION)
        return migrated
    finally:
        if config.storage_mode == "local":
            root.close()


def _yaml_text(data):
    stream = io.StringIO()
    editor().dump(data, stream)
    return stream.getvalue()


def _validate_catalogue(common):
    if list(legacy_settings(common)):
        raise ConfigError("Серверный конфиг содержит старые служебные имена. Исправьте его по инструкции.")
    if common.get("config_sync", {}).get("directory") != ".syncmysaves":
        raise ConfigError("При переходе config_sync.directory должен быть .syncmysaves.")
    if not common.get("config_sync", {}).get("enabled", False):
        raise ConfigError("При переходе нужна включённая синхронизация общего конфига.")
    for section in LOCAL_SECTIONS:
        if section in common:
            raise ConfigError(f"Серверный конфиг содержит локальный раздел {section}. Сначала обновите SaveSync до 1.4.14.")
    for section, keys in LOCAL_FIELDS.items():
        if any(key in common.get(section, {}) for key in keys):
            raise ConfigError(f"Серверный конфиг содержит локальные поля {section}. Сначала обновите SaveSync до 1.4.14.")


def _validate_bindings(previous, candidate):
    if storage_identity(previous) != storage_identity(candidate):
        raise ConfigError("Серверный конфиг меняет адрес или корень хранилища. Переход остановлен.")
    # Even disabled bindings must retain their game IDs in the authoritative catalogue.
    ids = set(previous.device_raw.get("games", {})) | set(previous.common_raw.get("games", {}))
    missing = ids - set(candidate.common_raw.get("games", {}))
    if missing:
        raise ConfigError("В серверном каталоге отсутствуют прежние ID игр: " + ", ".join(sorted(missing)))
    before = {game.game_id: game for game in previous.games}
    after = {game.game_id: game for game in candidate.games}
    if set(before) != set(after):
        raise ConfigError("Серверный конфиг меняет набор подключённых игр. Согласуйте каталог до перехода.")
    for game_id, game in before.items():
        current = after[game_id]
        if game_namespace(previous, game) != game_namespace(candidate, current):
            raise ConfigError(f"Изменился путь или состояние игры {game_id}. Переход остановлен.")
        if not Path(game.local_path).expanduser().is_absolute():
            raise ConfigError(f"Путь игры {game_id} относительный. Выполните переход в прежней папке установки и задайте абсолютный путь до резервирования.")
        if not Path(game.local_path).expanduser().is_dir():
            raise ConfigError(f"Папка подключённой игры {game_id} недоступна. Подключите её или отключите игру до резервирования.")


def run_migration(config_path: Path, device_argument=None, *, apply=False):
    """Validate before writing, retain originals, never publish a local catalogue."""
    logger = logging.getLogger("syncmysaves.migration")
    try:
        config = load_config(config_path, device_argument)
    except ConfigError as exc:
        if str(exc) == RECOVERY_MESSAGE:
            raise ConfigError("Не удалось открыть прежние секреты SSH. Восстановите свой data/state/secrets/ssh.key и его права на Linux/SteamOS либо используйте прежнюю учётную запись Windows. Авторизация и ключи не сброшены.") from None
        raise
    if config.device_config_path is None or "games" not in config.device_raw:
        raise ConfigError("Для перехода нужен device.yaml с привязками игр. Сначала установите SaveSync 1.4.14.")
    if not config.device_raw.get("setup", {}).get("configured", True):
        raise ConfigError("Сначала завершите настройку подключения в прежнем SaveSync.")
    # No layout, credential conversion, retention, logging files or state creation
    # is allowed on this path. Loading secrets only decrypts in memory.
    with ExitStack() as stack:
        if apply:
            lock_path = resolve_from_config(config, str(config.section("runtime").get("lock_file", ".syncmysaves.lock")))
            stack.enter_context(SingleInstanceLock(lock_path))
        sftp = None
        if config.storage_mode == "sftp":
            from .sftp_client import connect_sftp
            settings = deepcopy(config.section("sftp"))
            settings.setdefault("auth", {})["allow_unknown_host"] = False
            ssh, sftp = connect_sftp(settings, logger)
            stack.callback(ssh.close)
            stack.callback(sftp.close)
        check_server_barrier(config, sftp, migration=True)
        shared = create_shared_transport(config, sftp, ".syncmysaves")
        if config.storage_mode == "local":
            stack.callback(shared.close)
        filename = str(config.section("config_sync").get("filename", "config.yaml"))
        info = shared.file_info(filename)
        if info is None:
            raise ConfigError("Проверенный серверный config.yaml не найден. Переход остановлен.")
        content = _read(shared, filename)
        common = editor().load(content.decode("utf-8"))
        if not isinstance(common, dict):
            raise ConfigError("Серверный config.yaml должен быть YAML-объектом.")
        _validate_catalogue(common)
        candidate = load_config(config_path, device_argument, common_text=content.decode("utf-8"))
        _validate_bindings(config, candidate)
        # Confirm each selected game's remote directory through a read-only scan.
        from .transport_factory import create_game_transports
        state_dir = resolve_from_config(config, str(config.section("runtime").get("state_directory", "./state")))
        if config.games and not state_dir.is_dir():
            raise ConfigError("Не найдена прежняя папка состояния. Восстановите data/state из резервной копии.")
        for game in candidate.games:
            _, remote = create_game_transports(candidate, game, sftp)
            try:
                from .local_transport import LocalTransport
                is_directory = (remote.root.is_dir() if isinstance(remote, LocalTransport)
                                else stat.S_ISDIR(sftp.stat(remote.root).st_mode))
                if not is_directory:
                    raise ConfigError(f"На сервере отсутствует папка игры {game.game_id}. Переход остановлен.")
                # Validate existing state JSON; do not silently accept corrupt state.
                from .transport_factory import game_state_scope
                state_path = state_dir / f"{game_state_scope(config, game)}_{game.game_id}.json"
                if not state_path.is_file():
                    raise ConfigError(f"Не найдено прежнее состояние игры {game.game_id}. Восстановите data/state; для новой игры сначала завершите синхронизацию в SaveSync до резервирования.")
                state = json.loads(state_path.read_text(encoding="utf-8"))
                if (not isinstance(state, dict) or not isinstance(state.get("paths"), list)
                        or not all(isinstance(path, str) for path in state["paths"])):
                    raise ConfigError(f"Повреждено состояние игры {game.game_id}.")
            finally:
                if config.storage_mode == "local":
                    remote.close()
            print(f"Проверена игра: {game.game_id}; папка: {game.local_path}")
        # Detect config changes while validating; never bless an older read.
        if shared.file_info(filename) != info or _read(shared, filename) != content:
            raise ConfigError("Серверный конфиг изменился во время проверки. Повторите проверку.")
        if not apply:
            print("Проверка пройдена: доступ, общий конфиг, привязки и доступные состояния проверены. Данные не изменены.")
            return
        device = read_yaml(config.device_config_path)
        for section, key, old in list(legacy_settings(device)):
            value = str(device[section][key])
            device[section][key] = value.replace(old, old.replace("savesync", "syncmysaves"))
        # Avoid reserializing unchanged credentials and comments in the profile.
        device_text = _yaml_text(device)
        backup = state_dir / "brand-migration" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup.mkdir(parents=True, mode=0o700)
        shutil.copy2(config_path, backup / "config.yaml")
        shutil.copy2(config.device_config_path, backup / "device.yaml")
        receipt_path = config.config_dir / RECEIPT
        if receipt_path.exists():
            shutil.copy2(receipt_path, backup / RECEIPT)
        receipt = {"status": "pending", "storage": storage_identity(config), "preserve_legacy_data": True,
                   "server_sha256": hashlib.sha256(content).hexdigest(), "backup": str(backup)}
        write_private(receipt_path, json.dumps(receipt, ensure_ascii=False, indent=2))
        # Pending receipt stops every ordinary entrypoint after a partial write.
        original_device = config.device_config_path.stat()
        write_private(config.device_config_path, device_text)
        os.utime(config.device_config_path, ns=(original_device.st_atime_ns, original_device.st_mtime_ns))
        write_private(config_path, content.decode("utf-8"))
        os.utime(config_path, (info.mtime, info.mtime))
        final = load_config(config_path, device_argument)
        require_current_brand(final.common_raw, final.device_raw)
        _validate_bindings(config, final)
        receipt["status"] = "complete"
        write_private(receipt_path, json.dumps(receipt, ensure_ascii=False, indent=2))
        print(f"Локальный переход завершён. Конфиги для отката: {backup}")
        print("Серверные файлы, сохранения, ключи SSH и состояние игр не изменены.")
