from tests.conftest import create_user, login


def _book_id(client, title: str) -> int:
    items = client.get("/books", params={"q": title}).json()["items"]
    return next(item["id"] for item in items if item["title"] == title)


def test_blank_shelf_description_is_stored_as_none(reader):
    blank = reader.post("/shelves", json={"name": "Sin descripción", "description": ""})
    assert blank.status_code == 201 and blank.json()["description"] is None
    assert reader.patch(f"/shelves/{blank.json()['id']}", json={"description": None}).status_code == 200


def test_shelf_lifecycle(scanned, reader):
    created = reader.post("/shelves", json={"name": "Para el verano", "description": "Lecturas ligeras"})
    assert created.status_code == 201
    shelf = created.json()
    assert shelf["is_owner"] is True and shelf["book_count"] == 0
    assert reader.post("/shelves", json={"name": "Para el verano"}).status_code == 409

    hobbit = _book_id(reader, "El Hobbit")
    spy = next(
        item["id"]
        for item in reader.get("/books", params={"library": "comics"}).json()["items"]
        if item["title"] == "Spy Family - Tomo 01"
    )
    for book_id in (hobbit, spy, hobbit):
        assert reader.post(f"/shelves/{shelf['id']}/books", json={"book_id": book_id}).status_code == 204

    detail = reader.get(f"/shelves/{shelf['id']}").json()
    assert detail["book_count"] == 2 and len(detail["books"]) == 2
    assert reader.get(f"/books/{hobbit}").json()["shelves"] == [shelf["id"]]
    assert reader.get("/books", params={"shelf": shelf["id"]}).json()["total"] == 2

    assert reader.delete(f"/shelves/{shelf['id']}/books/{spy}").status_code == 204
    renamed = reader.patch(f"/shelves/{shelf['id']}", json={"name": "Verano", "is_public": True}).json()
    assert (renamed["name"], renamed["is_public"], renamed["book_count"]) == ("Verano", True, 1)
    assert reader.get("/me/stats").json()["shelves"] == 1
    assert reader.delete(f"/shelves/{shelf['id']}").status_code == 204
    assert reader.get("/shelves").json() == []


def test_public_shelves_are_read_only_for_others(scanned, reader):
    private = reader.post("/shelves", json={"name": "Privada"}).json()
    public = reader.post("/shelves", json={"name": "Pública", "is_public": True}).json()
    create_user("otra")
    other = login("otra")
    visible = other.get("/shelves").json()
    assert [(item["name"], item["is_owner"]) for item in visible] == [("Pública", False)]
    assert other.get(f"/shelves/{private['id']}").status_code == 404
    assert other.get(f"/books", params={"shelf": private["id"]}).status_code == 404
    assert other.get(f"/shelves/{public['id']}").status_code == 200
    assert other.patch(f"/shelves/{public['id']}", json={"name": "Mía"}).status_code == 404
    assert other.delete(f"/shelves/{public['id']}").status_code == 404
    hobbit = _book_id(other, "El Hobbit")
    assert other.post(f"/shelves/{public['id']}/books", json={"book_id": hobbit}).status_code == 404
    collection_id = next(
        item["id"]
        for item in other.get("/collections").json()["items"]
        if item["name"] == "Harry Potter"
    )
    assert other.post(
        f"/shelves/{public['id']}/collections",
        json={"collection_id": collection_id},
    ).status_code == 404


def test_cannot_shelve_unknown_books(scanned, reader):
    shelf = reader.post("/shelves", json={"name": "Vacía"}).json()
    assert reader.post(f"/shelves/{shelf['id']}/books", json={"book_id": 12345}).status_code == 404


def test_shelf_persists_items_from_other_servers(reader):
    created = reader.post("/shelves", json={"name": "Mixtos", "is_public": True})
    assert created.status_code == 201
    shelf_id = created.json()["id"]
    book = {
        "item_type": "book",
        "server_url": "https://casa.example/api/",
        "server_alias": "Casa",
        "external_id": 17,
        "title": "Libro remoto",
        "subtitle": None,
        "authors": ["Autora remota"],
        "library_kind": "books",
    }
    collection = {
        "item_type": "collection",
        "server_url": "https://comics.example",
        "server_alias": "Cómics",
        "external_id": 9,
        "title": "Serie remota",
        "subtitle": None,
        "authors": [],
        "library_kind": "comics",
    }

    added = reader.post(
        f"/shelves/{shelf_id}/external-items",
        json={"items": [book, collection, book]},
    )
    assert added.status_code == 200
    assert added.json() == {"added_items": 2}

    detail = reader.get(f"/shelves/{shelf_id}").json()
    assert detail["book_count"] == 1 and detail["collection_count"] == 1
    assert {item["server_url"] for item in detail["external_items"]} == {
        "https://casa.example",
        "https://comics.example",
    }
    assert detail["external_items"][0]["server_alias"] in {"Casa", "Cómics"}

    create_user("lectora")
    public = login("lectora").get(f"/shelves/{shelf_id}").json()
    assert len(public["external_items"]) == 2
    assert reader.delete(
        f"/shelves/{shelf_id}/external-items/{detail['external_items'][0]['id']}"
    ).status_code == 204
    assert len(reader.get(f"/shelves/{shelf_id}").json()["external_items"]) == 1


def test_shelf_remote_items_accept_http_and_require_owner_access(reader):
    shelf = reader.post("/shelves", json={"name": "Privada remota"}).json()
    endpoint = f"/shelves/{shelf['id']}/external-items"
    item = {
        "item_type": "book",
        "server_url": "http://familia.local:8080/api/",
        "server_alias": "Familia",
        "external_id": 4,
        "title": "Título",
        "authors": [],
        "library_kind": "books",
    }
    for unsafe in (
        "ftp://familia.example",
        "https://user:secret@familia.example",
        "https://familia.example?token=secret",
    ):
        assert reader.post(endpoint, json={
            "items": [{**item, "server_url": unsafe}]
        }).status_code == 422

    saved = reader.post(endpoint, json={
        "items": [item, {**item, "item_type": "collection"}],
    })
    assert saved.status_code == 200 and saved.json() == {"added_items": 2}
    external_id = reader.get(f"/shelves/{shelf['id']}").json()["external_items"][0]["id"]
    create_user("ajena")
    other = login("ajena")
    assert other.get(f"/shelves/{shelf['id']}").status_code == 404
    assert other.post(endpoint, json={"items": [item]}).status_code == 404
    assert other.delete(
        f"/shelves/{shelf['id']}/external-items/{external_id}"
    ).status_code == 404


def test_shelf_accepts_batch_books_and_collection_items_atomically(scanned, reader):
    shelf = reader.post("/shelves", json={"name": "Selección mixta"}).json()
    hobbit = _book_id(reader, "El Hobbit")
    manual = _book_id(reader, "Manual de estilo")
    spy = next(
        item
        for item in reader.get("/collections", params={"q": "Spy Family"}).json()["items"]
        if item["name"] == "Spy Family"
    )
    url = f"/shelves/{shelf['id']}/items"

    added = reader.post(url, json={
        "book_ids": [hobbit, manual, hobbit],
        "collection_ids": [spy["id"], spy["id"]],
    })
    assert added.status_code == 200
    assert added.json() == {"added_books": 2, "added_collections": 1}
    detail = reader.get(f"/shelves/{shelf['id']}").json()
    assert detail["book_count"] == 2 and detail["collection_count"] == 1
    assert {book["id"] for book in detail["books"]} == {hobbit, manual}
    assert [item["id"] for item in detail["collections"]] == [spy["id"]]
    assert reader.get(f"/collections/{spy['id']}").json()["shelves"] == [shelf["id"]]

    invalid = reader.post(url, json={"book_ids": [_book_id(reader, "Harry Potter y la piedra filosofal")], "collection_ids": [999999]})
    assert invalid.status_code == 404
    unchanged = reader.get(f"/shelves/{shelf['id']}").json()
    assert unchanged["book_count"] == 2 and unchanged["collection_count"] == 1

    assert reader.delete(f"/shelves/{shelf['id']}/collections/{spy['id']}").status_code == 204
    remaining = reader.get(f"/shelves/{shelf['id']}").json()
    assert remaining["collection_count"] == 0 and remaining["collections"] == []
    assert reader.get(f"/collections/{spy['id']}").json()["shelves"] == []
    assert reader.post(
        f"/shelves/{shelf['id']}/collections",
        json={"collection_id": spy["id"]},
    ).status_code == 204
    assert reader.get(f"/collections/{spy['id']}").json()["shelves"] == [shelf["id"]]


def test_shelf_selected_recipients_and_revocation(scanned, reader):
    recipient = create_user("invitada")
    create_user("ajena")
    invited = login("invitada")
    outsider = login("ajena")
    created = reader.post(
        "/shelves", json={"name": "Compartida", "shared_user_ids": [recipient.id]}
    )
    assert created.status_code == 201
    shelf_id = created.json()["id"]
    book_id = _book_id(reader, "El Hobbit")
    assert reader.post(f"/shelves/{shelf_id}/books", json={"book_id": book_id}).status_code == 204

    assert invited.get(f"/shelves/{shelf_id}").status_code == 200
    assert [shelf["id"] for shelf in invited.get("/shelves").json()] == [shelf_id]
    assert invited.get("/books", params={"shelf": shelf_id}).json()["total"] == 1
    assert outsider.get(f"/shelves/{shelf_id}").status_code == 404
    assert outsider.get("/books", params={"shelf": shelf_id}).status_code == 404
    assert outsider.get("/shelves").json() == []
    assert invited.patch(f"/shelves/{shelf_id}", json={"name": "Otra"}).status_code == 404
    assert invited.delete(f"/shelves/{shelf_id}").status_code == 404
    assert invited.post(f"/shelves/{shelf_id}/books", json={"book_id": book_id}).status_code == 404
    assert invited.delete(f"/shelves/{shelf_id}/books/{book_id}").status_code == 404

    assert reader.patch(f"/shelves/{shelf_id}", json={"shared_user_ids": []}).status_code == 200
    assert invited.get(f"/shelves/{shelf_id}").status_code == 404
    assert invited.get("/books", params={"shelf": shelf_id}).status_code == 404
    assert invited.get("/shelves").json() == []


def test_shared_shelf_hides_recipients_and_respects_library_access(scanned, reader):
    recipient = create_user("restringida", restrict_libraries=True)
    other_recipient = create_user("invitada")
    created = reader.post("/shelves", json={
        "name": "Compartida", "shared_user_ids": [recipient.id, other_recipient.id, recipient.id]
    }).json()
    assert created["visibility"] == "shared" and created["is_public"] is False
    assert {person["id"] for person in created["shared_with"]} == {recipient.id, other_recipient.id}
    book_id = _book_id(reader, "El Hobbit")
    reader.post(f"/shelves/{created['id']}/books", json={"book_id": book_id})
    spy = next(
        item
        for item in reader.get("/collections", params={"q": "Spy Family"}).json()["items"]
        if item["name"] == "Spy Family"
    )
    reader.post(
        f"/shelves/{created['id']}/collections",
        json={"collection_id": spy["id"]},
    )
    restricted = login("restringida")
    detail = restricted.get(f"/shelves/{created['id']}").json()
    assert detail["visibility"] == "shared" and detail["shared_with"] == []
    assert detail["books"] == [] and detail["collections"] == []
    assert detail["preview"] == []
    assert detail["book_count"] == 0 and detail["collection_count"] == 0
    assert restricted.get("/books", params={"shelf": created["id"]}).json()["total"] == 0
    assert restricted.get(f"/books/{book_id}").status_code == 404


def test_shelf_sharing_validates_recipients_and_public_transition(reader):
    reader_id = reader.get("/auth/me").json()["id"]
    recipient = create_user("invitada")
    disabled = create_user("inactiva", is_active=False)
    for ids in ([reader_id], [disabled.id], [999999], [0], [recipient.id] * 101):
        assert reader.post("/shelves", json={"name": "Incorrecta", "shared_user_ids": ids}).status_code == 422
    assert reader.post("/shelves", json={
        "name": "Incorrecta", "is_public": True, "shared_user_ids": [recipient.id]
    }).status_code == 422
    shelf = reader.post("/shelves", json={"name": "Compartida", "shared_user_ids": [recipient.id]}).json()
    shelf_url = f"/shelves/{shelf['id']}"
    assert reader.patch(shelf_url, json={"name": "No guardar", "shared_user_ids": [999999]}).status_code == 422
    assert reader.get(shelf_url).json()["name"] == "Compartida"
    public = reader.patch(shelf_url, json={"is_public": True}).json()
    assert public["visibility"] == "public" and public["shared_with"] == []
    private = reader.patch(shelf_url, json={"is_public": False, "shared_user_ids": []}).json()
    assert private["visibility"] == "private" and private["shared_with"] == []
    invited = login("invitada")
    assert invited.get(shelf_url).status_code == 404
    assert reader.patch(shelf_url, json={"shared_user_ids": [recipient.id]}).status_code == 200
    assert reader.patch(shelf_url, json={"shared_user_ids": None}).json()["visibility"] == "shared"
    assert reader.delete(shelf_url).status_code == 204
    assert invited.get("/shelves").json() == []
