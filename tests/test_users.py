from tests import factories
from tests.conftest import PASSWORD, create_user, login


def test_profile_update_and_stats(reader):
    response = reader.patch(
        "/me",
        json={"display_name": "  Nuevo Nombre ", "email": "Lectora@Example.com", "bio": "Me gusta leer.",
              "avatar_color": "violet", "theme": "dark"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["display_name"] == "Nuevo Nombre"
    assert body["email"] == "lectora@example.com"
    assert (body["avatar_color"], body["theme"]) == ("violet", "dark")
    settings = reader.patch("/me", json={"reader_theme": "dark", "reader_font_size": 22})
    assert settings.status_code == 200
    assert (settings.json()["reader_theme"], settings.json()["reader_font_size"]) == ("dark", 22)
    assert reader.get("/auth/me").json()["reader_font_size"] == 22
    assert reader.patch("/me", json={"email": ""}).json()["email"] is None
    assert reader.get("/me/stats").json() == {"read": 0, "reading": 0, "favorites": 0, "shelves": 0, "downloads": 0}


def test_profile_rejects_invalid_values(reader):
    assert reader.patch("/me", json={"email": "no-es-un-correo"}).status_code == 422
    assert reader.patch("/me", json={"theme": "neon"}).status_code == 422
    assert reader.patch("/me", json={"reader_theme": "neon"}).status_code == 422
    assert reader.patch("/me", json={"reader_font_size": 50}).status_code == 422
    assert reader.patch("/me", json={"display_name": "   "}).status_code == 422
    assert reader.patch("/me", json={"bio": "x" * 501}).status_code == 422


def test_book_reader_typography_is_persisted(reader, admin):
    defaults = {
        "reader_margins": 20,
        "reader_line_height": 1.72,
        "reader_font_family": "newsreader",
        "reader_letter_spacing": 0,
        "reader_tap_to_turn": False,
    }
    initial = reader.get("/auth/me").json()
    assert {key: initial[key] for key in defaults} == defaults
    settings = {
        "reader_margins": 32,
        "reader_line_height": 1.9,
        "reader_font_family": "literata",
        "reader_letter_spacing": 0.04,
        "reader_tap_to_turn": True,
    }
    saved = reader.patch("/me", json=settings)
    assert saved.status_code == 200
    assert {key: saved.json()[key] for key in settings} == settings
    assert {key: reader.get("/auth/me").json()[key] for key in settings} == settings
    unchanged = reader.patch("/me", json=dict.fromkeys(settings)).json()
    assert {key: unchanged[key] for key in settings} == settings
    other = admin.get("/auth/me").json()
    assert {key: other[key] for key in defaults} == defaults
    for family in ("book", "newsreader", "literata", "lora", "atkinson"):
        assert reader.patch("/me", json={"reader_font_family": family}).json()["reader_font_family"] == family
    for margins, height, spacing in ((0, 1.2, 0), (48, 2.4, 0.12)):
        assert reader.patch("/me", json={
            "reader_margins": margins, "reader_line_height": height, "reader_letter_spacing": spacing,
        }).status_code == 200


def test_book_reader_theme_customization_is_persisted(reader):
    defaults = {
        "reader_brightness": 1,
        "reader_bold": False,
        "reader_word_spacing": 0,
        "reader_paragraph_spacing": 0,
        "reader_columns": 0,
        "reader_justify": True,
        "reader_customization": True,
    }
    initial = reader.get("/auth/me").json()
    assert {key: initial[key] for key in defaults} == defaults

    settings = {
        "reader_theme": "calm",
        "reader_brightness": 0.78,
        "reader_bold": True,
        "reader_word_spacing": 0.12,
        "reader_paragraph_spacing": 1.25,
        "reader_columns": 2,
        "reader_justify": False,
        "reader_customization": False,
    }
    saved = reader.patch("/me", json=settings)
    assert saved.status_code == 200
    assert {key: saved.json()[key] for key in settings} == settings
    assert {key: reader.get("/auth/me").json()[key] for key in settings} == settings

    for field, values in (
        ("reader_brightness", (0.49, 1.01, "NaN")),
        ("reader_word_spacing", (-0.01, 0.31, "Infinity")),
        ("reader_paragraph_spacing", (-0.01, 2.01, "NaN")),
        ("reader_columns", (-1, 3)),
    ):
        for value in values:
            assert reader.patch("/me", json={field: value}).status_code == 422


def test_book_reader_typography_rejects_invalid_values(reader):
    for field, values in (
        ("reader_margins", (-1, 49, 1.5)),
        ("reader_line_height", (0, 1.19, 2.41, "NaN", "Infinity")),
        ("reader_font_family", ("unknown", "url(https://example.com/font.woff2)", "")),
        ("reader_letter_spacing", (-0.01, 0.13, "NaN", "Infinity")),
    ):
        for value in values:
            assert reader.patch("/me", json={field: value}).status_code == 422


def test_profile_bio_can_be_cleared(reader):
    assert reader.patch("/me", json={"bio": "Hola"}).json()["bio"] == "Hola"
    assert reader.patch("/me", json={"bio": "  "}).json()["bio"] is None
    assert reader.patch("/me", json={"bio": None}).status_code == 200


def test_home_sections_can_be_hidden(reader):
    assert reader.get("/auth/me").json()["home_hidden_sections"] == []
    hidden = ["collections", "library:3"]
    saved = reader.patch("/me", json={"home_hidden_sections": hidden})
    assert saved.status_code == 200 and saved.json()["home_hidden_sections"] == hidden
    assert reader.patch("/me", json={"home_hidden_sections": None}).json()["home_hidden_sections"] == hidden
    assert reader.get("/auth/me").json()["home_hidden_sections"] == hidden
    for invalid in (["portada"], ["library:"], ["library:3a"], ["reading"] * 201, "reading"):
        assert reader.patch("/me", json={"home_hidden_sections": invalid}).status_code == 422
    assert reader.patch("/me", json={"home_hidden_sections": []}).json()["home_hidden_sections"] == []


def test_email_must_be_unique(reader):
    create_user("otra", email="compartido@example.com")
    assert reader.patch("/me", json={"email": "COMPARTIDO@example.com"}).status_code == 409


def test_profile_photos_are_normalized_served_and_removed(reader, client, monkeypatch):
    from io import BytesIO

    from PIL import Image

    from app.routers import me as me_router
    from app.services import covers

    url = "/me/avatar"
    # Stored sideways like a phone photo: red left half, blue right half, EXIF says turn it clockwise.
    sideways = Image.new("RGB", (300, 200), (0, 0, 255))
    sideways.paste((255, 0, 0), (0, 0, 150, 200))
    exif = Image.Exif()
    exif[0x0112] = 6
    exif[0x010F] = "Cámara de prueba"
    buffer = BytesIO()
    sideways.save(buffer, "JPEG", exif=exif)
    jpeg = {"content": buffer.getvalue(), "headers": {"Content-Type": "image/jpeg"}}

    assert client.put(url, **jpeg).status_code == 401
    assert reader.put(url, content=b"<svg/>", headers={"Content-Type": "image/svg+xml"}).status_code == 415
    assert reader.put(url, content=b"no es una imagen", headers={"Content-Type": "image/png"}).status_code == 422
    saved = reader.put(url, **jpeg)
    assert saved.status_code == 200
    me = saved.json()
    assert me["avatar_version"] and reader.get("/auth/me").json()["avatar_version"] == me["avatar_version"]

    photo = reader.get(f"/users/{me['id']}/avatar", params={"v": me["avatar_version"]})
    assert photo.status_code == 200 and photo.headers["content-type"] == "image/webp"
    assert photo.headers["cache-control"] == "private, max-age=31536000, immutable"
    with Image.open(BytesIO(photo.content)) as image:
        assert (image.format, image.size) == ("WEBP", (512, 512))
        assert not image.getexif() and "exif" not in image.info
        upright = image.convert("RGB")
    top, bottom = upright.getpixel((128, 64)), upright.getpixel((128, 448))
    assert top[0] > 200 > top[2] and bottom[2] > 200 > bottom[0]
    stale = reader.get(f"/users/{me['id']}/avatar", params={"v": "anterior"})
    assert stale.status_code == 200 and stale.headers["cache-control"] == "private, no-cache"

    png = {"content": factories.image_bytes(fmt="PNG"), "headers": {"Content-Type": "image/png"}}
    replaced = reader.put(url, **png).json()
    assert replaced["avatar_version"] not in (None, me["avatar_version"])
    monkeypatch.setattr(covers, "AVATAR_MAX_PIXELS", 100)
    assert reader.put(url, **jpeg).status_code == 422
    monkeypatch.setattr(me_router, "MAX_AVATAR_BYTES", 10)
    assert reader.put(url, **jpeg).status_code == 413
    assert reader.get("/auth/me").json()["avatar_version"] == replaced["avatar_version"]

    removed = reader.delete(url)
    assert removed.status_code == 200 and removed.json()["avatar_version"] is None
    assert reader.get(f"/users/{me['id']}/avatar").status_code == 404
    assert reader.delete(url).status_code == 200


def test_profile_photos_follow_directory_visibility(reader, admin, client, db):
    from sqlalchemy import func, select

    from app.models import UserAvatar

    target = create_user("fotos")
    owner = login("fotos")
    png = {"content": factories.image_bytes(fmt="PNG"), "headers": {"Content-Type": "image/png"}}
    version = owner.put("/me/avatar", **png).json()["avatar_version"]
    assert reader.get("/users", params={"q": "fotos"}).json()["items"][0]["avatar_version"] == version
    assert reader.get(f"/users/{target.id}").json()["avatar_version"] == version
    shelf = reader.post("/shelves", json={"name": "Para Fotos", "shared_user_ids": [target.id]}).json()
    assert shelf["shared_with"][0]["avatar_version"] == version
    assert reader.get(f"/users/{target.id}/avatar").status_code == 200
    assert reader.get("/users/999999/avatar").status_code == 404
    assert client.get(f"/users/{target.id}/avatar").status_code == 401
    create_user("temporal", must_change=True)
    assert login("temporal").get(f"/users/{target.id}/avatar").status_code == 403

    assert admin.patch(f"/admin/users/{target.id}", json={"is_active": False}).status_code == 200
    assert reader.get(f"/users/{target.id}/avatar").status_code == 404
    assert admin.get(f"/users/{target.id}/avatar").status_code == 200
    listed = next(user for user in admin.get("/admin/users").json() if user["id"] == target.id)
    assert listed["avatar_version"] == version
    assert admin.delete(f"/admin/users/{target.id}").status_code == 204
    assert db.scalar(select(func.count()).select_from(UserAvatar)) == 0


def test_admin_manages_users(admin):
    created = admin.post(
        "/admin/users",
        json={"username": "Maria.G", "display_name": "María", "password": "temporal-123", "email": "maria@example.com"},
    )
    assert created.status_code == 201
    user = created.json()
    assert user["username"] == "maria.g"
    assert user["must_change_password"] is True
    assert admin.post(
        "/admin/users", json={"username": "maria.g", "display_name": "Otra", "password": "temporal-123"}
    ).status_code == 409

    updated = admin.patch(f"/admin/users/{user['id']}", json={"can_download": False, "display_name": "María G."})
    assert updated.json()["can_download"] is False

    reset = admin.post(f"/admin/users/{user['id']}/password", json={"new_password": "restablecida-1"})
    assert reset.status_code == 200
    member = login("maria.g", "restablecida-1")
    assert member.get("/auth/me").json()["must_change_password"] is True

    listed = admin.get("/admin/users").json()
    assert {item["username"] for item in listed} == {"admin", "maria.g"}
    assert admin.delete(f"/admin/users/{user['id']}").status_code == 204


def test_deactivating_a_user_ends_their_sessions(admin):
    create_user("lector")
    reader = login("lector")
    user_id = next(item["id"] for item in admin.get("/admin/users").json() if item["username"] == "lector")
    admin.patch(f"/admin/users/{user_id}", json={"is_active": False})
    assert reader.get("/auth/me").status_code == 401


def test_the_last_admin_is_protected(admin):
    me = admin.get("/auth/me").json()
    assert admin.delete(f"/admin/users/{me['id']}").status_code == 400
    assert admin.patch(f"/admin/users/{me['id']}", json={"is_admin": False}).status_code == 400
    assert admin.patch(f"/admin/users/{me['id']}", json={"is_active": False}).status_code == 400


def test_admin_routes_are_forbidden_for_readers(reader):
    assert reader.get("/admin/users").status_code == 403
    assert reader.post(
        "/admin/users", json={"username": "x1", "display_name": "X", "password": PASSWORD}
    ).status_code == 403
    assert reader.get("/admin/stats").status_code == 403


def test_user_directory_search_pagination_and_privacy(reader):
    create_user("maria", display_name="María Lectora", email="privado@example.com")
    create_user("ana", display_name="Ana", bio="Privado")
    create_user("inactiva", is_active=False)
    response = reader.get("/users", params={"q": "  MARIA  "})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    person = body["items"][0]
    assert person["username"] == "maria" and person["is_following"] is False
    assert set(person) == {
        "id", "username", "display_name", "avatar_color", "avatar_version", "is_following", "follow_status",
        "follower_status", "activity_sharing", "follower_sharing",
    }
    assert person["follow_status"] == person["follower_status"] == "none"
    assert person["activity_sharing"] is person["follower_sharing"] is None
    assert reader.get("/users", params={"q": "lectora"}).json()["total"] == 1
    assert reader.get("/users", params={"q": "%"}).json()["total"] == 0
    assert reader.get("/users", params={"q": "privado@example.com"}).json()["total"] == 0
    first = reader.get("/users", params={"size": 1}).json()
    second = reader.get("/users", params={"size": 1, "page": 2}).json()
    assert (first["total"], first["pages"]) == (2, 2)
    assert first["items"][0]["username"] == "ana"
    assert second["items"][0]["username"] == "maria"
    assert reader.get("/users", params={"size": 101}).status_code == 422
    assert reader.get("/users", params={"page": 0}).status_code == 422
    assert reader.get("/users", params={"q": "x" * 121}).status_code == 422


def test_following_is_idempotent_personal_and_does_not_grant_shelf_access(reader):
    target = create_user("amistad")
    friend = login("amistad")
    shelf = friend.post("/shelves", json={"name": "Privada"}).json()
    for _ in range(2):
        assert reader.put(f"/users/{target.id}/follow").status_code == 204
    assert reader.get("/users", params={"following": True}).json()["total"] == 0
    pending = reader.get("/users", params={"q": "amistad"}).json()["items"][0]
    assert pending["follow_status"] == "pending" and pending["is_following"] is False
    reader_id = reader.get("/auth/me").json()["id"]
    requests = friend.get("/users", params={"requests": True}).json()
    assert [person["id"] for person in requests["items"]] == [reader_id]
    assert reader.put(f"/users/{target.id}/follow/accept").status_code == 404
    for _ in range(2):
        assert friend.put(f"/users/{reader_id}/follow/accept").status_code == 204
    followed = reader.get("/users", params={"following": True}).json()
    assert followed["total"] == 1 and followed["items"][0]["is_following"] is True
    assert friend.get("/users", params={"following": True}).json()["total"] == 0
    assert reader.get(f"/shelves/{shelf['id']}").status_code == 404
    assert friend.patch(f"/shelves/{shelf['id']}", json={"shared_user_ids": [reader_id]}).status_code == 200
    for _ in range(2):
        assert reader.delete(f"/users/{target.id}/follow").status_code == 204
    assert reader.get("/users", params={"following": True}).json()["total"] == 0
    assert reader.get(f"/shelves/{shelf['id']}").status_code == 200


def test_follow_requests_can_be_cancelled_rejected_and_revoked_only_by_the_parties(reader, admin):
    target = create_user("amistad")
    friend = login("amistad")
    reader_id = reader.get("/auth/me").json()["id"]
    assert reader.put(f"/users/{target.id}/follow").status_code == 204
    assert admin.get("/users", params={"requests": True}).json()["total"] == 0
    assert admin.put(f"/users/{reader_id}/follow/accept").status_code == 404
    assert reader.get(f"/users/{target.id}").json()["follow_status"] == "pending"
    assert reader.delete(f"/users/{target.id}/follow").status_code == 204
    assert friend.get("/users", params={"requests": True}).json()["total"] == 0
    assert friend.put(f"/users/{reader_id}/follow/accept").status_code == 404

    reader.put(f"/users/{target.id}/follow")
    assert friend.delete(f"/users/{reader_id}/follower").status_code == 204
    assert reader.get(f"/users/{target.id}").json()["follow_status"] == "none"
    reader.put(f"/users/{target.id}/follow")
    assert friend.put(f"/users/{reader_id}/follow/accept").status_code == 204
    assert friend.get("/users", params={"requests": True}).json()["total"] == 0
    followers = friend.get("/users", params={"followers": True}).json()
    assert [person["id"] for person in followers["items"]] == [reader_id]
    assert followers["items"][0]["follower_status"] == "accepted"
    assert friend.delete(f"/users/{reader_id}/follower").status_code == 204
    assert reader.get("/users", params={"following": True}).json()["total"] == 0
    reader.put(f"/users/{target.id}/follow")
    assert reader.get(f"/users/{target.id}").json()["follow_status"] == "pending"
    assert reader.get("/users", params={"following": True, "requests": True}).status_code == 400


def test_following_rejects_self_missing_disabled_and_unauthenticated_users(reader, client):
    reader_id = reader.get("/auth/me").json()["id"]
    disabled = create_user("desactivada", is_active=False)
    assert reader.put(f"/users/{reader_id}/follow").status_code == 400
    assert reader.put("/users/999999/follow").status_code == 404
    assert reader.put(f"/users/{disabled.id}/follow").status_code == 404
    assert client.get("/users").status_code == 401
    assert client.put(f"/users/{reader_id}/follow").status_code == 401
    create_user("temporal", must_change=True)
    temporary = login("temporal")
    assert temporary.get("/users").status_code == 403
    assert temporary.put(f"/users/{reader_id}/follow").status_code == 403


def test_deleting_users_cascades_follows_and_shelf_shares(admin, reader, db):
    from sqlalchemy import func, select

    from app.models import shelf_shares, user_follows

    target = create_user("eliminar")
    target_client = login("eliminar")
    reader_id = reader.get("/auth/me").json()["id"]
    reader.put(f"/users/{target.id}/follow")
    target_client.put(f"/users/{reader_id}/follow")
    shelf = reader.post("/shelves", json={"name": "Compartida", "shared_user_ids": [target.id]}).json()
    assert admin.delete(f"/admin/users/{target.id}").status_code == 204
    assert db.scalar(select(func.count()).select_from(user_follows)) == 0
    assert db.scalar(select(func.count()).select_from(shelf_shares)) == 0
    assert reader.get(f"/shelves/{shelf['id']}").json()["visibility"] == "private"


def test_reading_activity_requires_consent_and_excludes_private_state(scanned, reader, admin, db):
    from datetime import timedelta

    from app.models import UserBookState, utcnow

    target = create_user("amistad")
    friend = login("amistad")
    reader_id = reader.get("/auth/me").json()["id"]
    books = reader.get("/books").json()["items"]
    reading_id, recent_id, older_id, undated_id = [book["id"] for book in books[:4]]
    db.add_all([
        UserBookState(user_id=target.id, book_id=reading_id, status="reading", is_favorite=True,
                      reading_page=7, reading_total=10, bookmarks=[3, 5], reading_mode="oriental"),
        UserBookState(user_id=target.id, book_id=recent_id, status="read", read_at=utcnow() - timedelta(days=2)),
        UserBookState(user_id=target.id, book_id=older_id, status="read", read_at=utcnow() - timedelta(days=400)),
        UserBookState(user_id=target.id, book_id=undated_id, status="read", read_at=None),
    ])
    db.commit()
    activity_url = f"/users/{target.id}/activity"
    assert reader.get(activity_url).status_code == 404
    assert admin.get(activity_url).status_code == 404
    reader.put(f"/users/{target.id}/follow")
    assert reader.get(activity_url).status_code == 404
    assert friend.put(f"/users/{reader_id}/follow/accept").status_code == 204

    assert friend.get(f"/users/{reader_id}/activity").status_code == 404
    response = reader.get(activity_url)
    assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
    reading = response.json()
    assert reading["total"] == 1 and reading["items"][0]["id"] == reading_id
    assert reading["items"][0]["activity_at"].endswith("Z")
    state = reading["items"][0]["state"]
    assert state["status"] == "unread" and state["is_favorite"] is False
    assert state["bookmarks"] == [] and state["reading_page"] is None and state["reading_mode"] is None
    for page, book_id in enumerate((recent_id, older_id, undated_id), start=1):
        finished = reader.get(activity_url, params={"status": "read", "size": 1, "page": page})
        assert finished.status_code == 200
        body = finished.json()
        assert body["total"] == body["pages"] == 3
        assert [book["id"] for book in body["items"]] == [book_id]
        assert (body["items"][0]["activity_at"] is None) is (book_id == undated_id)
    assert reader.get(activity_url, params={"status": "unread"}).status_code == 422
    assert reader.get(activity_url, params={"page": 0}).status_code == 422

    assert friend.delete(f"/users/{reader_id}/follower").status_code == 204
    assert reader.get(activity_url).status_code == 404
    reader.put(f"/users/{target.id}/follow")
    assert reader.get(activity_url).status_code == 404
    friend.put(f"/users/{reader_id}/follow/accept")
    reader.delete(f"/users/{target.id}/follow")
    assert reader.get(activity_url, params={"status": "read"}).status_code == 404


def test_reading_activity_respects_both_users_library_permissions_and_disabled_accounts(scanned, reader, admin, db):
    from sqlalchemy import select

    from app.models import Book, Library, User, UserBookState

    target = create_user("amistad")
    friend = login("amistad")
    reader_id = reader.get("/auth/me").json()["id"]
    books = list(db.scalars(select(Book)))
    db.add_all(UserBookState(user_id=target.id, book_id=book.id, status="reading") for book in books)
    db.commit()
    reader.put(f"/users/{target.id}/follow")
    friend.put(f"/users/{reader_id}/follow/accept")
    library = db.scalar(select(Library).where(Library.folder == "Libros"))
    viewer = db.get(User, reader_id)
    viewer.restrict_libraries = True
    viewer.allowed_libraries = [library]
    db.commit()
    activity_url = f"/users/{target.id}/activity"
    result = reader.get(activity_url).json()
    assert result["total"] > 0
    assert all(book["library"]["id"] == library.id for book in result["items"])

    subject = db.get(User, target.id)
    subject.restrict_libraries = True
    subject.allowed_libraries = []
    db.commit()
    assert reader.get(activity_url).json()["total"] == 0
    subject.restrict_libraries = False
    db.commit()
    assert admin.patch(f"/admin/users/{target.id}", json={"is_active": False}).status_code == 200
    assert reader.get(activity_url).status_code == 404
    assert reader.get(f"/users/{target.id}").status_code == 404
    assert reader.get("/users", params={"following": True}).json()["total"] == 0


def test_follower_sharing_is_independent_per_person_and_reading_status(scanned, reader, admin, db):
    from app.models import UserBookState

    target = create_user("amistad")
    friend = login("amistad")
    other = create_user("otra")
    other_reader = login("otra")
    reader_id = reader.get("/auth/me").json()["id"]
    reading_id, read_id = [book["id"] for book in reader.get("/books").json()["items"][:2]]
    db.add_all([
        UserBookState(user_id=target.id, book_id=reading_id, status="reading"),
        UserBookState(user_id=target.id, book_id=read_id, status="read"),
    ])
    db.commit()
    reader.put(f"/users/{target.id}/follow")
    other_reader.put(f"/users/{target.id}/follow")
    friend.put(f"/users/{reader_id}/follow/accept")
    friend.put(f"/users/{other.id}/follow/accept")

    sharing_url = f"/users/{reader_id}/follower/sharing"
    activity_url = f"/users/{target.id}/activity"
    settings = {"share_reading": False, "share_read": True}
    saved = friend.patch(sharing_url, json=settings)
    assert saved.status_code == 200 and saved.json() == settings
    assert admin.patch(sharing_url, json=settings).status_code == 404
    assert reader.patch(f"/users/{target.id}/follower/sharing", json=settings).status_code == 404
    hidden = reader.get(activity_url)
    assert hidden.status_code == 404 and hidden.headers["cache-control"] == "private, no-store"
    assert reader.get(activity_url, params={"status": "read"}).json()["total"] == 1
    assert reader.get(f"/users/{target.id}/stats").status_code == 200
    assert other_reader.get(activity_url).json()["total"] == 1
    assert friend.get(activity_url).json()["total"] == 1
    profile = reader.get(f"/users/{target.id}").json()
    assert profile["activity_sharing"] == settings
    assert profile["follower_sharing"] is None
    followers = friend.get("/users", params={"followers": True}).json()["items"]
    assert next(person for person in followers if person["id"] == reader_id)["follower_sharing"] == settings

    settings = {"share_reading": True, "share_read": False}
    assert friend.patch(sharing_url, json=settings).json() == settings
    assert reader.get(activity_url).json()["total"] == 1
    assert reader.get(activity_url, params={"status": "read"}).status_code == 404
    hidden_stats = reader.get(f"/users/{target.id}/stats")
    assert hidden_stats.status_code == 404 and hidden_stats.headers["cache-control"] == "private, no-store"
    assert other_reader.get(activity_url, params={"status": "read"}).json()["total"] == 1
    assert friend.get(activity_url, params={"status": "read"}).json()["total"] == 1
    friend.put(f"/users/{reader_id}/follow/accept")
    assert reader.get(f"/users/{target.id}").json()["activity_sharing"] == settings

    friend.delete(f"/users/{reader_id}/follower")
    assert friend.patch(sharing_url, json=settings).status_code == 404
    assert reader.get(f"/users/{target.id}").json()["activity_sharing"] is None


def test_sharing_can_be_chosen_before_acceptance_and_updated_independently(reader):
    target = create_user("amistad")
    friend = login("amistad")
    reader_id = reader.get("/auth/me").json()["id"]
    reader.put(f"/users/{target.id}/follow")
    sharing_url = f"/users/{reader_id}/follower/sharing"
    assert friend.patch(sharing_url, json={"share_reading": False}).json() == {
        "share_reading": False, "share_read": True,
    }
    assert friend.patch(sharing_url, json={"share_read": False}).json() == {
        "share_reading": False, "share_read": False,
    }
    assert reader.get(f"/users/{target.id}").json()["activity_sharing"] is None
    friend.put(f"/users/{reader_id}/follow/accept")
    assert reader.get(f"/users/{target.id}").json()["activity_sharing"] == {
        "share_reading": False, "share_read": False,
    }
    assert reader.get(f"/users/{target.id}/activity").status_code == 404
    assert reader.get(f"/users/{target.id}/activity", params={"status": "read"}).status_code == 404
    assert friend.patch(sharing_url, json={"share_read": "invalid"}).status_code == 422


def test_reading_stats_require_consent_and_respect_both_library_permissions(scanned, reader, admin, db):
    from sqlalchemy import select

    from app.models import Book, Library, User, UserBookState

    target = create_user("amistad")
    friend = login("amistad")
    reader_id = reader.get("/auth/me").json()["id"]
    books = list(db.scalars(select(Book).join(Library).where(Library.kind == "books").order_by(Book.id)))
    comics = list(db.scalars(select(Book).join(Library).where(Library.kind == "comics").order_by(Book.id)))
    for book, pages, reading_status in (
        (books[0], 100, "read"), (books[1], None, "read"), (books[2], 200, "read"),
        (books[3], 500, "reading"), (comics[0], 21, "read"), (comics[1], 0, "read"),
        (comics[2], 300, "unread"),
    ):
        book.page_count = pages
        db.add(UserBookState(user_id=target.id, book_id=book.id, status=reading_status, reading_total=9999))
    books[2].missing = True
    db.commit()
    stats_url = f"/users/{target.id}/stats"
    denied = reader.get(stats_url)
    assert denied.status_code == 404 and denied.headers["cache-control"] == "private, no-store"
    assert admin.get(stats_url).status_code == 404
    reader.put(f"/users/{target.id}/follow")
    assert reader.get(stats_url).status_code == 404
    friend.put(f"/users/{reader_id}/follow/accept")
    response = reader.get(stats_url)
    assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
    assert response.json() == {
        "books_read": 2, "comics_read": 2, "estimated_reading_minutes": 211, "unestimated_count": 2,
    }
    assert friend.get(stats_url).json() == response.json()

    viewer = db.get(User, reader_id)
    viewer.restrict_libraries = True
    viewer.allowed_libraries = [books[0].library]
    db.commit()
    assert reader.get(stats_url).json() == {
        "books_read": 2, "comics_read": 0, "estimated_reading_minutes": 200, "unestimated_count": 1,
    }
    subject = db.get(User, target.id)
    subject.restrict_libraries = True
    subject.allowed_libraries = [comics[0].library]
    db.commit()
    assert reader.get(stats_url).json() == {
        "books_read": 0, "comics_read": 0, "estimated_reading_minutes": 0, "unestimated_count": 0,
    }
    viewer.restrict_libraries = False
    db.commit()
    assert reader.get(stats_url).json() == {
        "books_read": 0, "comics_read": 2, "estimated_reading_minutes": 11, "unestimated_count": 1,
    }
    comics[0].library.is_visible = False
    db.commit()
    assert reader.get(stats_url).json()["comics_read"] == 0
    assert admin.patch(f"/admin/users/{target.id}", json={"is_active": False}).status_code == 200
    assert reader.get(stats_url).status_code == 404


def test_reading_stats_do_not_invent_duration_without_page_counts(scanned, reader, db):
    from sqlalchemy import select

    from app.models import Book, UserBookState

    reader_id = reader.get("/auth/me").json()["id"]
    stats_url = f"/users/{reader_id}/stats"
    assert reader.get(stats_url).json() == {
        "books_read": 0, "comics_read": 0, "estimated_reading_minutes": 0, "unestimated_count": 0,
    }
    book = db.scalar(select(Book).where(Book.format == "epub"))
    book.page_count = None
    db.add(UserBookState(user_id=reader_id, book_id=book.id, status="read", reading_total=200))
    db.commit()
    assert reader.get(stats_url).json() == {
        "books_read": 1, "comics_read": 0, "estimated_reading_minutes": None, "unestimated_count": 1,
    }


def test_follow_privacy_migration_preserves_accepted_and_pending_follows(tmp_path, monkeypatch):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import MetaData, Table, select, text, update

    from app import db as database
    from app.models import user_follows, utcnow

    engine = database.create_db_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    monkeypatch.setattr(database, "engine", engine)
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    command.upgrade(config, "0018_library_sources")
    moment = utcnow()
    metadata = MetaData()
    with engine.begin() as connection:
        users = Table("users", metadata, autoload_with=connection)
        follows = Table("user_follows", metadata, autoload_with=connection)
        for user_id in (1, 2, 3):
            connection.execute(users.insert().values(
                id=user_id, username=f"reader{user_id}", display_name=f"Reader {user_id}",
                password_hash="test-only", created_at=moment, updated_at=moment,
            ))
        connection.execute(follows.insert(), [
            {"follower_id": 1, "followed_id": 3, "created_at": moment, "accepted_at": moment},
            {"follower_id": 2, "followed_id": 3, "created_at": moment, "accepted_at": None},
        ])
        original = list(connection.execute(select(follows).order_by(follows.c.follower_id)).mappings())
    command.upgrade(config, "head")
    with engine.begin() as connection:
        migrated = list(connection.execute(select(user_follows).order_by(user_follows.c.follower_id)).mappings())
        assert [{key: row[key] for key in original[0]} for row in migrated] == original
        assert all(row["share_reading"] and row["share_read"] for row in migrated)
        connection.execute(update(user_follows).where(user_follows.c.follower_id == 1).values(share_read=False))
    command.upgrade(config, "head")
    with engine.connect() as connection:
        assert connection.execute(select(user_follows.c.share_read).where(user_follows.c.follower_id == 1)).scalar() is False
        assert connection.execute(select(user_follows.c.accepted_at).where(user_follows.c.follower_id == 2)).scalar() is None
        assert connection.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
    command.downgrade(config, "0018_library_sources")
    with engine.connect() as connection:
        assert list(connection.execute(select(follows).order_by(follows.c.follower_id)).mappings()) == original
    engine.dispose()


def test_profile_photo_and_reader_migrations_preserve_users_and_their_relations(tmp_path, monkeypatch):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import MetaData, Table, func, inspect, select, text

    from app import db as database
    from app.models import utcnow

    engine = database.create_db_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    monkeypatch.setattr(database, "engine", engine)
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    command.upgrade(config, "0019_follow_privacy")
    moment = utcnow()
    with engine.begin() as connection:
        users = Table("users", MetaData(), autoload_with=connection)
        follows = Table("user_follows", MetaData(), autoload_with=connection)
        for user_id in (1, 2):
            connection.execute(users.insert().values(
                id=user_id, username=f"reader{user_id}", display_name=f"Reader {user_id}", avatar_color="teal",
                password_hash="test-only", created_at=moment, updated_at=moment,
            ))
        connection.execute(follows.insert().values(follower_id=1, followed_id=2, created_at=moment, accepted_at=moment))
        original = list(connection.execute(select(users).order_by(users.c.id)).mappings())
    command.upgrade(config, "head")
    with engine.begin() as connection:
        migrated = Table("users", MetaData(), autoload_with=connection)
        rows = list(connection.execute(select(migrated).order_by(migrated.c.id)).mappings())
        assert [{key: row[key] for key in original[0]} for row in rows] == original
        assert [row["avatar_version"] for row in rows] == [None, None]
        defaults = {
            "reader_margins": 20, "reader_line_height": 1.72,
            "reader_font_family": "newsreader", "reader_letter_spacing": 0,
            "reader_brightness": 1, "reader_bold": False,
            "reader_word_spacing": 0, "reader_paragraph_spacing": 0,
            "reader_columns": 0, "reader_justify": True,
            "reader_customization": True, "reader_tap_to_turn": False,
        }
        assert all({key: row[key] for key in defaults} == defaults for row in rows)
        avatars = Table("user_avatars", MetaData(), autoload_with=connection)
        connection.execute(avatars.insert().values(user_id=1, data=b"\0", updated_at=moment))
        chosen = {
            "reader_margins": 32, "reader_line_height": 1.9,
            "reader_font_family": "literata", "reader_letter_spacing": 0.04,
            "reader_brightness": 0.8, "reader_bold": True,
            "reader_word_spacing": 0.12, "reader_paragraph_spacing": 1.1,
            "reader_columns": 2, "reader_justify": False,
            "reader_customization": False, "reader_tap_to_turn": True,
        }
        connection.execute(migrated.update().where(migrated.c.id == 1).values(
            avatar_version="0123456789abcdef", **chosen,
        ))
    command.upgrade(config, "head")
    with engine.connect() as connection:
        saved = connection.execute(select(migrated).where(migrated.c.id == 1)).mappings().one()
        assert {key: saved[key] for key in chosen} == chosen
    command.downgrade(config, "0020_user_avatars")
    with engine.connect() as connection:
        assert not set(defaults) & {column["name"] for column in inspect(connection).get_columns("users")}
        assert connection.execute(select(avatars.c.data)).scalar() == b"\0"
        assert connection.execute(select(func.count()).select_from(follows)).scalar() == 1
    command.upgrade(config, "head")
    with engine.connect() as connection:
        restored = connection.execute(select(migrated).where(migrated.c.id == 1)).mappings().one()
        assert {key: restored[key] for key in defaults} == defaults
        assert restored["avatar_version"] == "0123456789abcdef"
    command.downgrade(config, "0019_follow_privacy")
    with engine.connect() as connection:
        assert list(connection.execute(select(users).order_by(users.c.id)).mappings()) == original
        assert "user_avatars" not in inspect(connection).get_table_names()
        assert connection.execute(select(func.count()).select_from(follows)).scalar() == 1
        assert connection.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
    engine.dispose()
