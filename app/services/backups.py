"""Verified MySQL-only backups, listing and restores.

Scheduled and manual ``.sql.gz`` files contain every table in the application
database, including JSON data and binary blobs. Local book files and generated
cache data are intentionally outside this module's scope. A restore validates a
safety dump first and can undo an interrupted restore on the next start.

A restore never hands SQL to a shell or to the ``mysql`` client (which runs
``\\!`` commands): statements are checked against what ``mysqldump`` emits and are
sent one by one through PyMySQL, which does not allow stacked statements.
"""

import fcntl
import gzip
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zlib
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

import pymysql
from sqlalchemy import func, select, update

from app import db as database
from app.config import get_settings
from app.migrations import head_revision, known_revisions, run_migrations
from app.models import User
from app.services import covers, trash
from app.services.scanner import scan_manager

logger = logging.getLogger("naiteca.backups")

TIERS = ("daily", "monthly", "yearly", "manual")
MANUAL_KEEP = 10
SAFETY_KEEP = 10
RESTORE_TIMEOUT = 900
MAX_DUMP_BYTES = 2 * 1024**3
MAX_STATEMENT_BYTES = 128 * 1024**2
LOCK_WAIT_SECONDS = 30
_NAME = re.compile(r"^[\w.-]+\.sql\.gz$")
_REQUIRED_TABLES = {"alembic_version", "books", "libraries", "users"}
_SHARING_TABLES = {"shelves", "shelf_books", "shelf_shares", "user_follows"}

# Session settings only: GLOBAL/PERSIST would outlive the restore and autocommit=0 would silently drop rows.
_SET = r"SET (?![^;*]*\b(?:GLOBAL|PERSIST|PERSIST_ONLY|PASSWORD|AUTOCOMMIT)\b)[^;*]*"
# A dump may only contain what mysqldump writes for a single database.
_EXACT_STATEMENT = re.compile(
    r"DROP TABLE IF EXISTS `\w+`"
    r"|LOCK TABLES `\w+` WRITE"
    r"|UNLOCK TABLES"
    rf"|/\*!\d{{5}} {_SET}\*/"
    rf"|{_SET}"
    r"|/\*!\d{5} ALTER TABLE `\w+` (?:DISABLE|ENABLE) KEYS \*/",
    re.IGNORECASE,
)
_PREFIX_STATEMENT = re.compile(r"CREATE TABLE `\w+` \(|INSERT INTO `\w+` VALUES\s*\(")
_REVISION = re.compile(r"INSERT INTO `alembic_version` VALUES\s*\('([\w.-]+)'\)")

# Held by every operation that dumps or replaces the database.
_lock = threading.Lock()


class BackupError(Exception):
    status = 503


class InvalidBackup(BackupError):
    """The file is unusable; nothing has been touched."""

    status = 422


class BackupBusy(BackupError):
    status = 409


class RestoreNotApplied(BackupBusy):
    """The restore stopped before the database was modified."""


class RestoreFailed(BackupError):
    status = 500


def _root() -> Path:
    return get_settings().backup_dir


def _describe(tier: str, path: Path) -> dict:
    stat = path.stat()
    return {
        "tier": tier,
        "name": path.name,
        "size_bytes": stat.st_size,
        "created_at": datetime.fromtimestamp(stat.st_mtime, UTC),
    }


def list_backups() -> list[dict]:
    backups = [
        _describe(tier, path)
        for tier in TIERS
        for path in (_root() / tier).glob("*.sql.gz")
        if path.is_file()
    ]
    return sorted(backups, key=lambda item: item["created_at"], reverse=True)


def backup_file(tier: str, name: str) -> Path:
    if tier not in TIERS or not _NAME.match(name):
        raise FileNotFoundError(name)
    root = _root().resolve()
    path = (root / tier / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise FileNotFoundError(name)
    return path


def _require_mysql(action: str) -> None:
    if not get_settings().is_mysql:
        raise BackupError(f"{action} solo está disponible con MySQL.")


def _prune(directory: Path, label: str, keep: int) -> None:
    dumps = sorted(
        directory.glob(f"naiteca_{label}_*.sql.gz"),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    for old in dumps[keep:]:
        old.unlink(missing_ok=True)


def _fsync(path: Path) -> None:
    """Flush a file or directory to disk; some filesystems (Docker Desktop shares) refuse it for folders."""
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _dump(label: str, keep: int) -> dict:
    settings = get_settings()
    if not shutil.which("mysqldump"):
        raise BackupError("mysqldump no está instalado en el contenedor de la API.")
    directory = _root() / "manual"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"naiteca_{label}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.sql.gz"
    handle, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
    temporary_path = Path(temporary)
    command = [
        "mysqldump",
        f"--host={settings.mysql_host}",
        f"--port={settings.mysql_port}",
        f"--user={settings.mysql_user}",
        "--protocol=TCP",
        "--skip-ssl",
        "--single-transaction",
        "--quick",
        "--no-tablespaces",
        "--hex-blob",
        "--default-character-set=utf8mb4",
        settings.mysql_database,
    ]
    environment = {**os.environ, "MYSQL_PWD": settings.mysql_password}
    try:
        with (
            os.fdopen(handle, "wb") as output,
            tempfile.TemporaryFile() as errors,
            gzip.GzipFile(fileobj=output, mode="wb", compresslevel=9) as compressed,
        ):
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, env=environment)
            assert process.stdout is not None
            shutil.copyfileobj(process.stdout, compressed)
            code = process.wait(timeout=RESTORE_TIMEOUT)
            errors.seek(0)
            message = errors.read().decode("utf-8", "replace").strip()
        if code != 0:
            raise BackupError(message[:500] or f"mysqldump terminó con código {code}")
        with temporary_path.open("rb") as source:
            inspect_dump(source, strict_schema=True)
        _fsync(temporary_path)
        os.replace(temporary_path, target)
        _fsync(directory)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BackupError(str(exc)) from exc
    finally:
        temporary_path.unlink(missing_ok=True)
    _prune(directory, label, keep)
    logger.info("Backup created: %s", target.name)
    return _describe("manual", target)


@contextmanager
def _operation_slot():
    path = _root() / "manual" / ".backup-operation.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_CREAT | os.O_RDONLY, 0o666)
    except OSError as exc:
        raise BackupError(f"No se pudo preparar el bloqueo de copias ({exc}).") from exc
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupBusy("Ya hay una copia programada o una restauración en curso.") from exc
        except OSError as exc:
            raise BackupError(f"No se pudo bloquear las copias ({exc}).") from exc
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def create_backup() -> dict:
    _require_mysql("Las copias bajo demanda")
    if not _lock.acquire(blocking=False):
        raise BackupBusy("Ya hay una copia o una restauración en curso.")
    try:
        with _operation_slot():
            return _dump("manual", MANUAL_KEEP)
    finally:
        _lock.release()


# --------------------------------------------------------------------- restore
def _statements(source: BinaryIO) -> Iterator[str]:
    """Yield the vetted statements of a dump; raise InvalidBackup for anything else."""
    source.seek(0)
    buffer: list[str] = []
    total = 0
    completed = False
    try:
        with gzip.GzipFile(fileobj=source, mode="rb") as stream:
            while raw := stream.readline(MAX_STATEMENT_BYTES + 1):
                total += len(raw)
                if len(raw) > MAX_STATEMENT_BYTES or total > MAX_DUMP_BYTES:
                    raise InvalidBackup("La copia es demasiado grande para restaurarla.")
                line = raw.decode("utf-8")
                if not buffer:
                    completed = completed or line.startswith("-- Dump completed")
                    comment = line.startswith("--") or (line.startswith("/*M!") and line.rstrip().endswith("*/"))
                    if comment or not line.strip():
                        continue
                buffer.append(line)
                if not line.rstrip().endswith(";"):
                    continue
                statement = "".join(buffer).strip().removesuffix(";").rstrip()
                buffer.clear()
                if not (_EXACT_STATEMENT.fullmatch(statement) or _PREFIX_STATEMENT.match(statement)):
                    raise InvalidBackup(f"La copia contiene una sentencia no permitida: {statement[:40]!r}.")
                yield statement
    except (OSError, EOFError, zlib.error, UnicodeDecodeError) as exc:
        raise InvalidBackup("El archivo está dañado o no es una copia válida.") from exc
    if buffer:
        raise InvalidBackup("La copia termina a mitad de una sentencia.")
    if not completed:
        raise InvalidBackup("La copia está incompleta: falta la marca final de mysqldump.")


def inspect_dump(source: BinaryIO, *, strict_schema: bool = False) -> str:
    """Check a whole dump without touching the database and return its migration revision."""
    tables: set[str] = set()
    columns: dict[str, set[str]] = {}
    revision = None
    for statement in _statements(source):
        if table := re.match(r"CREATE TABLE `(\w+)`", statement):
            name = table.group(1)
            tables.add(name)
            columns[name] = set(re.findall(r"^\s+`(\w+)`\s", statement, re.MULTILINE))
        elif found := _REVISION.match(statement):
            revision = found.group(1)
    if revision is None or not _REQUIRED_TABLES <= tables:
        raise InvalidBackup("El archivo no es una copia de la base de datos de Naiteca.")
    if revision not in known_revisions():
        raise InvalidBackup(
            f"La copia es de una versión más reciente de Naiteca (migración {revision}): actualiza la aplicación."
        )
    if strict_schema and revision == head_revision():
        expected = {
            name: {column.name for column in table.columns}
            for name, table in database.Base.metadata.tables.items()
        }
        expected["alembic_version"] = {"version_num"}
        missing = sorted(
            [name for name in expected if name not in tables]
            + [
                f"{name}.{column}"
                for name, names in expected.items()
                if name in tables
                for column in names - columns.get(name, set())
            ]
        )
        if missing:
            raise InvalidBackup(
                "La copia no contiene el esquema completo de Naiteca "
                f"({', '.join(missing)})."
            )
    history = known_revisions(revision)
    if "0015_shelf_sharing" in history and not _SHARING_TABLES <= tables:
        missing = ", ".join(sorted(_SHARING_TABLES - tables))
        raise InvalidBackup(f"La copia está incompleta: faltan tablas de estanterías o seguimientos ({missing}).")
    if "0016_follow_approval" in history:
        required = {
            "user_follows": {"follower_id", "followed_id", "created_at", "accepted_at"},
            "user_book_states": {"user_id", "book_id", "status", "read_at", "updated_at"},
        }
        if "0019_follow_privacy" in history:
            required["user_follows"].update({"share_reading", "share_read"})
        missing_columns = sorted(
            f"{table}.{column}"
            for table, names in required.items()
            for column in names - columns.get(table, set())
        )
        if missing_columns:
            raise InvalidBackup(
                f"La copia está incompleta: faltan columnas de consentimiento o lectura ({', '.join(missing_columns)})."
            )
    if "0017_nas_libraries" in history and "0018_library_sources" not in history:
        required_sources = {"source_url", "source_key", "source_username", "source_password", "source_error"}
        missing_sources = sorted(required_sources - columns.get("libraries", set()))
        if missing_sources:
            raise InvalidBackup(
                f"La copia está incompleta: faltan columnas de conexión al NAS ({', '.join(missing_sources)})."
            )
    if "0018_library_sources" in history:
        required = {
            "library_sources": {
                "id", "library_id", "url", "url_hash", "username", "password_encrypted",
                "available", "error", "book_count", "collection_count", "last_scanned_at",
            },
            "books": {"source_id"},
            "libraries": {"poster_source_id"},
            "collections": {"poster_source_id"},
        }
        missing_sources = sorted(
            f"{table}.{column}" for table, names in required.items() for column in names - columns.get(table, set())
        )
        if missing_sources:
            raise InvalidBackup(
                f"La copia está incompleta: faltan origenes de bibliotecas ({', '.join(missing_sources)})."
            )
    if "0020_user_avatars" in history:
        required = {"user_avatars": {"user_id", "data", "updated_at"}, "users": {"avatar_version"}}
        missing_photos = sorted(
            f"{table}.{column}" for table, names in required.items() for column in names - columns.get(table, set())
        )
        if missing_photos:
            raise InvalidBackup(f"La copia está incompleta: faltan fotos de perfil ({', '.join(missing_photos)}).")
    if "0021_reader_typography" in history:
        required_typography = {"reader_margins", "reader_line_height", "reader_font_family", "reader_letter_spacing"}
        missing_typography = sorted(required_typography - columns.get("users", set()))
        if missing_typography:
            raise InvalidBackup(
                f"La copia está incompleta: faltan ajustes de lectura ({', '.join(missing_typography)})."
            )
    if "0022_collection_languages" in history:
        required_editions = {
            "books": {"version_language"},
            "user_collection_states": {"reading_mode", "preferred_language"},
        }
        missing_editions = sorted(
            f"{table}.{column}"
            for table, names in required_editions.items()
            for column in names - columns.get(table, set())
        )
        if missing_editions:
            raise InvalidBackup(
                f"La copia está incompleta: faltan idiomas de edición ({', '.join(missing_editions)})."
            )
    if "0023_kobo_sync" in history:
        required_kobo = {
            "kobo_devices": {
                "id", "user_id", "name", "token_hash", "created_at", "last_sync_at",
            },
            "kobo_device_books": {
                "device_id", "book_id", "revision", "state_revision", "updated_at",
            },
            "kobo_reading_states": {
                "user_id", "book_id", "progress_percent", "data", "updated_at",
            },
        }
        missing_kobo = sorted(
            f"{table}.{column}"
            for table, names in required_kobo.items()
            for column in names - columns.get(table, set())
        )
        missing_tables = sorted(table for table in required_kobo if table not in tables)
        if missing_kobo or missing_tables:
            detail = ", ".join(missing_tables + missing_kobo)
            raise InvalidBackup(f"La copia está incompleta: faltan datos Kobo ({detail}).")
    if "0024_reader_tap_to_turn" in history:
        if "reader_tap_to_turn" not in columns.get("users", set()):
            raise InvalidBackup(
                "La copia está incompleta: falta el ajuste reader_tap_to_turn de lectura."
            )
    if "0025_shelf_collections" in history and "shelf_collections" not in tables:
        raise InvalidBackup(
            "La copia está incompleta: falta la tabla shelf_collections."
        )
    if "0026_home_reader_personalization" in history:
        required_personalization = {
            "users": {
                "reader_brightness",
                "reader_bold",
                "reader_word_spacing",
                "reader_paragraph_spacing",
                "reader_columns",
                "reader_justify",
                "reader_customization",
            },
            "user_book_states": {"hidden_from_reading"},
        }
        missing_personalization = sorted(
            f"{table}.{column}"
            for table, names in required_personalization.items()
            for column in names - columns.get(table, set())
        )
        if missing_personalization:
            raise InvalidBackup(
                "La copia está incompleta: faltan ajustes personales de lectura "
                f"({', '.join(missing_personalization)})."
            )
    if "0027_book_reader_fonts" in history:
        if "reader_font_family" not in columns.get("user_book_states", set()):
            raise InvalidBackup(
                "La copia está incompleta: falta user_book_states.reader_font_family."
            )
    if "0028_nas_scan_cache" in history:
        if "dir_mtimes" not in columns.get("library_sources", set()):
            raise InvalidBackup(
                "La copia está incompleta: falta library_sources.dir_mtimes."
            )
    if "0029_federated_shelves" in history:
        required_external = {
            "id",
            "shelf_id",
            "item_type",
            "source_hash",
            "server_url",
            "server_alias",
            "external_id",
            "title",
            "subtitle",
            "authors",
            "library_kind",
            "added_at",
        }
        missing_external = sorted(
            required_external - columns.get("shelf_external_items", set())
        )
        if "shelf_external_items" not in tables or missing_external:
            detail = (
                "shelf_external_items"
                if "shelf_external_items" not in tables
                else ", ".join(missing_external)
            )
            raise InvalidBackup(
                f"La copia está incompleta: faltan referencias remotas de estanterías ({detail})."
            )
    return revision


def _connect() -> pymysql.Connection:
    settings = get_settings()
    return pymysql.connect(
        host=settings.mysql_host,
        port=settings.mysql_port,
        user=settings.mysql_user,
        password=settings.mysql_password,
        database=settings.mysql_database,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=10,
        read_timeout=RESTORE_TIMEOUT,
        write_timeout=RESTORE_TIMEOUT,
        max_allowed_packet=256 * 1024**2,
        # Fail instead of hanging forever on the metadata locks of in-flight requests.
        init_command=f"SET @@session.lock_wait_timeout={LOCK_WAIT_SECONDS}, @@session.foreign_key_checks=0",
    )


def _replay(source: BinaryIO) -> None:
    """Replace every table of the database with the contents of the dump."""
    deadline = time.monotonic() + RESTORE_TIMEOUT
    modified = False
    try:
        with closing(_connect()) as connection, connection.cursor() as cursor:
            cursor.execute("SHOW TABLES")
            existing = [row[0] for row in cursor.fetchall()]
            # Dropping everything leaves no table of a newer schema behind to clash with later migrations.
            if existing:
                names = ", ".join("`" + name.replace("`", "``") + "`" for name in existing)
                cursor.execute(f"DROP TABLE IF EXISTS {names}")
            modified = True
            for statement in _statements(source):
                if time.monotonic() > deadline:
                    raise BackupError("Se agotó el tiempo máximo de restauración.")
                cursor.execute(statement)
    except pymysql.MySQLError as exc:
        reason = exc.args[-1] if exc.args else exc
        if not modified:
            # DROP TABLE is atomic in MySQL 8: a failure up to here (e.g. a lock wait timeout) changed nothing.
            raise RestoreNotApplied(
                f"La base de datos no ha cambiado ({reason}); inténtalo de nuevo en unos minutos."
            ) from exc
        raise BackupError(f"MySQL rechazó la restauración: {reason}") from exc


def _highest_token_version() -> int:
    with database.engine.connect() as connection:
        return connection.scalar(select(func.max(User.token_version))) or 0


def _revoke_sessions(floor: int) -> None:
    """Invalidate every session issued before the restore, whatever token_version the dump held."""
    with database.engine.begin() as connection:
        connection.execute(update(User).values(token_version=func.greatest(User.token_version, floor) + 1))


def _marker() -> Path:
    # manual/ is the only backup folder the API may write to.
    return _root() / "manual" / ".restore-in-progress"


def _mark_restore(safety_name: str) -> None:
    """Durably name the rollback copy before the first table is dropped."""
    marker = _marker()
    temporary = marker.with_name(f"{marker.name}.tmp")
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(safety_name, encoding="utf-8")
        _fsync(temporary)
        os.replace(temporary, marker)
    except OSError as exc:
        raise RestoreNotApplied(f"No se pudo preparar la restauración ({exc}); la base de datos no ha cambiado.") from exc
    _fsync(marker.parent)


def _apply_backup(source: BinaryIO) -> None:
    _replay(source)
    covers.clear_uploads()


def _restore(source: BinaryIO, revision: str) -> dict:
    safety = _dump("prerestore", SAFETY_KEEP)
    # One open handle for the check and a rollback: pruning the file meanwhile cannot affect it.
    with (_root() / "manual" / safety["name"]).open("rb") as safety_source:
        try:
            inspect_dump(safety_source, strict_schema=True)
        except InvalidBackup as exc:
            raise RestoreNotApplied(
                f"La copia del estado actual ({safety['name']}) no es válida: {exc} "
                "La base de datos no ha cambiado."
            ) from exc
        floor = _highest_token_version()
        _mark_restore(safety["name"])
        try:
            _apply_backup(source)
            run_migrations()
            _revoke_sessions(floor)
        except RestoreNotApplied:
            _marker().unlink(missing_ok=True)
            raise
        except Exception as exc:
            logger.exception("Restore failed; going back to %s", safety["name"])
            reason = str(exc)[:200] if isinstance(exc, BackupError) else type(exc).__name__
            try:
                _apply_backup(safety_source)
            except Exception as rollback:
                logger.exception("Rollback to %s failed", safety["name"])
                raise RestoreFailed(
                    f"La restauración falló ({reason}) y no se pudo recuperar el estado anterior. "
                    f"Reinicia la API para reintentarlo o restaura a mano «{safety['name']}»."
                ) from rollback
            _marker().unlink(missing_ok=True)
            raise RestoreFailed(
                f"La restauración falló ({reason}); la información de la base de datos sigue como estaba antes."
            ) from exc
        finally:
            database.engine.dispose()
        _marker().unlink(missing_ok=True)
    return {"safety_backup": safety, "source_revision": revision}


def restore_backup(tier: str, path: Path) -> dict:
    _require_mysql("La restauración de copias")
    # One open handle for the check and the replay: pruning or replacing the file meanwhile cannot affect it.
    with path.open("rb") as source:
        restored = _describe(tier, path)
        revision = inspect_dump(source, strict_schema=True)
        if not _lock.acquire(blocking=False):
            raise BackupBusy("Ya hay una copia o una restauración en curso.")
        try:
            with _operation_slot(), trash.deletion_slot() as free, scan_manager.paused() as idle:
                if not (free and idle):
                    raise BackupBusy("Hay un escaneo o una eliminación en curso: espera a que terminen.")
                return {"restored": restored, **_restore(source, revision)}
        finally:
            _lock.release()


def recover_interrupted_restore() -> bool:
    """Go back to the safety copy of a restore that never finished; runs before the startup migrations."""
    marker = _marker()
    try:
        name = marker.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False
    logger.warning("A restore was interrupted; going back to %s", name)
    try:
        with backup_file("manual", name).open("rb") as source:
            inspect_dump(source, strict_schema=True)
            _apply_backup(source)
    except (OSError, BackupError) as exc:
        raise RestoreFailed(
            f"Una restauración quedó a medias y no se pudo volver a «{name}» ({exc}). "
            "Restaura a mano una copia SQL válida."
        ) from exc
    finally:
        database.engine.dispose()
    marker.unlink(missing_ok=True)
    logger.warning("Database returned to %s after the interrupted restore", name)
    return True

