"""Login, logout and session introspection."""

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.deps import DbSession, SessionUser
from app.models import User, utcnow
from app.routers.common import clear_session_cookie, set_session_cookie
from app.schemas import UserOut
from app.security import burn_password_check, login_throttle, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=200)


@router.post("/login", response_model=UserOut)
def login(payload: LoginRequest, request: Request, response: Response, db: DbSession) -> User:
    username = payload.username.strip().lower()
    ip = request.client.host if request.client else "unknown"
    retry_after = login_throttle.retry_after(ip, username)
    if retry_after:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Demasiados intentos fallidos. Espera unos minutos antes de volver a probar.",
            headers={"Retry-After": str(retry_after)},
        )
    user = db.scalar(select(User).where(User.username == username))
    if user is None:
        burn_password_check(payload.password)
    if user is None or not verify_password(payload.password, user.password_hash) or not user.is_active:
        login_throttle.failure(ip, username)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Usuario o contraseña incorrectos.")
    login_throttle.success(ip, username)
    user.last_login_at = utcnow()
    db.commit()
    set_session_cookie(response, request, user)
    return user


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(response: Response) -> None:
    clear_session_cookie(response)


@router.get("/me", response_model=UserOut)
def me(user: SessionUser) -> User:
    return user
