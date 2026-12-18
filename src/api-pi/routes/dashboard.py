"""The old Plotly dashboard is retired (Dec 2026).

It loaded 30 days of raw readings and built its charts on the event loop, about
20 s per request that stalled every other request, and only crawlers still used
it. Old links get a permanent redirect to the v2 page.
"""

from fastapi import APIRouter, Query
from fastapi.responses import RedirectResponse

router = APIRouter()


@router.get("/dashboard", include_in_schema=False)
async def old_dashboard(
    location: str = Query(default="oerlikon", pattern="^(oerlikon|city)$"),
) -> RedirectResponse:
    return RedirectResponse(f"/pool/{location}", status_code=301)
