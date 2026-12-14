"""Read-only access to administrator-configured SMB libraries."""

import base64
import hashlib
import ipaddress
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import smbclient
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from smbprotocol.connection import Connection
from smbprotocol.exceptions import SMBException, SMBOSError, SMBResponseException
from smbprotocol.header import NtStatus
from smbprotocol.open import CreateOptions

from app.config import get_settings

_cache_lock = threading.Lock()


class NASUnavailable(OSError):
    pass


class NASPathUnavailable(NASUnavailable):
    """The server responded but a path below the configured root is inaccessible."""


class _Connections(dict[str, Connection]):
    """Isolate credentials and bound response waits on this source's connections."""

    def __init__(self, host: str):
        super().__init__()
        self._key = f"{host.lower()}:445"

    def __setitem__(self, key: str, connection: Connection) -> None:
        if key != self._key:
            connection.disconnect(close=False, timeout=2)
            raise NASUnavailable("El NAS ha intentado redirigir la conexion a otro servidor.")
        receive = connection.receive

        def bounded_receive(request, wait=True, timeout=None, resolve_symlinks=False):
            return receive(
                request, wait=wait, timeout=30 if timeout is None else min(timeout, 30),
                resolve_symlinks=False,
            )

        connection.receive = bounded_receive
        super().__setitem__(key, connection)


def _parts(value: str) -> tuple[str, ...]:
    parts = tuple(value.split("/")) if value else ()
    if any(
        part in ("", ".", "..")
        or part != part.rstrip(" .")
        or any(character in part for character in "\\:\x00")
        or any(ord(character) < 32 or ord(character) == 127 for character in part)
        for part in parts
    ):
        raise ValueError("La ruta debe quedar dentro de la carpeta compartida.")
    return parts


@dataclass(frozen=True)
class SMBLocation:
    host: str
    folders: tuple[str, ...]
    url: str

    def remote_path(self, relative: str = "") -> str:
        return "\\\\" + "\\".join((self.host, *self.folders, *_parts(relative)))


def parse_url(value: str) -> SMBLocation:
    value = value.strip()
    if value.startswith("\\\\"):
        value = "smb://" + value[2:].replace("\\", "/")
    if len(value) > 2048 or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("La URL del NAS no es correcta.")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ValueError("La URL del NAS no es correcta.") from None
    if parsed.scheme != "smb" or not host or port not in (None, 445):
        raise ValueError("Usa una URL SMB como smb://mi-nas/Libros (puerto 445).")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Introduce el usuario y la clave en sus campos, no en la URL.")
    if parsed.query or parsed.fragment or "\\" in value or re.search(r"%(?![0-9a-fA-F]{2})", parsed.path):
        raise ValueError("La URL debe apuntar a una carpeta compartida del NAS.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?", host):
            raise ValueError("El nombre o la IP del NAS no es correcto.") from None
    try:
        decoded = unquote(parsed.path, errors="strict")
    except UnicodeDecodeError:
        raise ValueError("La ruta del NAS no es correcta.") from None
    folders = _parts(decoded.removeprefix("/").removesuffix("/"))
    if not folders:
        raise ValueError("Falta la carpeta compartida: smb://mi-nas/Libros.")
    authority = f"[{host}]" if ":" in host else host
    canonical = urlunsplit(("smb", authority, "/" + quote("/".join(folders), safe="/"), "", ""))
    return SMBLocation(host, folders, canonical)


def _cipher() -> Fernet:
    secret = get_settings().jwt_secret_key
    if not secret:
        raise ValueError("Configura JWT_SECRET_KEY para guardar las credenciales del NAS.")
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=b"naiteca-nas-credentials-v1",
    ).derive(secret.encode())
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt_password(password: str) -> str:
    return _cipher().encrypt(password.encode()).decode()


def decrypt_password(encrypted: str | None) -> str:
    if not encrypted:
        return ""
    try:
        return _cipher().decrypt(encrypted.encode()).decode()
    except (InvalidToken, ValueError):
        raise NASUnavailable("Vuelve a guardar las credenciales del NAS.") from None


def cache_root() -> Path:
    root = get_settings().cache_dir.resolve() / "nas"
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise NASUnavailable("La carpeta de cache del NAS no es segura.")
    return root


def _check_stat(details) -> None:
    if stat.S_ISLNK(details.st_mode) or getattr(details, "st_file_attributes", 0) & 0x400:
        raise NASUnavailable("No se admiten enlaces en las carpetas del NAS.")


@contextmanager
def _network_errors(relative: str) -> Iterator[None]:
    try:
        yield
    except NASUnavailable:
        raise
    except (OSError, SMBException, ValueError) as exc:
        code = exc.ntstatus if isinstance(exc, SMBOSError) else (
            exc.status if isinstance(exc, SMBResponseException) else None
        )
        error_type = NASPathUnavailable if relative else NASUnavailable
        if code == NtStatus.STATUS_ACCESS_DENIED or isinstance(exc, PermissionError):
            message = "Acceso denegado. Revisa los permisos de lectura de la cuenta en esta ruta."
        elif code == NtStatus.STATUS_SHARING_VIOLATION:
            message = "Otro proceso tiene bloqueado el archivo en el NAS."
        elif isinstance(exc, FileNotFoundError) or code in (
            NtStatus.STATUS_NO_SUCH_FILE, NtStatus.STATUS_OBJECT_NAME_NOT_FOUND, NtStatus.STATUS_OBJECT_PATH_NOT_FOUND,
        ):
            message = "No existe la carpeta o el archivo en el NAS."
        elif code == NtStatus.STATUS_LOGON_FAILURE:
            error_type = NASUnavailable
            message = "El NAS ha rechazado las credenciales."
        else:
            error_type = NASUnavailable
            message = "No se puede acceder al NAS. Revisa la red y el servicio SMB."
        location = relative or "carpeta compartida"
        detail = f" (SMB 0x{code:08X})" if isinstance(code, int) else ""
        raise error_type(f"{location}: {message}{detail}") from None


class SMBClient:
    def __init__(self, url: str, username: str, password: str):
        self.location = parse_url(url)
        self._connections = _Connections(self.location.host)
        self._options = {
            "username": username, "password": password,
            "connection_cache": self._connections, "connection_timeout": 10,
            "auth_protocol": "ntlm", "require_signing": True,
        }
        self._checked_directories: set[str] = set()

    def __enter__(self) -> "SMBClient":
        return self

    def __exit__(self, *_args) -> None:
        for connection in self._connections.values():
            try:
                connection.disconnect(close=False, timeout=2)
            except (OSError, SMBException):
                pass
        self._connections.clear()

    def _check_directory(self, relative: str) -> None:
        parts = (*self.location.folders, *_parts(relative))
        for count in range(1, len(parts) + 1):
            remote = "\\\\" + "\\".join((self.location.host, *parts[:count]))
            if remote in self._checked_directories:
                continue
            with _network_errors("/".join(parts[len(self.location.folders):count])):
                details = smbclient.stat(remote, follow_symlinks=False, **self._options)
            _check_stat(details)
            if not stat.S_ISDIR(details.st_mode):
                raise NASUnavailable("La URL del NAS debe apuntar a una carpeta.")
            self._checked_directories.add(remote)

    def stat(self, relative: str):
        parts = _parts(relative)
        self._check_directory("/".join(parts[:-1]))
        with _network_errors(relative):
            details = smbclient.stat(self.location.remote_path(relative), follow_symlinks=False, **self._options)
        _check_stat(details)
        return details

    def entries(self, directory: str = "") -> list:
        self._check_directory(directory)
        with _network_errors(directory):
            with smbclient.scandir(self.location.remote_path(directory), **self._options) as entries:
                result = []
                for entry in entries:
                    if len(result) >= 100000:
                        raise NASUnavailable("La carpeta del NAS contiene demasiadas entradas.")
                    _parts(entry.name)
                    if "/" in entry.name:
                        raise NASUnavailable("El NAS ha devuelto un nombre de archivo no permitido.")
                    if not entry.is_symlink():
                        result.append(entry)
                return sorted(result, key=lambda entry: entry.name.casefold())

    def walk(
        self, hidden: Callable[[str], bool], stop: threading.Event, *, unreadable: dict[str, str] | None = None,
    ) -> list[tuple[str, float, list[str]]]:
        pending = [""]
        result: list[tuple[str, float, list[str]]] = []
        count = 0
        while pending:
            if stop.is_set():
                raise NASUnavailable("Escaneo del NAS cancelado.")
            directory = pending.pop()
            if len(directory) > 1000 or directory.count("/") > 64:
                raise NASUnavailable("Las carpetas del NAS superan la profundidad admitida.")
            names = []
            children = []
            try:
                entries = self.entries(directory)
                with _network_errors(directory):
                    for entry in entries:
                        if hidden(entry.name):
                            continue
                        count += 1
                        if count > 1000000:
                            raise NASUnavailable("La biblioteca supera el millon de entradas.")
                        if entry.is_dir(follow_symlinks=False):
                            children.append(f"{directory}/{entry.name}" if directory else entry.name)
                        elif entry.is_file(follow_symlinks=False):
                            names.append(entry.name)
                mtime = self.stat(directory).st_mtime
            except NASPathUnavailable as exc:
                if not directory or unreadable is None:
                    raise
                unreadable[directory] = str(exc)
                continue
            pending.extend(children)
            result.append((directory, mtime, names))
        return result

    def read_bytes(self, relative: str, limit: int) -> bytes:
        details = self.stat(relative)
        if details.st_size > limit:
            return b""
        with _network_errors(relative), smbclient.open_file(
            self.location.remote_path(relative), mode="rb", share_access="r",
            create_options=CreateOptions.FILE_OPEN_REPARSE_POINT, **self._options,
        ) as source:
            data = source.read(limit + 1)
        return data if len(data) <= limit else b""

    @contextmanager
    def temporary_file(self, relative: str, details=None) -> Iterator[Path]:
        details = details if details is not None else self.stat(relative)
        if not stat.S_ISREG(details.st_mode):
            raise NASUnavailable("El archivo del NAS no es un libro regular.")
        if details.st_size > get_settings().nas_max_file_mb * 1024 * 1024:
            raise NASUnavailable("El libro supera el limite de tamano configurado para el NAS.")
        root = cache_root()
        if shutil.disk_usage(root).free < details.st_size + 64 * 1024 * 1024:
            raise NASUnavailable("No hay espacio temporal suficiente para abrir este libro del NAS.")
        with tempfile.NamedTemporaryFile(dir=root, prefix="scan-", suffix=Path(relative).suffix, delete=False) as target:
            temporary = Path(target.name)
            try:
                with _network_errors(relative), smbclient.open_file(
                    self.location.remote_path(relative), mode="rb", share_access="r",
                    create_options=CreateOptions.FILE_OPEN_REPARSE_POINT, **self._options,
                ) as source:
                    copied = 0
                    while chunk := source.read(min(1024 * 1024, details.st_size - copied + 1)):
                        copied += len(chunk)
                        if copied > details.st_size:
                            raise NASUnavailable("El libro ha cambiado durante la lectura. Vuelve a escanear.")
                        target.write(chunk)
                    if copied != details.st_size:
                        raise NASUnavailable("La transferencia del libro desde el NAS ha quedado incompleta.")
                current = self.stat(relative)
                if current.st_size != details.st_size or abs(current.st_mtime - details.st_mtime) >= 0.001:
                    raise NASUnavailable("El libro ha cambiado durante la lectura. Vuelve a escanear.")
                target.flush()
                os.utime(temporary, (details.st_mtime, details.st_mtime))
                yield temporary
            finally:
                temporary.unlink(missing_ok=True)

    def cached_file(self, library_id: int, relative: str, size: int, mtime: float) -> Path:
        self.location.remote_path(relative)
        key = hashlib.sha256(f"{self.location.url}\0{relative}\0{size}\0{mtime}".encode()).hexdigest()
        target = cache_root() / f"book-{library_id}-{key}{Path(relative).suffix}"
        with _cache_lock:
            if target.is_file() and not target.is_symlink() and target.stat().st_size == size:
                os.utime(target)
                return target
        details = self.stat(relative)
        if details.st_size != size or abs(details.st_mtime - mtime) >= 0.001:
            raise NASUnavailable("El libro ha cambiado en el NAS. Vuelve a escanear la biblioteca.")
        with self.temporary_file(relative, details) as temporary, _cache_lock:
            os.replace(temporary, target)
            os.utime(target)
            _prune_cache(target)
        return target


def _prune_cache(current: Path) -> None:
    entries = [(entry.stat(), entry) for entry in cache_root().glob("book-*") if entry.is_file()]
    total = sum(details.st_size for details, _entry in entries)
    limit = max(1, get_settings().nas_cache_max_mb) * 1024 * 1024
    for details, entry in sorted(entries, key=lambda item: item[0].st_mtime):
        if total <= limit:
            break
        if entry != current and details.st_mtime < time.time() - 300:
            entry.unlink(missing_ok=True)
            total -= details.st_size