"""Shared fixtures: throwaway SQLite database and data/cache directories per test."""

import os
import shutil
import tempfile
from pathlib import Path

_ROOT = Path(tempfile.mkdtemp(prefix="naiteca-tests-"))
os.environ.update(
    {
        "DATABASE_URL": f"sqlite:///{_ROOT / 'test.db'}",
        "RUN_MIGRATIONS_ON_STARTUP": "false",
        "SCAN_ON_STARTUP": "false",
        "SCAN_INTERVAL_MINUTES": "0",
        "JWT_SECRET_KEY": "tests-only-secret-0123456789abcdef0123456789abcdef",
        "DATA_DIR": str(_ROOT / "data"),
        "CACHE_DIR": str(_ROOT / "cache"),
        "BACKUP_DIR": str(_ROOT / "backups"),
        "BCRYPT_ROUNDS": "4",
        "CORS_ORIGINS": '["https://app.naiteca.test"]',
    }
)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import User  # noqa: E402
from app.security import hash_password, login_throttle  # noqa: E402
from app.services.scanner import scan_manager  # noqa: E402
from tests import factories  # noqa: E402

PASSWORD = "contraseña-segura"


@pytest.fixture(autouse=True)
def _isolated_state():
    settings = get_settings()
    for folder in (settings.data_dir, settings.cache_dir, settings.backup_dir):
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
    Base.metadata.create_all(engine)
    login_throttle.reset()
    yield
    Base.metadata.drop_all(engine)


@pytest.fixture
def db():
    with SessionLocal() as session:
        yield session


@pytest.fixture
def data_dir() -> Path:
    return get_settings().data_dir


def create_user(username: str, *, admin: bool = False, must_change: bool = False, **fields) -> User:
    with SessionLocal() as session:
        user = User(
            username=username,
            display_name=fields.pop("display_name", username.title()),
            password_hash=hash_password(fields.pop("password", PASSWORD)),
            is_admin=admin,
            must_change_password=must_change,
            **fields,
        )
        session.add(user)
        session.commit()
        return user


def login(username: str, password: str = PASSWORD) -> TestClient:
    client = TestClient(app)
    response = client.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return client


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def reader() -> TestClient:
    create_user("lector", display_name="Lectora Ávida")
    return login("lector")


@pytest.fixture
def admin() -> TestClient:
    create_user("admin", admin=True, display_name="Administración")
    return login("admin")


@pytest.fixture
def library(data_dir: Path) -> Path:
    """A small library tree that mirrors the real naming conventions."""
    books = data_dir / "Libros"
    factories.make_epub(books / "_oneshots" / "El Hobbit - J. R. R. Tolkien.epub", "El Hobbit", ["J. R. R. Tolkien"])
    (books / "_oneshots" / "El Hobbit - J. R. R. Tolkien.jpg").write_bytes(factories.image_bytes((200, 30, 30)))
    saga = books / "Harry Potter  - J. K. Rowling"
    factories.make_epub(
        saga / "Harry Potter y la camara secreta - J. K. Rowling.epub",
        "Harry Potter y la cámara secreta", ["J. K. Rowling"], series="Harry Potter", index=2,
    )
    factories.make_epub(
        saga / "Harry Potter y la piedra filosofal - J. K. Rowling.epub",
        "Harry Potter y la piedra filosofal", ["J. K. Rowling"], series="Harry Potter", index=1,
        subjects=("Fantástico", "Juvenil"),
    )
    (saga / "poster.jpg").write_bytes(factories.image_bytes((10, 10, 10)))
    factories.make_pdf(books / "_oneshots" / "Manual de estilo.pdf", pages=18, title="Manual de estilo", author="Ana Pérez")

    comics = data_dir / "Comics"
    factories.make_cbz(comics / "Spy Family" / "Spy Family - Tomo 02 (#006-011).cbz", pages=16)
    factories.make_cbz(comics / "Spy Family" / "Spy Family - Tomo 01 (#001-005).cbz", pages=20)
    factories.make_cbz(
        comics / "Astérix y Obélix" / "Asterix - El Menhir de Oro (R. Goscinny, A. Uderzo; ed. Salvat; 2020).cbr",
        pages=4,
    )
    (comics / "Astérix y Obélix" / "poster.webp").write_bytes(factories.image_bytes((250, 200, 0), fmt="WEBP"))
    (comics / ".DS_Store").write_bytes(b"\0")
    return data_dir


@pytest.fixture
def scanned(library: Path) -> Path:
    status = scan_manager.run()
    assert status.errors == [], status.errors
    return library
