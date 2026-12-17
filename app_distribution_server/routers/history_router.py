from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from app_distribution_server import history_group
from app_distribution_server.build_info import BuildInfo
from app_distribution_server.errors import NotFoundError
from app_distribution_server.history import authorized_builds
from app_distribution_server.page_version import PAGE_VERSION

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory="templates")
PRIVATE_HEADERS = {
    "X-Page-Version": PAGE_VERSION,
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
}


@router.get("/history", response_class=HTMLResponse)
def history_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="history.jinja.html",
        headers=PRIVATE_HEADERS,
        context={"page_version": PAGE_VERSION},
    )


def _bearer(authorization: Annotated[str, Header()] = "") -> str:
    scheme, _, credential = authorization.partition(" ")
    return credential if scheme.lower() == "bearer" else ""


Bearer = Annotated[str, Depends(_bearer)]


@router.get("/api/history/group")
def history_group_members(credential: Bearer) -> Response:
    try:
        members = history_group.members(credential)
    except NotFoundError:
        return Response(status_code=404, headers=PRIVATE_HEADERS)
    return JSONResponse({"members": members}, headers=PRIVATE_HEADERS)


def _history_builds(credential: Bearer) -> list[BuildInfo] | None:
    try:
        if credential.startswith("g."):
            return history_group.authorized_builds(credential)
        return authorized_builds(credential)
    except NotFoundError:
        return None


HistoryBuilds = Annotated[list[BuildInfo] | None, Depends(_history_builds)]


@router.get("/api/history", response_class=HTMLResponse)
def history_entries(request: Request, builds: HistoryBuilds) -> Response:
    if builds is None:
        return Response(status_code=404, headers=PRIVATE_HEADERS)
    return templates.TemplateResponse(
        request=request,
        name="history-items.jinja.html",
        context={"builds": builds},
        headers=PRIVATE_HEADERS,
    )


@router.get("/api/history/summary")
def history_summary(builds: HistoryBuilds) -> Response:
    if builds is None:
        return Response(status_code=404, headers=PRIVATE_HEADERS)
    if not builds:
        return JSONResponse(None, headers=PRIVATE_HEADERS)

    latest = builds[0]
    return JSONResponse(
        {
            "app_title": latest.app_title,
            "platform": latest.platform.display_name,
            "bundle_version": latest.bundle_version,
            "build_number": latest.build_number,
            "created_at": latest.created_at.isoformat() if latest.created_at else None,
        },
        headers=PRIVATE_HEADERS,
    )
