from app.config import get_settings


def test_docs_do_not_exist_when_disabled(client):
    for path in ("/docs", "/openapi.json", "/docs/swagger-ui.css"):
        assert client.get(path).status_code == 404


def test_docs_use_local_assets_without_inline_scripts(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "docs_enabled", True)
    page = client.get("/docs")
    assert page.status_code == 200
    assert "https://" not in page.text and "<script>" not in page.text
    assert 'src="/api/docs/swagger-ui-bundle.js"' in page.text

    for asset, media_type in (
        ("swagger-ui.css", "text/css"),
        ("swagger-ui-bundle.js", "application/javascript"),
        ("swagger-init.js", "application/javascript"),
    ):
        response = client.get(f"/docs/{asset}")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith(media_type)
    assert client.get("/docs/LICENSE").status_code == 404
    assert client.get("/docs/..%2F..%2Fconfig.py").status_code == 404

    schema = client.get("/openapi.json").json()
    assert schema["servers"] == [{"url": "/api"}]
    assert "/auth/login" in schema["paths"]
    assert "/docs" not in schema["paths"]
