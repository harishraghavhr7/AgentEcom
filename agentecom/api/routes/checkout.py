from fastapi import APIRouter, Depends, HTTPException, Header
from typing import Optional, List
from pydantic import BaseModel, Field
from agentecom.core.auth import AuthPrincipal, get_current_user
from agentecom.tools.commerce import tool_create_checkout_session, tool_confirm_checkout, CartItemInput

router = APIRouter(prefix="/checkout", tags=["Checkout Sessions & Orders"])

class CreateSessionRequest(BaseModel):
    items: List[CartItemInput]
    ttl_minutes: Optional[int] = 15

class ConfirmSessionRequest(BaseModel):
    session_id: str
    customer_email: Optional[str] = "agent-user@example.com"

@router.post("/session")
async def create_checkout_session(
    payload: CreateSessionRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    principal: AuthPrincipal = Depends(get_current_user),
):
    """
    Create a short-lived isolated checkout session bound to the authenticated caller.
    Requires verified bearer token or API key; never trusts raw X-User-Id headers.
    """
    if not idempotency_key:
        import uuid
        idempotency_key = f"idem_{uuid.uuid4().hex[:16]}"

    items_list = [item.model_dump() for item in payload.items]
    res = await tool_create_checkout_session(
        items=items_list,
        idempotency_key=idempotency_key,
        ttl_minutes=payload.ttl_minutes,
        user_id=principal.user_id,
    )

    if "error" in res:
        raise HTTPException(status_code=res.get("status_code", 400), detail=res["error"])
    return res

@router.post("/confirm")
async def confirm_checkout(
    payload: ConfirmSessionRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    principal: AuthPrincipal = Depends(get_current_user),
):
    """
    Confirm an isolated checkout session and promote to permanent Order.
    Strictly enforces ownership using the verified authenticated identity.
    """
    if not idempotency_key:
        raise HTTPException(status_code=400, detail="Idempotency-Key header is required for checkout confirmation.")

    res = await tool_confirm_checkout(
        session_id=payload.session_id,
        idempotency_key=idempotency_key,
        customer_email=payload.customer_email,
        user_id=principal.user_id,
    )

    if "error" in res:
        raise HTTPException(status_code=res.get("status_code", 400), detail=res["error"])
    return res
