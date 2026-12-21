"""
Autonomous AI Shopping Agent Engine for AgentEcom.
Orchestrated via LangGraph with Ollama, Groq, Gemini, OpenRouter, and Local fallback.

Fixes P1 bottlenecks:
- Bounded LRU `OrderedDict` session store with TTL eviction (no unbounded memory leak).
- Write-through / load-on-miss DB persistence (`agent_sessions` table) for restart survival & multi-replica support.
- Bounded LLM message context window (`MAX_LLM_CONTEXT_MESSAGES`) to cap token cost and latency.
- True streaming via LangGraph `astream_events` (emits immediate metadata + real LLM/node chunks instead of faking 3-word chunks after awaiting full completion).
"""

import json
import logging
import os
import time
import uuid
from collections import OrderedDict
from typing import Dict, Any, List, Optional, Tuple

from langchain_core.messages import HumanMessage, AIMessage, BaseMessage

from agentecom.agent.state import AgentState, ReadabilityMetric
from agentecom.agent.graph import commerce_langgraph_app
from agentecom.config import settings
from agentecom.mcp.server import fastmcp_server

logger = logging.getLogger("agentecom.agent.engine")


class AgentMessage(Dict[str, Any]):
    pass


class AgentResponse(Dict[str, Any]):
    pass


class AutonomousCommerceAgent:
    def __init__(
        self,
        max_sessions: Optional[int] = None,
        session_ttl_seconds: Optional[int] = None,
        max_session_messages: Optional[int] = None,
        max_llm_context_messages: Optional[int] = None,
    ):
        self.max_sessions = max_sessions if max_sessions is not None else getattr(settings, "MAX_AGENT_SESSIONS", 1000)
        self.session_ttl_seconds = (
            session_ttl_seconds if session_ttl_seconds is not None else getattr(settings, "SESSION_TTL_SECONDS", 6 * 3600)
        )
        self.max_session_messages = (
            max_session_messages if max_session_messages is not None else getattr(settings, "MAX_SESSION_MESSAGES", 40)
        )
        self.max_llm_context_messages = (
            max_llm_context_messages
            if max_llm_context_messages is not None
            else getattr(settings, "MAX_LLM_CONTEXT_MESSAGES", 12)
        )
        self._sessions: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

    def _default_session(self, s_id: str) -> Dict[str, Any]:
        now = time.time()
        return {
            "session_id": s_id,
            "messages": [],
            "cart": [],
            "checkout_session": None,
            "order": None,
            "tool_calls_made": [],
            "retrieved_products": [],
            "short_term_memory": {
                "active_product": None,
                "recent_products": [],
                "active_order": None,
                "recent_orders": [],
                "recent_skus": [],
                "recent_queries": [],
                "last_category": None,
                "user_preferences": {},
            },
            "created_at": now,
            "updated_at": now,
        }

    def _evict_expired_and_overflow(self) -> None:
        now = time.time()
        if self.session_ttl_seconds > 0:
            expired_keys = [
                k for k, v in self._sessions.items()
                if (now - float(v.get("updated_at", now))) > self.session_ttl_seconds
            ]
            for k in expired_keys:
                self._sessions.pop(k, None)

        while len(self._sessions) > max(1, self.max_sessions):
            self._sessions.popitem(last=False)

    def get_or_create_session(self, session_id: Optional[str] = None) -> Dict[str, Any]:
        self._evict_expired_and_overflow()
        s_id = session_id or f"agent_sess_{uuid.uuid4().hex[:12]}"
        if s_id in self._sessions:
            self._sessions.move_to_end(s_id)
            self._sessions[s_id]["updated_at"] = time.time()
            return self._sessions[s_id]

        sess = self._default_session(s_id)
        self._sessions[s_id] = sess
        self._evict_expired_and_overflow()
        return sess

    async def _load_session_from_redis(self, session_id: str) -> Optional[Dict[str, Any]]:
        if getattr(settings, "SESSION_BACKEND", "memory_db") != "redis":
            return None
        from agentecom.core.redis_client import get_redis_client
        r = await get_redis_client()
        if r is None:
            return None
        try:
            raw = await r.get(f"agentecom:session:{session_id}")
            if raw:
                data = json.loads(raw)
                data["session_id"] = session_id
                await r.expire(f"agentecom:session:{session_id}", max(60, int(self.session_ttl_seconds)))
                return data
        except Exception as e:
            logger.debug(f"Redis session load failed for {session_id}: {e}")
        return None

    async def _save_session_to_redis(self, session: Dict[str, Any]) -> bool:
        if getattr(settings, "SESSION_BACKEND", "memory_db") != "redis":
            return False
        from agentecom.core.redis_client import get_redis_client
        r = await get_redis_client()
        if r is None:
            return False
        try:
            s_id = session["session_id"]
            trimmed = dict(session)
            if self.max_session_messages > 0 and isinstance(trimmed.get("messages"), list):
                trimmed["messages"] = trimmed["messages"][-self.max_session_messages:]
            ttl = max(60, int(self.session_ttl_seconds))
            await r.setex(f"agentecom:session:{s_id}", ttl, json.dumps(trimmed, default=str))
            return True
        except Exception as e:
            logger.debug(f"Redis session save failed for {session.get('session_id')}: {e}")
            return False

    async def _delete_session_from_redis(self, session_id: str) -> bool:
        if getattr(settings, "SESSION_BACKEND", "memory_db") != "redis":
            return False
        from agentecom.core.redis_client import get_redis_client
        r = await get_redis_client()
        if r is None:
            return False
        try:
            deleted = await r.delete(f"agentecom:session:{session_id}")
            return bool(deleted)
        except Exception as e:
            logger.debug(f"Redis session delete failed for {session_id}: {e}")
            return False

    async def _load_session_from_db(self, session_id: str) -> Optional[Dict[str, Any]]:
        redis_sess = await self._load_session_from_redis(session_id)
        if redis_sess is not None:
            return redis_sess
        try:
            from sqlalchemy import select
            from agentecom.db.database import AsyncSessionLocal
            from agentecom.db.models import AgentSessionRecord

            async with AsyncSessionLocal() as db:
                row = (
                    await db.execute(select(AgentSessionRecord).where(AgentSessionRecord.session_id == session_id))
                ).scalar_one_or_none()
                if row and row.state_json:
                    data = json.loads(row.state_json)
                    data["session_id"] = session_id
                    data.setdefault("user_id", row.user_id)
                    return data
        except Exception as e:
            logger.debug(f"Could not load session {session_id} from DB: {e}")
        return None

    async def _persist_session_to_db(self, session: Dict[str, Any]) -> None:
        # Write hot session state to Redis first (native EXPIRE TTL)
        await self._save_session_to_redis(session)
        try:
            from sqlalchemy import select
            from agentecom.db.database import AsyncSessionLocal
            from agentecom.db.models import AgentSessionRecord

            s_id = session["session_id"]
            payload = json.dumps(session, default=str)
            async with AsyncSessionLocal() as db:
                row = (
                    await db.execute(select(AgentSessionRecord).where(AgentSessionRecord.session_id == s_id))
                ).scalar_one_or_none()
                if row:
                    row.user_id = session.get("user_id") or row.user_id
                    row.state_json = payload
                else:
                    db.add(AgentSessionRecord(
                        session_id=s_id,
                        user_id=session.get("user_id") or "default_shopper",
                        state_json=payload,
                    ))
                await db.commit()
        except Exception as e:
            logger.debug(f"Could not persist session {session.get('session_id')} to DB: {e}")

    async def get_or_load_session(self, session_id: Optional[str] = None) -> Dict[str, Any]:
        """Return session from LRU cache, loading from DB on cache miss."""
        if session_id and session_id not in self._sessions:
            loaded = await self._load_session_from_db(session_id)
            if loaded is not None:
                loaded["updated_at"] = time.time()
                self._sessions[session_id] = loaded
                self._evict_expired_and_overflow()
                return loaded
        return self.get_or_create_session(session_id)

    def reset_session(self, session_id: str) -> bool:
        if session_id in self._sessions:
            del self._sessions[session_id]
            return True
        return False

    async def reset_session_async(self, session_id: str) -> bool:
        existed_mem = self.reset_session(session_id)
        existed_redis = await self._delete_session_from_redis(session_id)
        existed_db = False
        try:
            from sqlalchemy import delete
            from agentecom.db.database import AsyncSessionLocal
            from agentecom.db.models import AgentSessionRecord

            async with AsyncSessionLocal() as db:
                res = await db.execute(delete(AgentSessionRecord).where(AgentSessionRecord.session_id == session_id))
                await db.commit()
                existed_db = bool(res.rowcount)
        except Exception as e:
            logger.debug(f"Could not delete session {session_id} from DB: {e}")
        return existed_mem or existed_redis or existed_db

    def _prepare_turn(
        self,
        session: Dict[str, Any],
        user_input: str,
        llm_provider: Optional[str] = None,
        llm_api_key: Optional[str] = None,
        model_name: Optional[str] = None,
        ollama_base_url: Optional[str] = None,
        user_id: Optional[str] = None,
        voice_mode: bool = False,
        gemini_api_key: Optional[str] = None,
        openrouter_api_key: Optional[str] = None,
        groq_api_key: Optional[str] = None,
        fallback_cascade: Optional[str] = None,
    ) -> Tuple[AgentState, Dict[str, Any], str, str]:
        start_time = time.perf_counter()

        active_provider = (llm_provider or getattr(settings, "DEFAULT_LLM_PROVIDER", "groq") or "groq").lower().strip()
        if active_provider in ["gemini", "google", "google_gemini"]:
            default_model = getattr(settings, "GEMINI_MODEL_NAME", "gemini-1.5-flash")
        elif active_provider in ["openrouter", "open_router"]:
            default_model = getattr(settings, "OPENROUTER_MODEL_NAME", "meta-llama/llama-3.3-70b-instruct")
        elif active_provider in ["ollama", "local_ollama"]:
            default_model = getattr(settings, "OLLAMA_MODEL_NAME", "llama3.2")
        else:
            default_model = getattr(settings, "GROQ_MODEL_NAME", "llama-3.3-70b-versatile")

        active_model = model_name or default_model
        active_ollama_url = ollama_base_url or getattr(settings, "OLLAMA_BASE_URL", "http://localhost:11434")
        active_groq_key = groq_api_key or (llm_api_key if active_provider in ["groq", "cloud"] else None) or getattr(settings, "GROQ_API_KEY", None) or os.getenv("GROQ_API_KEY")
        active_gemini_key = gemini_api_key or (llm_api_key if active_provider in ["gemini", "google"] else None) or getattr(settings, "GEMINI_API_KEY", None) or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        active_openrouter_key = openrouter_api_key or (llm_api_key if active_provider in ["openrouter", "open_router"] else None) or getattr(settings, "OPENROUTER_API_KEY", None) or os.getenv("OPENROUTER_API_KEY")
        active_cascade = fallback_cascade or getattr(settings, "FALLBACK_CASCADE_ORDER", "groq,gemini,openrouter")

        # Bound LLM context window to prevent escalating token cost and context overflows
        recent_history = session["messages"][-self.max_llm_context_messages:] if self.max_llm_context_messages > 0 else []
        history_messages: List[BaseMessage] = []
        for msg in recent_history:
            role = msg.get("role")
            content = msg.get("content", "")
            if role == "user":
                history_messages.append(HumanMessage(content=content))
            elif role == "assistant":
                history_messages.append(AIMessage(content=content))
        history_messages.append(HumanMessage(content=user_input))

        u_id = user_id or session.get("user_id") or "default_shopper"
        session["user_id"] = u_id

        initial_state: AgentState = {
            "messages": history_messages,
            "session_id": session["session_id"],
            "user_id": u_id,
            "user_persona": session.get("user_persona", {}),
            "cart": session.get("cart", []),
            "checkout_session": session.get("checkout_session"),
            "order": session.get("order"),
            "active_return_request": session.get("active_return_request"),
            "tracking_info": session.get("tracking_info"),
            "tool_calls_made": [],
            "retrieved_products": session.get("retrieved_products", []),
            "short_term_memory": session.get("short_term_memory", {
                "active_product": None,
                "recent_skus": [],
                "recent_queries": [],
                "last_category": None,
                "user_preferences": {},
            }),
            "security_flag": None,
            "security_reason": None,
            "requires_human_approval": False,
            "voice_mode": voice_mode,
            "readability": None,
            "provider": active_provider,
            "model_name": active_model,
            "groq_api_key": active_groq_key,
            "gemini_api_key": active_gemini_key,
            "openrouter_api_key": active_openrouter_key,
            "ollama_base_url": active_ollama_url,
            "fallback_cascade": active_cascade,
            "provider_used": None,
            "fallback_active": False,
            "fallback_reason": None,
            "start_time": start_time,
        }

        run_config = {
            "run_name": f"commerce_turn_{session['session_id'][:8]}",
            "tags": ["AgentEcom", active_provider, active_model or "default"],
            "configurable": {
                "user_id": u_id,
                "session_id": session["session_id"],
            },
            "metadata": {
                "session_id": session["session_id"],
                "user_id": u_id,
                "llm_provider": active_provider,
                "model_name": active_model,
                "cart_items_count": len(session.get("cart", [])),
                "has_active_order": bool(session.get("order")),
                "has_active_product": bool((session.get("short_term_memory") or {}).get("active_product")),
            },
        }
        return initial_state, run_config, u_id, active_provider

    def _finalize_turn(
        self,
        session: Dict[str, Any],
        result_state: Dict[str, Any],
        user_input: str,
        u_id: str,
        voice_mode: bool,
    ) -> Dict[str, Any]:
        final_msg = result_state["messages"][-1].content if result_state.get("messages") else "No response generated."

        session["cart"] = result_state.get("cart", [])
        session["checkout_session"] = result_state.get("checkout_session")
        session["order"] = result_state.get("order")
        session["active_return_request"] = result_state.get("active_return_request")
        session["tracking_info"] = result_state.get("tracking_info")
        session["user_persona"] = result_state.get("user_persona", session.get("user_persona", {}))
        session["retrieved_products"] = result_state.get("retrieved_products", session.get("retrieved_products", []))
        session["short_term_memory"] = result_state.get("short_term_memory", session.get("short_term_memory", {}))
        session["messages"].append({"role": "user", "content": user_input})
        session["messages"].append({"role": "assistant", "content": final_msg})
        # Cap retained message history to bound session memory/storage
        if self.max_session_messages > 0 and len(session["messages"]) > self.max_session_messages:
            session["messages"] = session["messages"][-self.max_session_messages:]
        session["updated_at"] = time.time()

        mcp_telemetry = {
            "server": fastmcp_server.name,
            "version": fastmcp_server.version,
            "protocol": "MCP 2024-11-05",
            "tools_registered": len(fastmcp_server._tools),
            "prompts_registered": len(fastmcp_server._prompts),
            "resources_registered": len(fastmcp_server._resources),
        }

        return {
            "reply": final_msg,
            "session_id": session["session_id"],
            "user_id": u_id,
            "user_persona": session["user_persona"],
            "tool_calls_made": result_state.get("tool_calls_made", []),
            "products": result_state.get("retrieved_products", []),
            "cart": session["cart"],
            "checkout_session": session["checkout_session"],
            "order": session["order"],
            "active_return_request": session["active_return_request"],
            "tracking_info": session["tracking_info"],
            "short_term_memory": session["short_term_memory"],
            "fallback_active": bool(result_state.get("fallback_active", False)),
            "fallback_reason": result_state.get("fallback_reason"),
            "provider_used": result_state.get("provider_used") or (result_state.get("readability") or {}).get("llm_provider"),
            "security_flag": result_state.get("security_flag"),
            "requires_human_approval": bool(result_state.get("requires_human_approval", False)),
            "voice_mode": voice_mode,
            "readability": result_state.get("readability", {}),
            "mcp_server_info": mcp_telemetry,
        }

    async def _emit_agent_turn_event(self, response: Dict[str, Any]) -> None:
        """Emit non-blocking token-economy & latency telemetry to Kafka (never logs secrets/PII)."""
        from agentecom.core.kafka_producer import TOPIC_AGENT_TURNS, emit_telemetry_event

        session_id = response.get("session_id") or "unknown"
        await emit_telemetry_event(
            topic=TOPIC_AGENT_TURNS,
            partition_key=session_id,
            event_type="agent.turn.completed",
            aggregate_id=session_id,
            payload={
                "session_id": session_id,
                "user_id": response.get("user_id") or "default_shopper",
                "provider_used": response.get("provider_used"),
                "fallback_active": bool(response.get("fallback_active", False)),
                "fallback_reason": response.get("fallback_reason"),
                "security_flag": response.get("security_flag"),
                "tool_calls_count": len(response.get("tool_calls_made") or []),
                "voice_mode": bool(response.get("voice_mode", False)),
                "readability": response.get("readability") or {},
            },
        )

    async def process_user_turn(
        self,
        user_input: str,
        session_id: Optional[str] = None,
        llm_provider: Optional[str] = None,
        llm_api_key: Optional[str] = None,
        model_name: Optional[str] = None,
        ollama_base_url: Optional[str] = None,
        user_id: Optional[str] = None,
        voice_mode: bool = False,
        gemini_api_key: Optional[str] = None,
        openrouter_api_key: Optional[str] = None,
        groq_api_key: Optional[str] = None,
        fallback_cascade: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Processes a multi-turn user conversation step through the LangGraph workflow."""
        session = await self.get_or_load_session(session_id)
        initial_state, run_config, u_id, _ = self._prepare_turn(
            session=session,
            user_input=user_input,
            llm_provider=llm_provider,
            llm_api_key=llm_api_key,
            model_name=model_name,
            ollama_base_url=ollama_base_url,
            user_id=user_id,
            voice_mode=voice_mode,
            gemini_api_key=gemini_api_key,
            openrouter_api_key=openrouter_api_key,
            groq_api_key=groq_api_key,
            fallback_cascade=fallback_cascade,
        )

        result_state = await commerce_langgraph_app.ainvoke(initial_state, config=run_config)
        response = self._finalize_turn(session, result_state, user_input, u_id, voice_mode)
        await self._persist_session_to_db(session)
        await self._emit_agent_turn_event(response)
        return response

    async def stream_user_turn(self, **kwargs):
        """
        True streaming generator powered by LangGraph `astream_events`:
        - Emits immediate `metadata` event before graph execution (minimal TTFT).
        - Streams `tool` / `status` milestones and real `on_chat_model_stream` token chunks as they arrive.
        - Falls back to emitting the completed reply immediately if the active planner is offline/non-streaming.
        """
        user_input = kwargs.get("user_input", "")
        voice_mode = bool(kwargs.get("voice_mode", False))
        session = await self.get_or_load_session(kwargs.get("session_id"))
        initial_state, run_config, u_id, active_provider = self._prepare_turn(
            session=session,
            user_input=user_input,
            llm_provider=kwargs.get("llm_provider"),
            llm_api_key=kwargs.get("llm_api_key"),
            model_name=kwargs.get("model_name"),
            ollama_base_url=kwargs.get("ollama_base_url"),
            user_id=kwargs.get("user_id"),
            voice_mode=voice_mode,
            gemini_api_key=kwargs.get("gemini_api_key"),
            openrouter_api_key=kwargs.get("openrouter_api_key"),
            groq_api_key=kwargs.get("groq_api_key"),
            fallback_cascade=kwargs.get("fallback_cascade"),
        )

        # Emit initial metadata immediately before running LLM/tools
        yield {
            "event": "metadata",
            "data": {"session_id": session["session_id"], "provider": active_provider, "tools": []},
        }

        emitted_tokens = False
        final_state: Optional[Dict[str, Any]] = None
        async for ev in commerce_langgraph_app.astream_events(initial_state, config=run_config, version="v2"):
            kind = ev.get("event")
            if kind == "on_chat_model_stream":
                chunk = ev.get("data", {}).get("chunk")
                text = getattr(chunk, "content", None) if chunk is not None else None
                if isinstance(text, str) and text:
                    emitted_tokens = True
                    yield {"event": "token", "data": text}
            elif kind == "on_chain_end" and ev.get("name") == "LangGraph":
                output = ev.get("data", {}).get("output")
                if isinstance(output, dict):
                    final_state = output
            elif kind == "on_chain_start":
                node_name = ev.get("name")
                if node_name and node_name not in ("LangGraph", "__start__"):
                    yield {"event": "status", "data": {"node": node_name}}

        if final_state is None:
            final_state = await commerce_langgraph_app.ainvoke(initial_state, config=run_config)

        res = self._finalize_turn(session, final_state, user_input, u_id, voice_mode)
        await self._persist_session_to_db(session)
        await self._emit_agent_turn_event(res)

        if not emitted_tokens and res["reply"]:
            yield {"event": "token", "data": res["reply"]}

        yield {"event": "done", "data": res}


AgentService = AutonomousCommerceAgent
agent_engine = AutonomousCommerceAgent()
