"""Swagger UI at /api/docs, served with local assets (swagger-ui-dist 5.33.0): no CDN and no inline scripts."""

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from app.config import get_settings

ASSETS_DIR = Path(__file__).resolve().parent.parent / "static" / "swagger"
ASSETS = {
    "swagger-ui.css": "text/css",
    "swagger-ui-bundle.js": "application/javascript",
    "swagger-init.js": "application/javascript",
}
PAGE = """<!doctype html>
<html lang="es">
  <head>
    <meta charset="utf-8">
    <title>{title} · Swagger</title>
    <link rel="icon" href="/favicon.svg">
    <link rel="stylesheet" href="{root}/docs/swagger-ui.css">
  </head>
  <body>
    <div id="swagger-ui" data-openapi-url="{root}/openapi.json"></div>
    <script src="{root}/docs/swagger-ui-bundle.js"></script>
    <script src="{root}/docs/swagger-init.js"></script>
  </body>
</html>
"""


def require_docs_enabled() -> None:
    if not get_settings().docs_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


router = APIRouter(include_in_schema=False, dependencies=[Depends(require_docs_enabled)])


@router.get("/openapi.json")
def openapi_schema(request: Request) -> JSONResponse:
    return JSONResponse(request.app.openapi())


@router.get("/docs")
def swagger_ui(request: Request) -> HTMLResponse:
    return HTMLResponse(PAGE.format(title=request.app.title, root=request.app.root_path))


@router.get("/docs/{asset}")
def swagger_asset(asset: str) -> FileResponse:
    media_type = ASSETS.get(asset)
    if media_type is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return FileResponse(ASSETS_DIR / asset, media_type=media_type, headers={"Cache-Control": "public, max-age=86400"})
