from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
import json
import logging
import uuid
from typing import Optional, Dict, Any, List
from pydantic import BaseModel, Field
from agentecom.agent.engine import agent_engine
from agentecom.agent.state import AgentResponse
from agentecom.core.auth import AuthPrincipal, get_current_user, get_optional_user

logger = logging.getLogger("agentecom.api.agent")
router = APIRouter(prefix="/agent", tags=["AI Shopping Agent"])

async def _resolve_chat_identity(
    req_session_id: Optional[str],
    principal: Optional[AuthPrincipal],
) -> tuple[str, str]:
    """
    Resolve (session_id, user_id) without trusting client-supplied user_id.
    Prevents session hijacking across authenticated and guest callers.
    """
    session_id = req_session_id or f"agent_sess_{uuid.uuid4().hex[:12]}"
    existing = agent_engine._sessions.get(session_id)
    if existing is None:
        existing = await agent_engine._load_session_from_db(session_id)
        if existing is not None:
            agent_engine._sessions[session_id] = existing

    if principal is not None:
        if existing and existing.get("user_id") and existing.get("user_id") != principal.user_id and not principal.is_privileged:
            raise HTTPException(status_code=403, detail="Not authorized to access this session.")
        return session_id, principal.user_id

    guest_user_id = f"guest_{session_id}"
    if existing and existing.get("user_id") and existing.get("user_id") != guest_user_id:
        raise HTTPException(status_code=403, detail="Authentication required to access this session.")
    return session_id, guest_user_id


class AgentChatRequest(BaseModel):
    message: str = Field(..., description="User prompt or agent command")
    session_id: Optional[str] = Field(None, description="Optional conversation session ID")
    user_id: Optional[str] = Field(None, description="Deprecated; ignored in favor of verified auth identity")
    llm_provider: Optional[str] = Field("groq", description="'groq', 'gemini', 'openrouter', 'ollama', or 'local'")
    llm_api_key: Optional[str] = Field(None, description="Optional active provider API Key")
    groq_api_key: Optional[str] = Field(None, description="Optional Groq API Key")
    gemini_api_key: Optional[str] = Field(None, description="Optional Google Gemini API Key")
    openrouter_api_key: Optional[str] = Field(None, description="Optional OpenRouter API Key")
    model_name: Optional[str] = Field(None, description="Optional model name")
    ollama_base_url: Optional[str] = Field(None, description="Optional custom Ollama base URL")
    voice_mode: Optional[bool] = Field(False, description="Enable voice-optimized synthesis")
    fallback_cascade: Optional[str] = Field(None, description="Optional custom cascade order (e.g. 'groq,gemini,openrouter')")

class ResetSessionResponse(BaseModel):
    session_id: str
    status: str

@router.post("/chat", response_model=AgentResponse)
async def chat_with_agent(
    req: AgentChatRequest,
    principal: Optional[AuthPrincipal] = Depends(get_optional_user),
):
    """
    Multi-turn Conversational AI Shopping Agent endpoint powered by LangGraph.
    Performs autonomous tool selection, guardrail checks, post-purchase operations,
    and returns structured recommendations along with an AI Readability & Token Economy report.
    """
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    session_id, effective_user_id = await _resolve_chat_identity(req.session_id, principal)

    res_dict = await agent_engine.process_user_turn(
        user_input=req.message,
        session_id=session_id,
        llm_api_key=req.llm_api_key,
        llm_provider=req.llm_provider or "groq",
        model_name=req.model_name,
        ollama_base_url=req.ollama_base_url,
        user_id=effective_user_id,
        voice_mode=bool(req.voice_mode),
        gemini_api_key=req.gemini_api_key,
        openrouter_api_key=req.openrouter_api_key,
        groq_api_key=req.groq_api_key,
        fallback_cascade=req.fallback_cascade
    )
    return AgentResponse(**res_dict)

@router.post("/chat/stream")
@router.post("/stream")
async def stream_chat_with_agent(
    req: AgentChatRequest,
    principal: Optional[AuthPrincipal] = Depends(get_optional_user),
):
    """
    Streaming Conversational AI Shopping Agent endpoint.
    Emits Server-Sent Events (SSE) as tokens and tool execution milestones are processed.
    """
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    session_id, effective_user_id = await _resolve_chat_identity(req.session_id, principal)

    async def event_stream():
        try:
            async for chunk in agent_engine.stream_user_turn(
                user_input=req.message,
                session_id=session_id,
                llm_api_key=req.llm_api_key,
                llm_provider=req.llm_provider or "groq",
                model_name=req.model_name,
                ollama_base_url=req.ollama_base_url,
                user_id=effective_user_id,
                voice_mode=bool(req.voice_mode),
                gemini_api_key=req.gemini_api_key,
                openrouter_api_key=req.openrouter_api_key,
                groq_api_key=req.groq_api_key,
                fallback_cascade=req.fallback_cascade
            ):
                event_name = chunk.get("event", "message")
                data_str = json.dumps(chunk.get("data", {}))
                yield f"event: {event_name}\ndata: {data_str}\n\n"
        except Exception:
            logger.exception("Error while streaming agent turn")
            err_data = json.dumps({"error": "An internal error occurred while processing your request."})
            yield f"event: error\ndata: {err_data}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )

@router.get("/sessions/{session_id}")
async def get_agent_session(
    session_id: str,
    principal: AuthPrincipal = Depends(get_current_user),
):
    """Inspect current session state, cart items, and conversation history (owner or merchant/admin only)."""
    session = agent_engine._sessions.get(session_id)
    if session is None:
        session = await agent_engine._load_session_from_db(session_id)
        if session is not None:
            agent_engine._sessions[session_id] = session
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    if session.get("user_id") != principal.user_id and not principal.is_privileged:
        raise HTTPException(status_code=403, detail="Not authorized to view this session.")
    return session

@router.delete("/sessions/{session_id}", response_model=ResetSessionResponse)
async def reset_agent_session(
    session_id: str,
    principal: AuthPrincipal = Depends(get_current_user),
):
    """Reset a conversation session and empty the cart (owner or merchant/admin only)."""
    session = agent_engine._sessions.get(session_id)
    if session is None:
        session = await agent_engine._load_session_from_db(session_id)
    if session is None:
        return ResetSessionResponse(session_id=session_id, status="not_found")
    if session.get("user_id") != principal.user_id and not principal.is_privileged:
        raise HTTPException(status_code=403, detail="Not authorized to reset this session.")
    success = await agent_engine.reset_session_async(session_id)
    return ResetSessionResponse(session_id=session_id, status="reset" if success else "not_found")
