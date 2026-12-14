import io
import logging
import zipfile

import pytest
from sqlalchemy import event, select

from app.main import KoboTokenLogFilter, app
from app.models import Book, KoboDevice, KoboDeviceBook, Shelf, UserBookState
from app.services import kobo
from tests.conftest import create_user, login


def test_kobo_bearer_url_is_redacted_from_access_logs():
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "GET", "/api/kobo/secreto-kobo/v1/library/sync", "1.1", 200),
        None,
    )
    assert KoboTokenLogFilter().filter(record)
    assert "secreto-kobo" not in record.getMessage()
    assert "/api/kobo/[redactado]/v1/library/sync" in record.getMessage()


def test_kobo_devices_are_scoped_and_the_token_is_only_shown_when_created(reader, db):
    created = reader.post("/me/kobo/devices", json={"name": "Kobo de Lucía"})
    assert created.status_code == 201
    device = created.json()
    assert device["name"] == "Kobo de Lucía"
    assert device["sync_url"].endswith(f"/api/kobo/{device['token']}")

    stored = db.scalars(select(KoboDevice)).one()
    assert stored.token_hash == kobo.token_hash(device["token"])
    assert device["token"] not in stored.token_hash

    listed = reader.get("/me/kobo/devices").json()
    assert listed == [{
        "id": device["id"],
        "name": device["name"],
        "created_at": device["created_at"],
        "last_sync_at": None,
        "shelf_book_count": 0,
        "synced_book_count": 0,
    }]

    create_user("otra")
    other = login("otra")
    assert other.get("/me/kobo/devices").json() == []
    assert other.delete(f"/me/kobo/devices/{device['id']}").status_code == 404
    assert reader.delete(f"/me/kobo/devices/{device['id']}").status_code == 204
    assert reader.get("/me/kobo/devices").json() == []


def test_kobo_shelf_is_private_and_can_be_prepared_before_pairing(reader, client, db):
    assert client.post("/me/kobo/shelf").status_code == 401
    owner_shelf = reader.post("/me/kobo/shelf").json()["id"]
    _pair(reader)
    assert reader.post("/me/kobo/shelf").json()["id"] == owner_shelf
    other_user = create_user("invitada")
    other = login("invitada")
    assert other.get(f"/shelves/{owner_shelf}").status_code == 404
    for sharing in [{"is_public": True}, {"shared_user_ids": [other_user.id]}]:
        assert reader.patch(f"/shelves/{owner_shelf}", json=sharing).status_code == 422
        assert other.post("/shelves", json={"name": "Mis Libros Kobo", **sharing}).status_code == 422
    legacy = Shelf(user_id=other_user.id, name="Mis Libros Kobo", is_public=True)
    db.add(legacy)
    db.commit()
    assert other.post("/me/kobo/shelf").status_code == 409
    assert other.get(f"/shelves/{legacy.id}").json()["visibility"] == "public"
    assert other.patch(f"/shelves/{legacy.id}", json={"name": "Para compartir"}).status_code == 200
    assert other.post("/me/kobo/shelf").json()["id"] not in (owner_shelf, legacy.id)


def test_kobo_pairing_respects_download_permission_and_device_limit(reader, db):
    for number in range(10):
        assert reader.post(
            "/me/kobo/devices", json={"name": f"Kobo {number}"}
        ).status_code == 201
    assert reader.post("/me/kobo/devices", json={"name": "Demasiado"}).status_code == 409

    user = reader.get("/auth/me").json()
    user_id = user["id"]
    db.execute(KoboDevice.__table__.delete().where(KoboDevice.user_id == user_id))
    db.commit()
    from app.models import User

    db.get(User, user_id).can_download = False
    db.commit()
    assert reader.post("/me/kobo/devices", json={"name": "Bloqueado"}).status_code == 403


def _pair(client, name: str = "Kobo Libra Colour") -> tuple[str, str]:
    response = client.post("/me/kobo/devices", json={"name": name})
    assert response.status_code == 201, response.text
    paired = response.json()
    return paired["token"], f"/kobo/{paired['token']}"


def _kobo_shelf(client) -> dict:
    return next(shelf for shelf in client.get("/shelves").json() if shelf["is_owner"] and shelf["name"] == "Mis Libros Kobo")


def _select_epubs(client) -> None:
    shelf_id = _kobo_shelf(client)["id"]
    for book in client.get("/books", params={"format": "epub"}).json()["items"]:
        assert client.post(f"/shelves/{shelf_id}/books", json={"book_id": book["id"]}).status_code == 204


def _entitlements_from_json(events) -> list[dict]:
    return [event["NewEntitlement"] for event in events if "NewEntitlement" in event]


def _entitlements(response) -> list[dict]:
    return _entitlements_from_json(response.json())


def test_kobo_sync_uses_only_the_owners_kobo_shelf(scanned, reader, client):
    shelf = reader.post("/shelves", json={"name": "Mis Libros Kobo"}).json()
    _token, endpoint = _pair(reader)
    sync = f"{endpoint}/v1/library/sync"
    assert client.get(sync).json() == []

    book = reader.get("/books", params={"q": "hobbit"}).json()["items"][0]
    identifier = kobo.entitlement_id(book["id"])
    assert client.get(f"{endpoint}/v1/library/{identifier}/metadata").status_code == 404
    assert client.get(f"{endpoint}/v1/books/{identifier}/file/epub").status_code == 404
    assert client.get(f"{endpoint}/v1/books/{book['id']}/thumbnail/300/450").status_code == 404

    membership = f"/shelves/{shelf['id']}/books"
    assert reader.post(membership, json={"book_id": book['id']}).status_code == 204
    [added] = _entitlements(client.get(sync))
    assert added["BookMetadata"]["Title"] == book["title"]
    assert client.get(sync).json() == []

    create_user("segunda")
    other = login("segunda")
    _token, other_endpoint = _pair(other)
    assert client.get(f"{other_endpoint}/v1/library/sync").json() == []
    assert reader.delete(f"{membership}/{book['id']}").status_code == 204
    [removed] = client.get(sync).json()
    assert removed["ChangedEntitlement"]["BookEntitlement"] == {
        "Id": added["BookEntitlement"]["Id"], "IsRemoved": True,
    }
    assert client.get(f"{endpoint}/v1/library/{identifier}/metadata").status_code == 404
    assert client.get(f"{endpoint}/v1/books/{identifier}/file/epub").status_code == 404
    assert reader.get(f"/books/{book['id']}").status_code == 200


@pytest.mark.parametrize("comic_format", ["cbz", "cbr"])
def test_kobo_syncs_selected_comics_and_reading_progress(scanned, reader, client, comic_format):
    shelf = _kobo_shelf(reader) if any(
        item["name"] == "Mis Libros Kobo" and item["is_owner"]
        for item in reader.get("/shelves").json()
    ) else reader.post("/me/kobo/shelf").json()
    comic = reader.get("/books", params={"format": comic_format}).json()["items"][0]
    assert reader.post(
        f"/shelves/{shelf['id']}/books", json={"book_id": comic["id"]},
    ).status_code == 204
    _token, endpoint = _pair(reader)

    [added] = _entitlements(client.get(f"{endpoint}/v1/library/sync"))
    assert added["BookMetadata"]["Title"] == comic["title"]
    download_item = added["BookMetadata"]["DownloadUrls"][0]
    assert download_item["Format"] == "EPUB3"
    assert download_item["Url"].endswith(f"/v1/books/{added['BookEntitlement']['Id']}/file/epub")
    download = client.get(download_item["Url"])
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/epub+zip"
    comic_detail = reader.get(f"/books/{comic['id']}").json()
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        assert archive.read("mimetype") == b"application/epub+zip"
        pages = [name for name in archive.namelist() if name.startswith("EPUB/Text/page_")]
        assert len(pages) == comic_detail["page_count"]
        package = archive.read("EPUB/content.opf").decode()
        assert "rendition:layout-pre-paginated" in package
        assert "calibre:series" in package

    entitlement = added["BookEntitlement"]["Id"]
    result = client.put(
        f"{endpoint}/v1/library/{entitlement}/state",
        json={
            "ReadingStates": [{
                "EntitlementId": entitlement,
                "CurrentBookmark": {
                    "ProgressPercent": 0,
                    "ContentSourceProgressPercent": 100,
                    "Location": {
                        "Source": "page_002.jpg",
                        "Type": "KoboImage",
                        "Value": "page_002.jpg",
                    },
                },
                "StatusInfo": {"Status": "Reading"},
            }],
        },
    ).json()
    assert result["UpdateResults"][0]["EntitlementId"] == entitlement
    state = reader.get(f"/books/{comic['id']}").json()["state"]
    assert state["status"] == "reading"
    assert state["reading_page"] == 2

    assert reader.put(
        f"/books/{comic['id']}/state",
        json={"status": "reading", "reading_page": 3, "reading_total": state["reading_total"]},
    ).status_code == 200
    [outbound] = client.get(f"{endpoint}/v1/library/sync").json()
    outbound_state = outbound["ChangedReadingState"]["ReadingState"]
    assert outbound_state["StatusInfo"]["Status"] == "Reading"
    assert outbound_state["CurrentBookmark"]["Location"]["Source"] == "Text/page_0003.xhtml"

    assert reader.put(f"/books/{comic['id']}/state", json={"status": "read"}).status_code == 200
    [finished] = client.get(f"{endpoint}/v1/library/sync").json()
    finished_state = finished["ChangedReadingState"]["ReadingState"]
    assert finished_state["StatusInfo"]["Status"] == "Finished"
    assert finished_state["CurrentBookmark"]["ProgressPercent"] == 100
    assert finished_state["CurrentBookmark"]["Location"]["Source"] == (
        f"Text/page_{state['reading_total']:04d}.xhtml"
    )


def test_existing_device_without_state_does_not_publish_an_inventory_reset(scanned, reader, client, db):
    token, endpoint = _pair(reader)
    _select_epubs(reader)
    first = client.get(f"{endpoint}/v1/library/sync").json()
    assert len(_entitlements_from_json(first)) == 3
    assert all("ReadingState" not in item for item in _entitlements_from_json(first))
    device_id = db.scalar(select(KoboDevice.id).where(KoboDevice.token_hash == kobo.token_hash(token)))
    db.execute(
        kobo.KoboDeviceBook.__table__.update()
        .where(kobo.KoboDeviceBook.device_id == device_id)
        .values(state_revision=None)
    )
    db.commit()

    assert client.get(f"{endpoint}/v1/library/sync").json() == []
    assert client.get(f"{endpoint}/v1/library/sync").json() == []


def test_kobo_reannounces_books_from_previous_protocol_version(scanned, reader, client, db):
    token, endpoint = _pair(reader)
    _select_epubs(reader)
    assert len(_entitlements(client.get(f"{endpoint}/v1/library/sync"))) == 3
    device_id = db.scalar(select(KoboDevice.id).where(KoboDevice.token_hash == kobo.token_hash(token)))
    db.execute(
        kobo.KoboDeviceBook.__table__.update()
        .where(kobo.KoboDeviceBook.device_id == device_id)
        .values(revision="kobo2:" + "0" * 58)
    )
    db.commit()

    replayed = _entitlements(client.get(f"{endpoint}/v1/library/sync"))

    assert len(replayed) == 3
    assert all(item["BookEntitlement"]["OriginCategory"] == "Imported" for item in replayed)


def test_existing_device_retires_only_its_legacy_catalog_in_pages(scanned, reader, client, db, monkeypatch):
    token, endpoint = _pair(reader)
    shelf = db.get(Shelf, _kobo_shelf(reader)["id"])
    assert not shelf.is_public and not shelf.recipients
    db.delete(shelf)
    device_id = db.scalar(select(KoboDevice.id).where(KoboDevice.token_hash == kobo.token_hash(token)))
    books = reader.get("/books", params={"format": "epub"}).json()["items"]
    for book in books:
        db.add(KoboDeviceBook(device_id=device_id, book_id=book['id'], revision="legacy"))
    db.commit()
    book_url = f"/books/{books[0]['id']}"
    reader.put(f"{book_url}/state", json={"status": "reading", "reading_page": 3, "reading_total": 8})
    monkeypatch.setattr(kobo, "KOBO_SYNC_PAGE_SIZE", 2)
    materialized = []

    def record_load(book, _context):
        materialized.append(book.id)

    event.listen(Book, "load", record_load)
    try:
        first = client.get(f"{endpoint}/v1/library/sync")
    finally:
        event.remove(Book, "load", record_load)
    assert not materialized
    assert first.headers["x-kobo-sync"] == "continue" and len(first.json()) == 2
    final = client.get(f"{endpoint}/v1/library/sync")
    assert "x-kobo-sync" not in final.headers and len(final.json()) == 1
    removed = [item["ChangedEntitlement"]["BookEntitlement"] for item in first.json() + final.json()]
    assert all(item["IsRemoved"] for item in removed)
    assert {item["Id"] for item in removed} == {kobo.entitlement_id(book['id']) for book in books}
    assert _kobo_shelf(reader)["book_count"] == 0
    assert reader.get(book_url).json()["state"]["reading_page"] == 3


def test_initialization_advertises_only_private_sync_protocol(reader, client):
    _token, endpoint = _pair(reader)
    response = client.get(f"{endpoint}/v1/initialization")
    assert response.status_code == 200 and response.headers["x-kobo-apitoken"] == "e30="
    body = response.json()
    assert set(body) == {"Resources"}
    resources = body["Resources"]

    assert resources["account_page"] == "https://www.kobo.com/account/settings"
    assert resources["dictionary_host"] == "https://ereaderfiles.kobo.com"
    assert resources["oauth_host"] == "https://oauth.kobo.com"
    assert resources["reading_services_host"] == "https://readingservices.kobo.com"
    assert resources["userguide_host"] == "https://ereaderfiles.kobo.com"
    assert resources["api_endpoint"].endswith(endpoint)
    assert resources["device_auth"].endswith(f"{endpoint}/v1/auth/device")
    assert resources["device_refresh"].endswith(f"{endpoint}/v1/auth/device")
    assert resources["library_sync"].endswith(f"{endpoint}/v1/library/sync")
    assert resources["library_metadata"].endswith(f"{endpoint}/v1/library/{{Ids}}/metadata")
    assert resources["reading_state"].endswith(f"{endpoint}/v1/library/{{Ids}}/state")
    assert resources["image_url_template"].endswith(
        f"{endpoint}/v1/books/{{ImageId}}/thumbnail/{{Width}}/{{Height}}"
    )

    assert resources["autocomplete"] == "https://storeapi.kobo.com/v1/products/autocomplete"
    assert resources["categories"] == "https://storeapi.kobo.com/v1/categories"
    assert resources["post_analytics_event"] == "https://storeapi.kobo.com/v1/analytics/event"
    assert resources["store_home"] == "https://www.kobo.com/{region}/{language}"
    assert resources["user_wishlist"] == "https://storeapi.kobo.com/v1/user/wishlist"
    assert resources["kobo_onestorelibrary_enabled"] == "False"
    assert not {
        "add_entitlement",
        "book_subscription",
        "browse_history",
        "library_items",
        "user_profile",
    } & resources.keys()


def test_kobo_registers_only_sync_protocol_routes():
    paths = {
        path: operations
        for path, operations in app.openapi()["paths"].items()
        if path.startswith("/kobo/{token}")
    }
    assert set(paths) == {
        "/kobo/{token}/v1/initialization",
        "/kobo/{token}/v1/auth/device",
        "/kobo/{token}/v1/library/sync",
        "/kobo/{token}/v1/library/{entitlement}/metadata",
        "/kobo/{token}/v1/library/{entitlement}/state",
        "/kobo/{token}/v1/books/{book_id}/file/epub",
        "/kobo/{token}/v1/books/{image_id}/thumbnail/{dimensions}",
    }
    assert set(paths["/kobo/{token}/v1/library/{entitlement}/state"]) == {
        "get", "put", "post", "patch",
    }
    assert set(paths["/kobo/{token}/v1/books/{book_id}/file/epub"]) == {
        "get", "head",
    }


def test_kobo_store_and_empty_compatibility_routes_are_removed(reader, client):
    _token, endpoint = _pair(reader)
    paths = (
        "/UserStorage/Metadata",
        f"{endpoint}/discover",
        f"{endpoint}/v1/categories",
        f"{endpoint}/v1/products/featured",
        f"{endpoint}/v1/user/loyalty/benefits",
        f"{endpoint}/v1/user/profile",
        f"{endpoint}/v1/user/wishlist",
        f"{endpoint}/v1/analytics/gettests",
        f"{endpoint}/v1/future/store-widget",
        f"{endpoint}/v1/books/1/download",
        f"{endpoint}/download/1/kepub",
    )
    assert all(client.get(path).status_code == 404 for path in paths)
    assert client.post(f"{endpoint}/v1/library", json={}).status_code == 404
    assert client.post(f"{endpoint}/v1/analytics/event", json={}).status_code == 404


def test_kobo_sync_lists_downloads_and_updates_progress_per_account(scanned, reader, client, db):
    token, endpoint = _pair(reader)
    _select_epubs(reader)
    initialized = client.get(f"{endpoint}/v1/initialization")
    assert initialized.status_code == 200
    assert initialized.headers["x-kobo-apitoken"] == "e30="
    assert initialized.json()["Resources"]["library_sync"].endswith(
        f"/api{endpoint}/v1/library/sync"
    )
    assert client.post(f"{endpoint}/v1/auth/device", json={}).json()["TokenType"] == "Bearer"
    assert client.get("/kobo/token-invalido/v1/initialization").status_code == 401

    first = client.get(f"{endpoint}/v1/library/sync")
    assert first.status_code == 200
    assert first.headers["x-kobo-synctoken"]
    entitlements = _entitlements(first)
    assert len(entitlements) == 3
    assert {item["BookMetadata"]["Title"] for item in entitlements} == {
        "El Hobbit",
        "Harry Potter y la cámara secreta",
        "Harry Potter y la piedra filosofal",
    }
    assert all(item["BookEntitlement"]["OriginCategory"] == "Imported" for item in entitlements)
    assert all("ReadingState" not in item for item in entitlements)
    assert client.get(f"{endpoint}/v1/library/sync").json() == []
    assert client.get(
        f"{endpoint}/v1/library/sync",
        headers={"X-Kobo-SyncToken": "no-es-base64"},
    ).status_code == 200

    db.execute(
        kobo.KoboDeviceBook.__table__.update()
        .where(kobo.KoboDeviceBook.device_id == 1)
        .values(revision="0" * 64)
    )
    db.commit()
    retried = client.get(f"{endpoint}/v1/library/sync").json()
    assert len(_entitlements_from_json(retried)) == 3
    assert not any("ChangedEntitlement" in event for event in retried)

    hobbit = next(
        item for item in entitlements if item["BookMetadata"]["Title"] == "El Hobbit"
    )
    assert "Book" not in hobbit["BookEntitlement"]
    entitlement_id = hobbit["BookEntitlement"]["Id"]
    book_id = int(entitlement_id.split("-")[-1], 16)
    download_url = hobbit["BookMetadata"]["DownloadUrls"][0]["Url"]
    download_path = download_url.split("/api", 1)[1]
    download = client.get(download_path)
    assert download.status_code == 200 and download.content[:2] == b"PK"
    metadata = client.get(f"{endpoint}/v1/library/{entitlement_id}/metadata")
    assert metadata.status_code == 200 and isinstance(metadata.json(), list)
    assert metadata.json()[0]["EntitlementId"] == entitlement_id
    cover = client.get(f"{endpoint}/v1/books/{book_id}/thumbnail/300/450")
    assert cover.status_code == 200 and cover.headers["content-type"] == "image/jpeg"
    uuid_cover = client.get(
        f"{endpoint}/v1/books/{hobbit['BookMetadata']['CoverImageId']}/thumbnail/300/450"
    )
    assert uuid_cover.status_code == 200

    payload = {
        "CurrentBookmark": {
            "Location": {
                "Source": "OEBPS/chapter.xhtml",
                "Type": "KoboSpan",
                "Value": "kobo.42.3",
            },
            "ProgressPercent": 42,
            "LastModified": "2090-01-01T12:00:00Z",
        },
        "Statistics": {"SpentReadingMinutes": 18},
        "StatusInfo": {"Status": "Reading"},
    }
    state_url = f"{endpoint}/v1/library/{entitlement_id}/state"
    result = client.put(
        state_url,
        json={"ReadingStates": [{**payload, "EntitlementId": entitlement_id}]},
    ).json()
    assert result["RequestResult"] == "Success"
    assert result["UpdateResults"][0]["CurrentBookmarkResult"]["Result"] == "Success"
    retrieved = client.get(state_url).json()
    assert retrieved[0]["EntitlementId"] == entitlement_id
    assert retrieved[0]["CurrentBookmark"]["ProgressPercent"] == 42

    account_state = reader.get(f"/books/{book_id}").json()["state"]
    assert account_state["status"] == "reading"
    assert account_state["reading_page"] > 0
    assert account_state["reading_total"] >= account_state["reading_page"]

    create_user("otra")
    other = login("otra")
    assert other.get(f"/books/{book_id}").json()["state"]["status"] == "unread"
    other_token, other_endpoint = _pair(other, "Kobo de otra cuenta")
    _select_epubs(other)
    other_sync = client.get(f"{other_endpoint}/v1/library/sync").json()
    assert len(_entitlements_from_json(other_sync)) == 3
    assert not any("ChangedReadingState" in event for event in other_sync)

    reader.put(
        f"/books/{book_id}/state",
        json={"reading_page": 80, "reading_total": 100},
    )
    outbound = client.get(f"{endpoint}/v1/library/sync").json()
    changed = [event["ChangedReadingState"] for event in outbound if "ChangedReadingState" in event]
    assert len(changed) == 1
    account_state_row = db.get(
        UserBookState, (reader.get("/auth/me").json()["id"], book_id),
    )
    expected_modified = kobo.isoformat(account_state_row.updated_at)
    assert changed[0]["ReadingState"]["CurrentBookmark"] == {
        "Location": {
            "Source": "OEBPS/chapter.xhtml",
            "Type": "KoboSpan",
            "Value": "kobo.42.3",
        },
        "ProgressPercent": 80.0,
        "ContentSourceProgressPercent": 80.0,
        "LastModified": expected_modified,
    }
    assert changed[0]["ReadingState"]["Statistics"]["LastModified"] == expected_modified

    assert reader.put(f"/books/{book_id}/state", json={"status": "read"}).status_code == 200
    finished = [
        event["ChangedReadingState"]["ReadingState"]
        for event in client.get(f"{endpoint}/v1/library/sync").json()
        if "ChangedReadingState" in event
    ]
    [finished_state] = finished
    assert finished_state["StatusInfo"]["Status"] == "Finished"
    assert finished_state["CurrentBookmark"]["ProgressPercent"] == 100
    assert finished_state["CurrentBookmark"]["ContentSourceProgressPercent"] == 100
    assert finished_state["CurrentBookmark"]["LastModified"] == finished_state["LastModified"]
    assert finished_state["Statistics"]["LastModified"] == finished_state["LastModified"]

    stale = dict(payload)
    stale["CurrentBookmark"] = {**payload["CurrentBookmark"], "ProgressPercent": 20, "LastModified": "2020-01-01T00:00:00Z"}
    rejected = client.put(state_url, json=stale).json()
    assert rejected == {"RequestResult": "Success", "UpdateResults": []}
    assert reader.get(f"/books/{book_id}").json()["state"]["reading_page"] == 80

    device = db.scalar(
        select(KoboDevice).where(KoboDevice.token_hash == kobo.token_hash(token))
    )
    reader.delete(f"/me/kobo/devices/{device.id}")
    assert client.get(f"{endpoint}/v1/initialization").status_code == 401
    assert client.get(f"{other_endpoint}/v1/initialization").status_code == 200
    assert other_token


def test_kobo_first_progress_is_accepted_after_download_only_state(scanned, reader, client):
    _token, endpoint = _pair(reader)
    _select_epubs(reader)
    entitlement = _entitlements(client.get(f"{endpoint}/v1/library/sync"))[0]
    entitlement_id = entitlement["BookEntitlement"]["Id"]
    book_id = int(entitlement_id.rsplit("-", 1)[1], 16)
    assert client.get(f"{endpoint}/v1/books/{entitlement_id}/file/epub").status_code == 200
    initial = reader.get(f"/books/{book_id}").json()["state"]
    assert initial["status"] == "unread" and not initial.get("reading_page")

    payload = {
        "EntitlementId": entitlement_id,
        "CurrentBookmark": {"ProgressPercent": 37, "LastModified": "2000-01-01T00:00:00Z"},
        "StatusInfo": {"Status": "Reading"},
    }
    response = client.post(
        f"{endpoint}/v1/library/{entitlement_id}/state",
        json={"ReadingStates": [payload]},
    ).json()
    assert response["RequestResult"] == "Success"
    assert response["UpdateResults"][0]["CurrentBookmarkResult"]["Result"] == "Success"
    state = reader.get(f"/books/{book_id}").json()["state"]
    assert state["status"] == "reading"
    assert state["reading_page"] > 0
    assert state["reading_page"] / state["reading_total"] >= 0.36


def test_kobo_download_only_does_not_publish_empty_progress(scanned, reader, client):
    _token, endpoint = _pair(reader)
    _select_epubs(reader)
    entitlement = _entitlements(client.get(f"{endpoint}/v1/library/sync"))[0]
    entitlement_id = entitlement["BookEntitlement"]["Id"]

    assert client.get(f"{endpoint}/v1/books/{entitlement_id}/file/epub").status_code == 200

    assert client.get(f"{endpoint}/v1/library/sync").json() == []


def test_kobo_batch_reconciles_finished_reading_and_unread(scanned, reader, client):
    _token, endpoint = _pair(reader)
    _select_epubs(reader)
    entitlements = _entitlements(client.get(f"{endpoint}/v1/library/sync"))
    assert all("ReadingState" not in item for item in entitlements)
    identifiers = [item["BookEntitlement"]["Id"] for item in entitlements]
    statuses = ("Finished", "Reading", "ReadyToRead")
    percentages = (12, 63, 0)
    updates = [
        {
            "EntitlementId": identifier,
            "CurrentBookmark": {
                "ProgressPercent": percentages[index],
                "LastModified": "2000-01-01T00:00:00Z",
            },
            "StatusInfo": {"Status": statuses[index]},
        }
        for index, identifier in enumerate(identifiers)
    ]
    url = f"{endpoint}/v1/library/{','.join(identifiers)}/state"
    response = client.put(url, json={"ReadingStates": updates}).json()
    assert response["RequestResult"] == "Success"
    assert {item["EntitlementId"] for item in response["UpdateResults"]} == set(identifiers)

    outbound = client.get(url).json()
    assert {item["StatusInfo"]["Status"] for item in outbound} == set(statuses)
    assert {item["CurrentBookmark"]["ProgressPercent"] for item in outbound} == {0.0, 63.0, 100.0}

    account_states = [
        reader.get(f"/books/{int(identifier.rsplit('-', 1)[1], 16)}").json()["state"]
        for identifier in identifiers
    ]
    assert [item["status"] for item in account_states] == ["read", "reading", "unread"]
    assert account_states[2]["reading_page"] is None


def test_kobo_batch_accepts_equivalent_entitlement_id_representations(scanned, reader, client):
    _token, endpoint = _pair(reader)
    _select_epubs(reader)
    entitlements = _entitlements(client.get(f"{endpoint}/v1/library/sync"))[:2]
    identifiers = [item["BookEntitlement"]["Id"] for item in entitlements]
    incoming_ids = [identifiers[0].upper(), str(int(identifiers[1].rsplit("-", 1)[1], 16))]
    updates = [
        {
            "EntitlementId": incoming_ids[index],
            "CurrentBookmark": {"ProgressPercent": 63 if index else 12},
            "StatusInfo": {"Status": "Reading" if index else "Finished"},
        }
        for index in range(2)
    ]
    updates[0] = {"ReadingState": updates[0]}

    response = client.patch(
        f"{endpoint}/v1/library/{','.join(identifiers)}/state",
        json={"ReadingStates": updates},
    )

    assert response.status_code == 200
    assert {item["EntitlementId"] for item in response.json()["UpdateResults"]} == set(identifiers)
    outbound = client.get(f"{endpoint}/v1/library/{','.join(identifiers)}/state").json()
    assert {item["CurrentBookmark"]["ProgressPercent"] for item in outbound} == {63.0, 100.0}
    assert {item["StatusInfo"]["Status"] for item in outbound} == {"Reading", "Finished"}


def test_hiding_from_home_does_not_change_kobo_revision(scanned, reader, db):
    hobbit = next(
        item
        for item in reader.get("/books", params={"q": "hobbit"}).json()["items"]
        if item["title"] == "El Hobbit"
    )
    reader.put(
        f"/books/{hobbit['id']}/state",
        json={"status": "reading", "reading_page": 2, "reading_total": 10},
    )
    user_id = reader.get("/auth/me").json()["id"]
    state = db.get(UserBookState, (user_id, hobbit["id"]))
    before = kobo.state_revision(state)

    hidden = reader.put(
        f"/books/{hobbit['id']}/state", json={"hidden_from_reading": True}
    ).json()
    db.expire_all()
    state = db.get(UserBookState, (user_id, hobbit["id"]))

    assert hidden["status"] == "reading"
    assert hidden["reading_page"] == 2
    assert kobo.state_revision(state) == before


def test_book_font_does_not_change_kobo_revision(scanned, reader, db):
    hobbit = next(
        item
        for item in reader.get("/books", params={"q": "hobbit"}).json()["items"]
        if item["title"] == "El Hobbit"
    )
    reader.put(
        f"/books/{hobbit['id']}/state",
        json={"status": "reading", "reading_page": 2, "reading_total": 10},
    )
    user_id = reader.get("/auth/me").json()["id"]
    state = db.get(UserBookState, (user_id, hobbit["id"]))
    before_revision = kobo.state_revision(state)
    before_updated_at = state.updated_at

    saved = reader.put(
        f"/books/{hobbit['id']}/state", json={"reader_font_family": "book"}
    ).json()
    db.expire_all()
    state = db.get(UserBookState, (user_id, hobbit["id"]))

    assert saved["reader_font_family"] == "book"
    assert state.updated_at == before_updated_at
    assert kobo.state_revision(state) == before_revision


def test_kobo_first_sync_includes_existing_account_progress(scanned, reader, client):
    hobbit = next(
        item
        for item in reader.get("/books", params={"q": "hobbit"}).json()["items"]
        if item["title"] == "El Hobbit"
    )
    assert reader.put(
        f"/books/{hobbit['id']}/state",
        json={"status": "reading", "reading_page": 2, "reading_total": 10},
    ).status_code == 200
    _token, endpoint = _pair(reader)

    shelf = _kobo_shelf(reader)
    assert reader.post(f"/shelves/{shelf['id']}/books", json={"book_id": hobbit["id"]}).status_code == 204
    events = client.get(f"{endpoint}/v1/library/sync").json()
    delivered = next(
        event["NewEntitlement"]
        for event in events
        if event.get("NewEntitlement", {})
        .get("BookMetadata", {})
        .get("Title") == "El Hobbit"
    )
    assert delivered["ReadingState"]["CurrentBookmark"]["ProgressPercent"] == 20.0
    assert delivered["ReadingState"]["StatusInfo"]["Status"] == "Reading"


def test_kobo_library_sync_pages_large_deltas(scanned, reader, client, monkeypatch):
    _token, endpoint = _pair(reader)
    _select_epubs(reader)
    monkeypatch.setattr(kobo, "KOBO_SYNC_PAGE_SIZE", 2)

    first = client.get(f"{endpoint}/v1/library/sync")
    assert len(first.json()) == 2
    assert first.headers["x-kobo-sync"] == "continue"
    cursor = first.headers["x-kobo-synctoken"]

    second = client.get(
        f"{endpoint}/v1/library/sync",
        headers={"X-Kobo-SyncToken": cursor},
    )
    assert len(second.json()) == 1
    assert "x-kobo-sync" not in second.headers

    assert client.get(f"{endpoint}/v1/library/sync").json() == []


def test_kobo_permission_changes_immediately_disable_an_existing_token(scanned, reader, client, db):
    token, endpoint = _pair(reader)
    assert client.get(f"{endpoint}/v1/library/sync").status_code == 200
    from app.models import User

    user = db.get(User, reader.get("/auth/me").json()["id"])
    user.can_download = False
    db.commit()
    assert client.get(f"{endpoint}/v1/library/sync").status_code == 403
    assert token not in client.get("/me/kobo/devices").text
