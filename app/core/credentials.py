"""Local SSH secrets: user-bound DPAPI on Windows, private Fernet key on Linux."""
from __future__ import annotations

import base64
from copy import deepcopy
import ctypes
from ctypes import wintypes
import io
import os
from pathlib import Path
import stat
import tempfile

from cryptography.fernet import Fernet, InvalidToken

from .errors import ConfigError


SECRET_FIELDS = ("password", "passphrase")
SECRET_PREFIX = "ss1:"
LEGACY_METHODS = {"dpapi-v1": 1, "fernet-v1": 2}
RECOVERY_MESSAGE = ("Не удалось открыть сохранённый пароль SSH или кодовую фразу ключа. "
                    "Повторите настройку подключения через manage_games "
                    "(setup.configured: false в config/device.yaml).")


def _dpapi(value: bytes, *, decrypt: bool = False) -> bytes:
    if os.name != "nt":
        raise ConfigError(RECOVERY_MESSAGE)

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    result = Blob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    operation = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    operation.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    # CRYPTPROTECT_UI_FORBIDDEN; never use machine-wide protection.
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ConfigError(RECOVERY_MESSAGE)
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel32.LocalFree(result.data)


def key_path(config_dir: Path) -> Path:
    # Import lazily: layout also uses the configuration archive functions.
    from .layout import managed_data_path
    return managed_data_path(config_dir, "./state") / "secrets" / "ssh.key"


def _fernet(config_dir: Path, *, create: bool = False) -> Fernet:
    if os.name == "nt":
        raise ConfigError(RECOVERY_MESSAGE)
    path = key_path(config_dir)
    try:
        if create:
            if not path.exists():
                # A plaintext legacy backup must not silently generate a new
                # key beside profiles encrypted with a missing original key.
                import yaml
                candidates = [candidate for suffix in ("*.yaml", "*.yml", "*.bak")
                              for candidate in config_dir.glob(suffix)]
                history = config_dir / "history"
                if history.is_dir() and not history.is_symlink():
                    candidates += [candidate for suffix in ("*.yaml", "*.yml", "*.bak")
                                   for candidate in history.glob(suffix)]
                for candidate in candidates:
                    if not candidate.is_file() or candidate.is_symlink():
                        continue
                    data = yaml.safe_load(candidate.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        for value in _auth(data).values():
                            if ((isinstance(value, str) and value.startswith(SECRET_PREFIX))
                                    or isinstance(value, dict) and "encrypted" in value):
                                raise ConfigError("Не найден прежний ключ шифрования SSH. Восстановите data/state/secrets/ssh.key из копии этого устройства; новый ключ не создан.")
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError("Symlink in secret storage")
        if create:
            path.parent.chmod(0o700)
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(Fernet.generate_key())
                    stream.flush()
                    os.fsync(stream.fileno())
        info = path.stat()
        directory = path.parent.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or directory.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077
                or stat.S_IMODE(directory.st_mode) & 0o077):
            raise ValueError("Secret storage must be private")
        return Fernet(path.read_bytes())
    except (OSError, ValueError):
        raise ConfigError(RECOVERY_MESSAGE) from None


def _auth(data: dict) -> dict:
    sftp = data.get("sftp", {})
    auth = sftp.get("auth", {}) if isinstance(sftp, dict) else {}
    return auth if isinstance(auth, dict) else {}


class PlaintextSecret(str):
    """A freshly entered/decoded password can itself start with our marker."""


def _pack_secret(method: int, token: bytes) -> str:
    return SECRET_PREFIX + base64.b64encode(bytes([method]) + token).decode("ascii")


def _unpack_secret(value: str | dict) -> tuple[int, bytes]:
    try:
        if isinstance(value, dict):
            method = LEGACY_METHODS[value["encrypted"]]
            token = value["value"]
            token = base64.b64decode(token, validate=True) if method == 1 else token.encode("ascii")
        else:
            payload = base64.b64decode(value[len(SECRET_PREFIX):], validate=True)
            method, token = payload[0], payload[1:]
        if method not in (1, 2) or not token:
            raise ValueError("Unknown secret format")
        return method, token
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise ConfigError(RECOVERY_MESSAGE) from None


def protect_secrets(data: dict, config_dir: Path) -> dict:
    """Return a copy; keep plaintext only in the caller's in-memory settings."""
    protected = deepcopy(data)
    auth = _auth(protected)
    for field in SECRET_FIELDS:
        value = auth.get(field)
        if value is None:
            continue
        if isinstance(value, dict):
            auth[field] = _pack_secret(*_unpack_secret(value))
            continue
        if not isinstance(value, str):
            raise ConfigError(f"sftp.auth.{field} должен быть строкой или зашифрованным значением.")
        if not isinstance(value, PlaintextSecret) and value.startswith(SECRET_PREFIX):
            _unpack_secret(value)
            continue
        if os.name == "nt":
            auth[field] = _pack_secret(1, _dpapi(value.encode()))
        else:
            auth[field] = _pack_secret(2, _fernet(config_dir, create=True).encrypt(value.encode()))
    return protected


def restore_secrets(data: dict, config_dir: Path) -> dict:
    restored = deepcopy(data)
    auth = _auth(restored)
    for field in SECRET_FIELDS:
        value = auth.get(field)
        if not isinstance(value, dict) and not (isinstance(value, str) and value.startswith(SECRET_PREFIX)):
            continue  # Existing plaintext is migrated by normal entrypoints.
        try:
            method, token = _unpack_secret(value)
            plaintext = _dpapi(token, decrypt=True) if method == 1 else _fernet(config_dir).decrypt(token)
            auth[field] = PlaintextSecret(plaintext.decode("utf-8"))
        except (KeyError, TypeError, ValueError, AttributeError, InvalidToken):
            raise ConfigError(RECOVERY_MESSAGE) from None
    return restored


def protected_yaml_text(text: str, config_dir: Path) -> str:
    from .yaml_edit import editor
    yaml = editor()
    data = yaml.load(text)
    if not isinstance(data, dict):
        return text
    protected = protect_secrets(data, config_dir)
    if protected == data:
        return text
    buffer = io.StringIO()
    yaml.dump(protected, buffer)
    return buffer.getvalue()


def write_private(path: Path, text: str) -> None:
    """Write without a world-readable temporary file or a plaintext archive."""
    descriptor, temporary_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        # Preserve server YAML bytes on Windows, including existing CRLF.
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def migrate_credentials(config_path: Path, device_path: Path) -> None:
    """Encrypt old profiles and snapshots in place, preserving catalogue age."""
    candidates = {}
    for path in (config_path, device_path):
        candidates[path] = path.parent
        for suffix in (".bak", ".savesync.bak", ".syncmysaves.bak"):
            candidates[path.with_name(path.name + suffix)] = path.parent
        history = path.parent / "history"
        if history.is_dir() and not history.is_symlink():
            candidates.update((snapshot, path.parent) for snapshot in history.iterdir())
    for path, config_dir in candidates.items():
        if path.is_symlink() or not path.is_file() or path.suffix not in {".yaml", ".yml", ".bak"}:
            continue
        original = path.stat()
        text = path.read_text(encoding="utf-8")
        protected = protected_yaml_text(text, config_dir)
        if protected != text:
            write_private(path, protected)
            os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
