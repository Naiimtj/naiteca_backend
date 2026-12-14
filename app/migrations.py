"""Alembic helpers shared by the application startup and backup restores."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND_ROOT = Path(__file__).resolve().parent.parent


def alembic_config() -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return config


def run_migrations() -> None:
    command.upgrade(alembic_config(), "head")


def head_revision() -> str:
    revision = ScriptDirectory.from_config(alembic_config()).get_current_head()
    if revision is None:
        raise RuntimeError("No hay una migración principal configurada.")
    return revision


def known_revisions(head: str = "heads") -> set[str]:
    return {script.revision for script in ScriptDirectory.from_config(alembic_config()).walk_revisions(head=head)}
