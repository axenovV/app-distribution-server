from typing import Annotated

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app_distribution_server.errors import NotFoundError
from app_distribution_server.history import authorized_builds

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory="templates")
PRIVATE_HEADERS = {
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
        request=request, name="history.jinja.html", headers=PRIVATE_HEADERS
    )


@router.get("/api/history", response_class=HTMLResponse)
def history_entries(
    request: Request,
    authorization: Annotated[str, Header()] = "",
) -> Response:
    scheme, _, credential = authorization.partition(" ")
    try:
        if scheme.lower() != "bearer":
            raise NotFoundError()
        builds = authorized_builds(credential)
    except NotFoundError:
        return Response(status_code=404, headers=PRIVATE_HEADERS)
    return templates.TemplateResponse(
        request=request,
        name="history-items.jinja.html",
        context={"builds": builds},
        headers=PRIVATE_HEADERS,
    )
