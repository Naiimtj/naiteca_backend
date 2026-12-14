"""Authentication and authorization dependencies."""

from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import User
from app.security import decode_session_token

DbSession = Annotated[Session, Depends(get_db, scope="function")]


def _token(request: Request) -> str | None:
    token = request.cookies.get(get_settings().cookie_name)
    if token:
        return token
    header = request.headers.get("authorization", "")
    scheme, _, credentials = header.partition(" ")
    return credentials if scheme.lower() == "bearer" and credentials else None


def get_session_user(request: Request, db: DbSession) -> User:
    """Authenticated user, even if they still have to replace a temporary password."""
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Tu sesión ha caducado. Vuelve a iniciar sesión.",
    )
    token = _token(request)
    claims = decode_session_token(token) if token else None
    if claims is None:
        raise unauthorized
    user = db.get(User, claims[0])
    if user is None or not user.is_active or user.token_version != claims[1]:
        raise unauthorized
    return user


def get_current_user(user: Annotated[User, Depends(get_session_user)]) -> User:
    if user.must_change_password:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Debes cambiar tu contraseña temporal antes de continuar.",
            headers={"X-Naiteca-Reason": "password-change-required"},
        )
    return user


def require_admin(user: Annotated[User, Depends(get_current_user)]) -> User:
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Necesitas permisos de administración.")
    return user


SessionUser = Annotated[User, Depends(get_session_user)]
CurrentUser = Annotated[User, Depends(get_current_user)]
AdminUser = Annotated[User, Depends(require_admin)]
