"""
Short-Lived, Idempotent, Isolated Checkout Session Engine.

Fixes P2 data-integrity & concurrency bugs:
- Eliminates inventory overselling via atomic conditional UPDATEs (and FOR UPDATE row locks on Postgres/MySQL).
- Reserves stock (`reserved_count`) during `create_checkout_session` and releases reservations on expiration.
- Deducts `stock_count` and releases `reserved_count` atomically on `confirm_checkout` (or checks
  `available_count` for legacy unreserved sessions).
- Invalidates cache strictly AFTER `await db.commit()` succeeds (never pre-commit).
- Handles concurrent duplicate `idempotency_key` races via `IntegrityError` rollback + refetch.
- Explicit transaction rollback on any failure.
- Replaces deprecated `datetime.datetime.utcnow()` with `utcnow_naive()`.
"""

import datetime
import json
import logging
import uuid
from typing import Dict, Any, List, Optional, Tuple

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agentecom.config import settings
from agentecom.core.cache import cache
from agentecom.core.outbox import enqueue_outbox_event
from agentecom.db.models import (
    CheckoutSession,
    SessionStatus,
    Order,
    OrderStatus,
    Product,
    Inventory,
    utcnow_naive,
)

logger = logging.getLogger("agentecom.checkout")


class CheckoutError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _supports_for_update(db: AsyncSession) -> bool:
    bind = db.get_bind()
    return bind is not None and bind.dialect.name != "sqlite"


async def _redis_idempotency_get(scope: str, key: str) -> Optional[str]:
    from agentecom.core.redis_client import get_redis_client
    r = await get_redis_client()
    if r is None:
        return None
    try:
        val = await r.get(f"idem:{scope}:{key}")
        return str(val) if val else None
    except Exception:
        return None


async def _redis_idempotency_set_nx(scope: str, key: str, result_ref: str) -> bool:
    from agentecom.core.redis_client import get_redis_client
    r = await get_redis_client()
    if r is None:
        return True
    ttl = max(60, int(getattr(settings, "IDEMPOTENCY_REDIS_TTL_SECONDS", 900)))
    try:
        res = await r.set(f"idem:{scope}:{key}", result_ref, nx=True, ex=ttl)
        return bool(res)
    except Exception:
        return True


class CheckoutManager:
    """
    Manages transient checkout sessions with atomic stock reservations
    and converts confirmed sessions to permanent orders.
    """

    async def _release_session_reservations(self, db: AsyncSession, session: CheckoutSession) -> List[str]:
        """Release reserved stock for a PENDING session transitioning to EXPIRED/CANCELLED."""
        released_skus: List[str] = []
        try:
            items = json.loads(session.cart_json or "[]")
        except Exception:
            return released_skus

        now = utcnow_naive()
        for item in items:
            if not item.get("reserved"):
                continue
            p_id = item.get("product_id")
            qty = int(item.get("quantity", 0))
            if not p_id or qty <= 0:
                continue
            # Clamp release safely to never drive reserved_count negative
            await db.execute(
                update(Inventory)
                .where(Inventory.product_id == p_id, Inventory.reserved_count >= qty)
                .values(reserved_count=Inventory.reserved_count - qty, updated_at=now)
            )
            if item.get("sku"):
                released_skus.append(item["sku"])
        return released_skus

    async def sweep_expired_sessions(self, db: AsyncSession, limit: int = 100) -> int:
        """
        Mark expired PENDING checkout sessions as EXPIRED and release their reserved inventory.
        Safe to invoke periodically from the background worker or on-demand.
        """
        now = utcnow_naive()
        stmt = (
            select(CheckoutSession)
            .where(
                CheckoutSession.status == SessionStatus.PENDING,
                CheckoutSession.expires_at < now,
            )
            .limit(limit)
        )
        if _supports_for_update(db):
            stmt = stmt.with_for_update(skip_locked=True)

        expired_sessions = (await db.execute(stmt)).scalars().all()
        if not expired_sessions:
            return 0

        released_skus: List[str] = []
        swept = 0
        for sess in expired_sessions:
            upd = await db.execute(
                update(CheckoutSession)
                .where(
                    CheckoutSession.id == sess.id,
                    CheckoutSession.status == SessionStatus.PENDING,
                )
                .values(status=SessionStatus.EXPIRED)
            )
            if upd.rowcount:
                rel_skus = await self._release_session_reservations(db, sess)
                released_skus.extend(rel_skus)
                enqueue_outbox_event(
                    db=db,
                    aggregate_type="checkout_session",
                    aggregate_id=sess.id,
                    event_type="checkout.expired",
                    payload={"session_id": sess.id, "user_id": sess.user_id, "skus": rel_skus},
                )
                if rel_skus:
                    enqueue_outbox_event(
                        db=db,
                        aggregate_type="checkout_session",
                        aggregate_id=sess.id,
                        event_type="cache.invalidate",
                        payload={"skus": rel_skus},
                    )
                swept += 1

        if swept:
            await db.commit()
            for sku in set(released_skus):
                await cache.invalidate_sku(sku)
        return swept

    async def expire_session_by_id(self, db: AsyncSession, session_id: str) -> bool:
        """
        Expire a single PENDING checkout session (triggered by delayed `checkout.expire_due` outbox event).
        Idempotent: returns False if already completed/expired/missing or not yet due.
        """
        now = utcnow_naive()
        sess = (
            await db.execute(select(CheckoutSession).where(CheckoutSession.id == session_id))
        ).scalar_one_or_none()
        if not sess or sess.status != SessionStatus.PENDING or sess.expires_at >= now:
            return False

        upd = await db.execute(
            update(CheckoutSession)
            .where(CheckoutSession.id == session_id, CheckoutSession.status == SessionStatus.PENDING)
            .values(status=SessionStatus.EXPIRED)
        )
        if not upd.rowcount:
            await db.rollback()
            return False

        rel_skus = await self._release_session_reservations(db, sess)
        enqueue_outbox_event(
            db=db,
            aggregate_type="checkout_session",
            aggregate_id=sess.id,
            event_type="checkout.expired",
            payload={"session_id": sess.id, "user_id": sess.user_id, "skus": rel_skus},
        )
        if rel_skus:
            enqueue_outbox_event(
                db=db,
                aggregate_type="checkout_session",
                aggregate_id=sess.id,
                event_type="cache.invalidate",
                payload={"skus": rel_skus},
            )
        await db.commit()
        for sku in set(rel_skus):
            await cache.invalidate_sku(sku)
        return True

    async def create_checkout_session(
        self,
        db: AsyncSession,
        items: List[Dict[str, Any]],
        idempotency_key: str,
        ttl_minutes: Optional[int] = None,
        user_id: Optional[str] = "default_shopper",
    ) -> Tuple[CheckoutSession, bool]:
        """
        Create a short-lived checkout session and atomically reserve inventory.
        Returns (session, is_created).
        """
        now = utcnow_naive()

        # 1. Check if session with idempotency key already exists
        existing = (
            await db.execute(select(CheckoutSession).where(CheckoutSession.idempotency_key == idempotency_key))
        ).scalar_one_or_none()

        if existing:
            if existing.expires_at < now and existing.status == SessionStatus.PENDING:
                upd = await db.execute(
                    update(CheckoutSession)
                    .where(
                        CheckoutSession.id == existing.id,
                        CheckoutSession.status == SessionStatus.PENDING,
                    )
                    .values(status=SessionStatus.EXPIRED)
                )
                released = await self._release_session_reservations(db, existing) if upd.rowcount else []
                if upd.rowcount:
                    enqueue_outbox_event(
                        db=db,
                        aggregate_type="checkout_session",
                        aggregate_id=existing.id,
                        event_type="checkout.expired",
                        payload={"session_id": existing.id, "user_id": existing.user_id, "skus": released},
                    )
                    if released:
                        enqueue_outbox_event(
                            db=db,
                            aggregate_type="checkout_session",
                            aggregate_id=existing.id,
                            event_type="cache.invalidate",
                            payload={"skus": released},
                        )
                await db.commit()
                for sku in set(released):
                    await cache.invalidate_sku(sku)
                raise CheckoutError("Previous checkout session for this idempotency key has expired.", 410)
            return existing, False

        # 2. Normalize items
        if isinstance(items, dict):
            items = [items] if "sku" in items else [{"sku": k, "quantity": v} for k, v in items.items()]
        elif isinstance(items, list):
            normalized = []
            for it in items:
                if isinstance(it, dict):
                    if "sku" in it:
                        normalized.append(it)
                    else:
                        for k, v in it.items():
                            normalized.append({"sku": k, "quantity": v})
                elif isinstance(it, str):
                    normalized.append({"sku": it, "quantity": 1})
            items = normalized

        if not items:
            raise CheckoutError("Cart is empty.", 400)

        # 3. Validate products and atomically reserve stock inside one transaction
        total_amount = 0.0
        validated_items: List[Dict[str, Any]] = []
        reserved_skus: List[str] = []

        try:
            for item in items:
                sku = item.get("sku")
                quantity = int(item.get("quantity", 1))
                if quantity <= 0:
                    raise CheckoutError(f"Invalid quantity {quantity} for SKU {sku}", 400)

                product = (
                    await db.execute(select(Product).where(Product.sku == sku, Product.is_active == True))
                ).scalar_one_or_none()
                if not product:
                    raise CheckoutError(f"Product with SKU '{sku}' not found or inactive.", 404)

                # Atomic conditional reservation: prevents concurrent overselling
                reserve_stmt = (
                    update(Inventory)
                    .where(
                        Inventory.product_id == product.id,
                        (Inventory.stock_count - Inventory.reserved_count) >= quantity,
                    )
                    .values(
                        reserved_count=Inventory.reserved_count + quantity,
                        updated_at=now,
                    )
                )
                reserve_res = await db.execute(reserve_stmt)
                if reserve_res.rowcount == 0:
                    inv = (
                        await db.execute(select(Inventory).where(Inventory.product_id == product.id))
                    ).scalar_one_or_none()
                    avail = inv.available_count if inv else 0
                    raise CheckoutError(
                        f"Insufficient stock for SKU '{sku}'. Requested: {quantity}, Available: {avail}",
                        409,
                    )

                item_total = round(product.price * quantity, 2)
                total_amount += item_total
                reserved_skus.append(product.sku)
                validated_items.append({
                    "product_id": product.id,
                    "sku": product.sku,
                    "name": product.name,
                    "unit_price": product.price,
                    "quantity": quantity,
                    "item_total": item_total,
                    "reserved": True,
                })

            ttl = ttl_minutes or settings.CHECKOUT_SESSION_TTL_MINUTES
            session_id = f"cs_{uuid.uuid4().hex[:16]}"
            expires_at = now + datetime.timedelta(minutes=ttl)

            session = CheckoutSession(
                id=session_id,
                user_id=user_id or "default_shopper",
                idempotency_key=idempotency_key,
                cart_json=json.dumps(validated_items),
                total_amount=round(total_amount, 2),
                status=SessionStatus.PENDING,
                expires_at=expires_at,
                created_at=now,
            )
            db.add(session)
            # Transactional outbox: emit checkout.created, delayed expiry, and cache invalidation atomically
            enqueue_outbox_event(
                db=db,
                aggregate_type="checkout_session",
                aggregate_id=session_id,
                event_type="checkout.created",
                payload={
                    "session_id": session_id,
                    "user_id": session.user_id,
                    "total_amount": session.total_amount,
                    "skus": list(set(reserved_skus)),
                },
            )
            enqueue_outbox_event(
                db=db,
                aggregate_type="checkout_session",
                aggregate_id=session_id,
                event_type="checkout.expire_due",
                payload={"session_id": session_id},
                delay_seconds=float(ttl) * 60.0,
            )
            enqueue_outbox_event(
                db=db,
                aggregate_type="checkout_session",
                aggregate_id=session_id,
                event_type="cache.invalidate",
                payload={"skus": list(set(reserved_skus))},
            )
            await db.commit()
            await db.refresh(session)
        except IntegrityError:
            # Concurrent request won the race with the same idempotency_key
            await db.rollback()
            winner = (
                await db.execute(select(CheckoutSession).where(CheckoutSession.idempotency_key == idempotency_key))
            ).scalar_one_or_none()
            if winner:
                return winner, False
            raise CheckoutError("Concurrent checkout conflict. Please retry.", 409)
        except Exception:
            await db.rollback()
            raise

        # Post-commit cache invalidation + fast Redis idempotency marker
        await _redis_idempotency_set_nx("checkout_session", idempotency_key, session.id)
        for sku in set(reserved_skus):
            await cache.invalidate_sku(sku)

        return session, True

    async def confirm_checkout(
        self,
        db: AsyncSession,
        session_id: str,
        idempotency_key: str,
        customer_email: Optional[str] = "agent-checkout@agentecom.internal",
        user_id: Optional[str] = None,
    ) -> Tuple[Order, bool]:
        """
        Confirm an isolated checkout session and promote to a permanent Order atomically.
        Guaranteed idempotent and oversell-safe under concurrent confirms.
        """
        now = utcnow_naive()

        # 1. Check if Order with idempotency key already exists
        existing_order = (
            await db.execute(select(Order).where(Order.idempotency_key == idempotency_key))
        ).scalar_one_or_none()
        if existing_order:
            if user_id and existing_order.user_id and existing_order.user_id != user_id:
                raise CheckoutError("Unauthorized: Order belongs to another user account.", 403)
            return existing_order, False

        # 2. Retrieve Checkout Session (FOR UPDATE when supported)
        sess_stmt = select(CheckoutSession).where(CheckoutSession.id == session_id)
        if _supports_for_update(db):
            sess_stmt = sess_stmt.with_for_update()
        session = (await db.execute(sess_stmt)).scalar_one_or_none()

        if not session:
            raise CheckoutError(f"Checkout session '{session_id}' not found.", 404)

        if user_id and session.user_id and session.user_id != user_id:
            raise CheckoutError("Unauthorized: Checkout session belongs to another user account.", 403)

        if session.status == SessionStatus.COMPLETED:
            ord_obj = (
                await db.execute(select(Order).where(Order.checkout_session_id == session_id))
            ).scalar_one_or_none()
            if ord_obj:
                return ord_obj, False
            raise CheckoutError("Checkout session has already been completed.", 409)

        if session.status == SessionStatus.EXPIRED or session.expires_at < now:
            if session.status == SessionStatus.PENDING:
                upd = await db.execute(
                    update(CheckoutSession)
                    .where(
                        CheckoutSession.id == session.id,
                        CheckoutSession.status == SessionStatus.PENDING,
                    )
                    .values(status=SessionStatus.EXPIRED)
                )
                released = await self._release_session_reservations(db, session) if upd.rowcount else []
                if upd.rowcount:
                    enqueue_outbox_event(
                        db=db,
                        aggregate_type="checkout_session",
                        aggregate_id=session.id,
                        event_type="checkout.expired",
                        payload={"session_id": session.id, "user_id": session.user_id, "skus": released},
                    )
                    if released:
                        enqueue_outbox_event(
                            db=db,
                            aggregate_type="checkout_session",
                            aggregate_id=session.id,
                            event_type="cache.invalidate",
                            payload={"skus": released},
                        )
                await db.commit()
                for sku in set(released):
                    await cache.invalidate_sku(sku)
            raise CheckoutError("Checkout session has expired. Create a new session.", 410)

        # 3. Atomically transition session PENDING -> COMPLETED and deduct inventory
        deducted_skus: List[str] = []
        try:
            sess_upd = await db.execute(
                update(CheckoutSession)
                .where(
                    CheckoutSession.id == session_id,
                    CheckoutSession.status == SessionStatus.PENDING,
                )
                .values(status=SessionStatus.COMPLETED, completed_at=now)
            )
            if sess_upd.rowcount == 0:
                await db.rollback()
                ord_obj = (
                    await db.execute(select(Order).where(Order.checkout_session_id == session_id))
                ).scalar_one_or_none()
                if ord_obj:
                    return ord_obj, False
                raise CheckoutError("Checkout session is no longer pending.", 409)

            items = json.loads(session.cart_json)
            for item in items:
                p_id = item["product_id"]
                qty = int(item["quantity"])
                is_reserved = bool(item.get("reserved", False))

                if is_reserved:
                    # Session holds reservation: atomically convert reserved -> deducted
                    inv_upd = await db.execute(
                        update(Inventory)
                        .where(
                            Inventory.product_id == p_id,
                            Inventory.stock_count >= qty,
                            Inventory.reserved_count >= qty,
                        )
                        .values(
                            stock_count=Inventory.stock_count - qty,
                            reserved_count=Inventory.reserved_count - qty,
                            updated_at=now,
                        )
                    )
                else:
                    # Legacy unreserved session: must check available_count (stock_count - reserved_count)
                    inv_upd = await db.execute(
                        update(Inventory)
                        .where(
                            Inventory.product_id == p_id,
                            (Inventory.stock_count - Inventory.reserved_count) >= qty,
                        )
                        .values(
                            stock_count=Inventory.stock_count - qty,
                            updated_at=now,
                        )
                    )

                if inv_upd.rowcount == 0:
                    raise CheckoutError(
                        f"Stock shortage for SKU '{item['sku']}' during finalization.",
                        409,
                    )
                deducted_skus.append(item["sku"])

            # 4. Create Core Permanent Order
            order_number = f"ORD-{now.strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
            order = Order(
                order_number=order_number,
                user_id=user_id or session.user_id or "default_shopper",
                idempotency_key=idempotency_key,
                checkout_session_id=session.id,
                items_json=session.cart_json,
                total_amount=session.total_amount,
                status=OrderStatus.CONFIRMED,
                customer_email=customer_email,
                created_at=now,
            )
            db.add(order)
            # Transactional outbox: atomic order.confirmed + cache.invalidate with order & stock deduction
            enqueue_outbox_event(
                db=db,
                aggregate_type="order",
                aggregate_id=order_number,
                event_type="order.confirmed",
                payload={
                    "order_number": order_number,
                    "user_id": order.user_id,
                    "checkout_session_id": session.id,
                    "total_amount": order.total_amount,
                    "customer_email": customer_email,
                    "skus": list(set(deducted_skus)),
                },
            )
            enqueue_outbox_event(
                db=db,
                aggregate_type="order",
                aggregate_id=order_number,
                event_type="cache.invalidate",
                payload={"skus": list(set(deducted_skus))},
            )
            await db.commit()
            await db.refresh(order)
        except IntegrityError:
            # Concurrent duplicate idempotency_key race -> rollback and return winning order
            await db.rollback()
            winner = (
                await db.execute(select(Order).where(Order.idempotency_key == idempotency_key))
            ).scalar_one_or_none()
            if winner:
                if user_id and winner.user_id and winner.user_id != user_id:
                    raise CheckoutError("Unauthorized: Order belongs to another user account.", 403)
                return winner, False
            raise CheckoutError("Concurrent order confirmation conflict. Please retry.", 409)
        except Exception:
            await db.rollback()
            raise

        # Post-commit cache invalidation + fast Redis idempotency marker
        await _redis_idempotency_set_nx("checkout_confirm", idempotency_key, order.order_number)
        for sku in set(deducted_skus):
            await cache.invalidate_sku(sku)

        return order, True


checkout_manager = CheckoutManager()
