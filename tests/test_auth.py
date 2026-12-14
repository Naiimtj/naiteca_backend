from app.config import get_settings
from tests.conftest import PASSWORD, create_user, login


def test_login_sets_an_http_only_cookie_and_me_returns_the_user(client):
    create_user("lector", display_name="Lectora")
    response = client.post("/auth/login", json={"username": "  LECTOR ", "password": PASSWORD})
    assert response.status_code == 200
    assert response.json()["display_name"] == "Lectora"
    cookie = response.headers["set-cookie"]
    assert get_settings().cookie_name in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "password_hash" not in response.json()
    assert client.get("/auth/me").json()["username"] == "lector"


def test_native_app_login_uses_a_cross_site_secure_cookie(client):
    create_user("app")
    response = client.post(
        "https://testserver/auth/login",
        headers={"Origin": "https://localhost"},
        json={"username": "app", "password": PASSWORD},
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://localhost"
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert "SameSite=none" in cookie
    assert "Secure" in cookie


def test_web_frontend_login_uses_a_cross_site_secure_cookie(client):
    create_user("web-app")
    response = client.post(
        "https://testserver/auth/login",
        headers={"Origin": "https://app.naiteca.test"},
        json={"username": "web-app", "password": PASSWORD},
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://app.naiteca.test"
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert "SameSite=none" in cookie
    assert "Secure" in cookie


def test_native_app_http_login_uses_a_non_secure_cookie(client):
    create_user("app-header")
    response = client.post(
        "/auth/login",
        headers={"X-Naiteca-Client": "capacitor"},
        json={"username": "app-header", "password": PASSWORD},
    )
    assert response.status_code == 200
    assert "SameSite=lax" in response.headers["set-cookie"]
    assert "Secure" not in response.headers["set-cookie"]


def test_native_app_preflight_accepts_credentials_and_json(client):
    response = client.options(
        "/auth/login",
        headers={
            "Origin": "https://localhost",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-naiteca-client",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://localhost"
    assert response.headers["access-control-allow-credentials"] == "true"
    allowed_headers = response.headers["access-control-allow-headers"].lower()
    assert "content-type" in allowed_headers
    assert "x-naiteca-client" in allowed_headers


def test_wrong_credentials_are_indistinguishable(client):
    create_user("lector")
    wrong_password = client.post("/auth/login", json={"username": "lector", "password": "otra-cosa"})
    unknown_user = client.post("/auth/login", json={"username": "nadie", "password": "otra-cosa"})
    assert wrong_password.status_code == unknown_user.status_code == 401
    assert wrong_password.json() == unknown_user.json()


def test_repeated_failures_are_throttled(client):
    create_user("lector")
    for _ in range(5):
        assert client.post("/auth/login", json={"username": "lector", "password": "incorrecta"}).status_code == 401
    blocked = client.post("/auth/login", json={"username": "lector", "password": PASSWORD})
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) > 0


def test_inactive_users_cannot_sign_in(client):
    create_user("baja", is_active=False)
    assert client.post("/auth/login", json={"username": "baja", "password": PASSWORD}).status_code == 401


def test_protected_routes_require_a_session(client):
    assert client.get("/libraries").status_code == 401
    assert client.get("/auth/me").status_code == 401


def test_temporary_password_must_be_replaced_first():
    create_user("nuevo", must_change=True)
    client = login("nuevo")
    blocked = client.get("/libraries")
    assert blocked.status_code == 403
    assert blocked.headers["x-naiteca-reason"] == "password-change-required"
    assert client.get("/auth/me").json()["must_change_password"] is True

    changed = client.post(
        "/me/password", json={"current_password": PASSWORD, "new_password": "mi-clave-nueva"}
    )
    assert changed.status_code == 200
    assert changed.json()["must_change_password"] is False
    assert client.get("/libraries").status_code == 200


def test_password_change_revokes_other_sessions():
    create_user("lector")
    first = login("lector")
    second = login("lector")
    response = first.post("/me/password", json={"current_password": PASSWORD, "new_password": "clave-distinta-1"})
    assert response.status_code == 200
    assert first.get("/auth/me").status_code == 200
    assert second.get("/auth/me").status_code == 401


def test_password_change_validation(reader):
    wrong = reader.post("/me/password", json={"current_password": "no-es", "new_password": "otra-clave-1"})
    assert wrong.status_code == 400
    short = reader.post("/me/password", json={"current_password": PASSWORD, "new_password": "corta"})
    assert short.status_code == 422
    assert "8 caracteres" in short.json()["detail"][0]["msg"]
    same = reader.post("/me/password", json={"current_password": PASSWORD, "new_password": PASSWORD})
    assert same.status_code == 400


def test_logout_clears_the_session(reader):
    assert reader.post("/auth/logout").status_code == 204
    assert reader.get("/auth/me").status_code == 401


def test_forged_tokens_are_rejected(client):
    create_user("lector")
    client.cookies.set(get_settings().cookie_name, "not-a-jwt")
    assert client.get("/auth/me").status_code == 401
