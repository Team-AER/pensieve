"""Registers every web sub-router on the package `router` (imported by pensieve.main)."""

from pathlib import Path

from fastapi.responses import FileResponse

from pensieve.web import (
    auth_routes,
    chat,
    discover,
    favicons,
    feed_review,
    insights,
    items,
    manage,
    reader,
    router,
    saved,
    search,
    world_brief,
)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

router.include_router(auth_routes.router)
router.include_router(discover.router)
router.include_router(feed_review.router)
router.include_router(reader.router)
router.include_router(items.router)
router.include_router(chat.router)
router.include_router(search.router)
router.include_router(manage.router)
router.include_router(world_brief.router)
router.include_router(insights.router)
router.include_router(favicons.router)
router.include_router(saved.router)


@router.get("/sw.js", include_in_schema=False)
async def service_worker():
    """Serve the PWA service worker from the root so it can control the whole origin."""
    return FileResponse(
        STATIC_DIR / "sw.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )
