"""Password hashing, session tokens and login throttling."""

import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import bcrypt
import jwt
from jwt.exceptions import InvalidTokenError

from app.config import get_jwt_secret, get_settings


def hash_password(password: str) -> str:
    rounds = get_settings().bcrypt_rounds
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=rounds)).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("ascii"))
    except ValueError:
        return False


@lru_cache
def _dummy_hash() -> str:
    return hash_password(secrets.token_hex(16))


def burn_password_check(password: str) -> None:
    """Spend the same time as a real check so unknown usernames are not revealed."""
    verify_password(password, _dummy_hash())


def create_session_token(user_id: int, token_version: int) -> str:
    settings = get_settings()
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id),
        "ver": token_version,
        "iat": now,
        "exp": now + timedelta(minutes=settings.access_token_expire_minutes),
    }
    return jwt.encode(payload, get_jwt_secret(), algorithm=settings.jwt_algorithm)


def decode_session_token(token: str) -> tuple[int, int] | None:
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            get_jwt_secret(),
            algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "exp"]},
        )
        return int(payload["sub"]), int(payload.get("ver", 0))
    except (InvalidTokenError, KeyError, TypeError, ValueError):
        return None


class LoginThrottle:
    """In-memory sliding window of failed logins per (ip, username) and per ip."""

    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _keys(ip: str, username: str) -> tuple[str, str]:
        return f"user:{ip}:{username.lower()}", f"ip:{ip}"

    def _recent(self, key: str, now: float, window: int) -> list[float]:
        attempts = [stamp for stamp in self._failures.get(key, []) if now - stamp < window]
        if attempts:
            self._failures[key] = attempts
        else:
            self._failures.pop(key, None)
        return attempts

    def retry_after(self, ip: str, username: str) -> int:
        settings = get_settings()
        window, limit = settings.login_window_seconds, settings.login_max_attempts
        now = time.monotonic()
        user_key, ip_key = self._keys(ip, username)
        with self._lock:
            blocked = []
            for key, maximum in ((user_key, limit), (ip_key, limit * 4)):
                attempts = self._recent(key, now, window)
                if len(attempts) >= maximum:
                    blocked.append(int(window - (now - attempts[-maximum])) + 1)
            return max(blocked, default=0)

    def failure(self, ip: str, username: str) -> None:
        now = time.monotonic()
        with self._lock:
            for key in self._keys(ip, username):
                self._failures.setdefault(key, []).append(now)

    def success(self, ip: str, username: str) -> None:
        with self._lock:
            self._failures.pop(self._keys(ip, username)[0], None)

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()


login_throttle = LoginThrottle()
