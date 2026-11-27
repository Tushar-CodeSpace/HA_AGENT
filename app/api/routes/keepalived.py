from typing import Any

from fastapi import APIRouter, Request

from app.api.dependencies import (
    create_default_keepalived_manager,
    execute_action,
    get_or_init_state,
)
from app.core.logger import log


router = APIRouter(prefix="/keepalived", tags=["keepalived"])


@router.post("/restart")
def restart_keepalived(request: Request) -> dict[str, Any]:
    """Restart the keepalived service."""
    log.info("Received request: POST /keepalived/restart")
    manager = get_or_init_state(
        request, "keepalived_manager", create_default_keepalived_manager
    )
    return execute_action("restart keepalived", manager.restart)
