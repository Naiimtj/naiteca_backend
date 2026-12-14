"""Command line administration.

    python -m app.cli create-user USERNAME [--admin] [--name "Display name"] [--email mail]
    python -m app.cli set-password USERNAME
    python -m app.cli list-users
    python -m app.cli scan
    python -m app.cli repair-posters [--check] COLLECTION_ID [COLLECTION_ID ...]
"""

import argparse
import getpass
import sys

from pydantic import ValidationError
from sqlalchemy import select

from app import db as database
from app.models import Collection, User
from app.schemas import PasswordReset, UserCreate
from app.security import hash_password
from app.services import covers
from app.services.scanner import repair_collection_poster, scan_manager


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\n")
    first = getpass.getpass("Contraseña: ")
    if first != getpass.getpass("Repite la contraseña: "):
        raise SystemExit("Las contraseñas no coinciden.")
    return first


def _errors(exc: ValidationError) -> str:
    return "; ".join(error["msg"] for error in exc.errors())


def create_user(args: argparse.Namespace) -> None:
    try:
        payload = UserCreate(
            username=args.username,
            display_name=args.name or args.username,
            email=args.email,
            password=_read_password(args.password_stdin),
            is_admin=args.admin,
            must_change_password=not args.no_force_change,
        )
    except ValidationError as exc:
        raise SystemExit(_errors(exc)) from exc
    with database.SessionLocal() as db:
        if db.scalar(select(User.id).where(User.username == payload.username)):
            raise SystemExit(f"El usuario '{payload.username}' ya existe.")
        db.add(
            User(
                username=payload.username,
                display_name=payload.display_name,
                email=payload.email.lower() if payload.email else None,
                password_hash=hash_password(payload.password),
                is_admin=payload.is_admin,
                must_change_password=payload.must_change_password,
            )
        )
        db.commit()
    role = "administrador" if payload.is_admin else "lector"
    print(f"Usuario '{payload.username}' creado ({role}).")


def set_password(args: argparse.Namespace) -> None:
    try:
        payload = PasswordReset(new_password=_read_password(args.password_stdin))
    except ValidationError as exc:
        raise SystemExit(_errors(exc)) from exc
    with database.SessionLocal() as db:
        user = db.scalar(select(User).where(User.username == args.username.strip().lower()))
        if user is None:
            raise SystemExit(f"El usuario '{args.username}' no existe.")
        user.password_hash = hash_password(payload.new_password)
        user.must_change_password = not args.no_force_change
        user.token_version += 1
        db.commit()
    print(f"Contraseña actualizada para '{args.username}'.")


def list_users(_args: argparse.Namespace) -> None:
    with database.SessionLocal() as db:
        for user in db.scalars(select(User).order_by(User.username)):
            flags = [
                "admin" if user.is_admin else "lector",
                "activo" if user.is_active else "desactivado",
            ]
            print(f"{user.username:<24} {user.display_name:<30} {', '.join(flags)}")


def scan(_args: argparse.Namespace) -> None:
    status = scan_manager.run()
    print(
        f"Escaneo terminado: {status.added} nuevos, {status.updated} actualizados, "
        f"{status.removed} desaparecidos, {len(status.errors)} errores."
    )
    for error in status.errors:
        print(f"  - {error}")


def repair_posters(args: argparse.Namespace) -> None:
    failed = False
    for collection_id in dict.fromkeys(args.collection_ids):
        with database.SessionLocal() as db:
            collection = db.get(Collection, collection_id, with_for_update=not args.check)
            if collection is None:
                print(f"{collection_id}: colección no encontrada.", file=sys.stderr)
                failed = True
                continue
            uploaded = collection.custom_poster_color is not None
            kind = "custom-collections" if uploaded else "collections"
            missing = [size for size in covers.COVER_SIZES
                       if not covers.has_cached_image(covers.cover_path(kind, collection.id, size))]
            label = f"{collection.id} {collection.name} (v{collection.poster_version})"
            if not missing and (uploaded or collection.poster_file is not None):
                print(f"{label}: OK (thumb y full).")
                continue
            if args.check:
                origin = "MySQL" if uploaded else f"NAS {collection.poster_source_id}" if collection.poster_source_id else "local"
                print(f"{label}: origen registrado: {origin}; archivo: {collection.poster_file or '-'}; "
                      f"faltan en caché: {', '.join(missing) or 'ninguno'}.")
                failed = True
                continue
            try:
                origin = repair_collection_poster(db, collection)
            except (OSError, ValueError) as exc:
                print(f"{label}: {exc} No se han cambiado los metadatos.", file=sys.stderr)
                failed = True
                continue
            db.commit()
            print(f"{collection.id} {collection.name}: reparado desde {origin} (v{collection.poster_version}).")
    if failed:
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(prog="naiteca")
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create-user", help="Crea un usuario")
    create.add_argument("username")
    create.add_argument("--name", help="Nombre visible")
    create.add_argument("--email")
    create.add_argument("--admin", action="store_true")
    create.add_argument("--password-stdin", action="store_true")
    create.add_argument("--no-force-change", action="store_true", help="No exigir cambio de contraseña")
    create.set_defaults(handler=create_user)

    password = commands.add_parser("set-password", help="Restablece la contraseña de un usuario")
    password.add_argument("username")
    password.add_argument("--password-stdin", action="store_true")
    password.add_argument("--no-force-change", action="store_true")
    password.set_defaults(handler=set_password)

    commands.add_parser("list-users", help="Lista los usuarios").set_defaults(handler=list_users)
    commands.add_parser("scan", help="Escanea las bibliotecas").set_defaults(handler=scan)
    posters = commands.add_parser("repair-posters", help="Repara solo los pósteres de las colecciones indicadas")
    posters.add_argument("collection_ids", type=int, nargs="+", metavar="ID")
    posters.add_argument("--check", action="store_true", help="Comprueba la caché sin leer originales ni escribir")
    posters.set_defaults(handler=repair_posters)

    args = parser.parse_args()
    args.handler(args)


if __name__ == "__main__":
    main()
