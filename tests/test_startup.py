import contextlib

import pytest
from sqlalchemy.exc import OperationalError

from app import main


class FlakyEngine:
    def __init__(self, *codes: int) -> None:
        self.codes = list(codes)
        self.attempts = 0

    def connect(self):
        self.attempts += 1
        if self.codes:
            code = self.codes.pop(0)
            raise OperationalError("SELECT 1", {}, Exception(code, "mysql error"))
        return contextlib.nullcontext()


def test_waits_until_the_database_accepts_connections(monkeypatch):
    engine = FlakyEngine(2003, 2003)
    monkeypatch.setattr(main.database, "engine", engine)
    main.wait_for_database(timeout=5, interval=0)
    assert engine.attempts == 3


def test_wrong_credentials_fail_fast(monkeypatch, caplog):
    engine = FlakyEngine(main.MYSQL_ACCESS_DENIED, 2003)
    monkeypatch.setattr(main.database, "engine", engine)
    with pytest.raises(OperationalError):
        main.wait_for_database(timeout=5, interval=0)
    assert engine.attempts == 1
    assert "MYSQL_PASSWORD" in caplog.text


def test_gives_up_after_the_timeout(monkeypatch):
    engine = FlakyEngine(*[2003] * 50)
    monkeypatch.setattr(main.database, "engine", engine)
    with pytest.raises(OperationalError):
        main.wait_for_database(timeout=0, interval=0)
    assert engine.attempts == 1
