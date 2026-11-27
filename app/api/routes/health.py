from typing import Any

from fastapi import APIRouter, Request

from app.api.dependencies import (
    create_default_mongo_monitor,
    create_default_vip_monitor,
    get_or_init_state,
)


router = APIRouter(tags=["health"])


@router.get("/")
def read_root() -> dict[str, str]:
    """Return basic service status."""
    return {"status": "ok", "service": "ha-agent"}


@router.get("/health")
def health_check(request: Request) -> dict[str, Any]:
    """Return VIP presence, MongoDB primary status, and overall health."""
    vip = get_or_init_state(request, "vip_monitor", create_default_vip_monitor)
    mongo = get_or_init_state(request, "mongo_monitor", create_default_mongo_monitor)

    is_vip_present = vip.check_vip() if vip is not None else False
    is_mongo_primary = mongo.is_primary()
    status = "healthy" if (is_vip_present and is_mongo_primary) else "unhealthy"

    return {
        "status": status,
        "is_vip_present": is_vip_present,
        "is_mongo_primary": is_mongo_primary,
    }
