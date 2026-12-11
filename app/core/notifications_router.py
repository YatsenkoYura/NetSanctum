"""Where open pages collect the owner's background notices.

Workers queue notices in Redis (see `app.core.notifications`): calendar
reminders today. Every page polls this endpoint and shows what it gets, so a
reminder reaches the owner whichever module is on screen.
"""

from fastapi import APIRouter, Depends

from app.core.notifications import pop_notifications
from app.core.security import get_current_user

router = APIRouter(prefix="/api", tags=["Notifications"])


@router.get("/notifications")
async def take_notifications(user=Depends(get_current_user)) -> dict:
    """Pending notices, oldest first. Reading clears them."""
    return {"items": await pop_notifications(user.id)}
