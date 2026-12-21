import enum
import datetime
from sqlalchemy import Column, String, Integer, Float, Boolean, DateTime, Text, ForeignKey, Enum as SQLEnum, Index
from sqlalchemy.orm import relationship
from agentecom.db.database import Base


def utcnow_naive() -> datetime.datetime:
    """Return current UTC timestamp without deprecated datetime.utcnow(), compatible with SQLite DateTime."""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)

class SessionStatus(str, enum.Enum):
    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"

class OrderStatus(str, enum.Enum):
    CONFIRMED = "CONFIRMED"
    PROCESSING = "PROCESSING"
    SHIPPED = "SHIPPED"
    CANCELLED = "CANCELLED"

class Product(Base):
    __tablename__ = "products"

    id = Column(Integer, primary_key=True, index=True)
    sku = Column(String(64), unique=True, index=True, nullable=False)
    name = Column(String(255), nullable=False, index=True)
    description = Column(Text, nullable=False)
    category = Column(String(128), index=True, nullable=False)
    price = Column(Float, nullable=False)
    attributes_json = Column(Text, default="{}")  # JSON string of attributes like size, color, brand
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=utcnow_naive)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive)

    inventory = relationship("Inventory", back_populates="product", uselist=False, cascade="all, delete-orphan")
    embedding = relationship("ProductEmbedding", back_populates="product", uselist=False, cascade="all, delete-orphan")


class Inventory(Base):
    __tablename__ = "inventory"

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), unique=True, nullable=False)
    stock_count = Column(Integer, default=0, nullable=False)
    reserved_count = Column(Integer, default=0, nullable=False)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive)

    product = relationship("Product", back_populates="inventory")

    @property
    def available_count(self) -> int:
        return max(0, self.stock_count - self.reserved_count)


class ProductEmbedding(Base):
    __tablename__ = "product_embeddings"

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), unique=True, nullable=False)
    embedding_json = Column(Text, nullable=False)  # Stored JSON array of float embeddings
    model_version = Column(String(64), default="all-MiniLM-L6-v2")
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive)

    product = relationship("Product", back_populates="embedding")


class CheckoutSession(Base):
    """
    Short-lived, isolated checkout sessions for AI agents.
    Segregated from core orders to avoid polluting order tables with retries or abandoned calls.
    """
    __tablename__ = "checkout_sessions"

    id = Column(String(64), primary_key=True, index=True)  # session_...
    user_id = Column(String(128), index=True, nullable=True, default="default_shopper")
    idempotency_key = Column(String(128), unique=True, index=True, nullable=False)
    cart_json = Column(Text, nullable=False)  # Items array JSON
    total_amount = Column(Float, nullable=False)
    status = Column(SQLEnum(SessionStatus), default=SessionStatus.PENDING, index=True)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=utcnow_naive)
    completed_at = Column(DateTime, nullable=True)


class Order(Base):
    """
    Core permanent order table. Only written when a checkout session is confirmed.
    """
    __tablename__ = "orders"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(String(128), index=True, nullable=True, default="default_shopper")
    order_number = Column(String(64), unique=True, index=True, nullable=False)
    idempotency_key = Column(String(128), unique=True, index=True, nullable=False)
    checkout_session_id = Column(String(64), nullable=False)
    items_json = Column(Text, nullable=False)
    total_amount = Column(Float, nullable=False)
    status = Column(SQLEnum(OrderStatus), default=OrderStatus.CONFIRMED)
    customer_email = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=utcnow_naive)


class ReturnStatus(str, enum.Enum):
    PENDING_REVIEW = "PENDING_REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ShipmentStatus(str, enum.Enum):
    ORDER_PLACED = "ORDER_PLACED"
    PROCESSING = "PROCESSING"
    IN_TRANSIT = "IN_TRANSIT"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
    DELIVERED = "DELIVERED"


class UserProfile(Base):
    """
    Long-term cross-session user persona memory (sizing, brand affinities, allergies, budget).
    """
    __tablename__ = "user_profiles"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(String(128), unique=True, index=True, nullable=False)
    name = Column(String(128), nullable=True)
    sizing_json = Column(Text, default="{}")  # e.g. {"clothing": "M", "shoe": 10}
    brand_affinities_json = Column(Text, default="[]")  # e.g. ["FlexiSpot", "Fellow"]
    preferences_json = Column(Text, default="{}")  # e.g. {"fit": "oversized", "budget_tier": "mid-range"}
    allergies_json = Column(Text, default="[]")  # e.g. ["latex", "wool"]
    created_at = Column(DateTime, default=utcnow_naive)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive)


class ReturnRequest(Base):
    """
    Post-purchase Return Merchandise Authorization (RMA) record.
    """
    __tablename__ = "return_requests"

    id = Column(Integer, primary_key=True, index=True)
    rma_number = Column(String(64), unique=True, index=True, nullable=False)
    order_number = Column(String(64), index=True, nullable=False)
    sku = Column(String(64), nullable=False)
    reason = Column(String(255), nullable=False)
    status = Column(SQLEnum(ReturnStatus), default=ReturnStatus.APPROVED, index=True)
    rma_label_url = Column(String(255), nullable=True)
    is_out_of_policy = Column(Boolean, default=False)
    created_at = Column(DateTime, default=utcnow_naive)


class ShipmentTracking(Base):
    """
    Simulated live courier tracking and delivery timeline.
    """
    __tablename__ = "shipment_trackings"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(String(128), index=True, nullable=True, default="default_shopper")
    order_number = Column(String(64), unique=True, index=True, nullable=False)
    carrier = Column(String(64), default="FedEx Express")
    tracking_number = Column(String(128), unique=True, index=True, nullable=False)
    status = Column(SQLEnum(ShipmentStatus), default=ShipmentStatus.IN_TRANSIT)
    estimated_delivery = Column(String(128), nullable=True)
    current_location = Column(String(128), default="Regional Distribution Center")
    history_json = Column(Text, default="[]")
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive)


class IndexingJobStatus(str, enum.Enum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    DONE = "DONE"
    FAILED = "FAILED"


class IndexingJob(Base):
    """
    Persistent DB-backed indexing job queue shared between API, MCP, and standalone Worker containers.
    Eliminates disconnected in-process asyncio.Queue in multi-container deployments.
    """
    __tablename__ = "indexing_jobs"
    __table_args__ = (
        Index("ix_indexing_jobs_status_created", "status", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    job_type = Column(String(64), nullable=False, index=True)
    payload_json = Column(Text, default="{}", nullable=False)
    status = Column(SQLEnum(IndexingJobStatus), default=IndexingJobStatus.PENDING, nullable=False, index=True)
    attempts = Column(Integer, default=0, nullable=False)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow_naive, nullable=False)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive)


class CacheInvalidationEvent(Base):
    """
    Cross-process cache invalidation event log shared across API, MCP, and Worker replicas.
    """
    __tablename__ = "cache_invalidation_events"

    id = Column(Integer, primary_key=True, index=True)
    tag = Column(String(255), nullable=False, index=True)
    origin = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=utcnow_naive, nullable=False, index=True)


class AgentSessionRecord(Base):
    """
    Persistent store for conversational agent sessions (enables restart survival & multi-replica access).
    """
    __tablename__ = "agent_sessions"

    session_id = Column(String(128), primary_key=True, index=True)
    user_id = Column(String(128), index=True, nullable=False, default="default_shopper")
    state_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, default=utcnow_naive, nullable=False)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive, index=True)


class MCPSSEMessage(Base):
    """
    Cross-process inbox for FastMCP SSE message routing behind a load balancer.
    """
    __tablename__ = "mcp_sse_messages"
    __table_args__ = (
        Index("ix_mcp_sse_session_delivered", "session_id", "delivered"),
    )

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(String(128), nullable=False, index=True)
    payload_json = Column(Text, nullable=False)
    delivered = Column(Boolean, default=False, nullable=False, index=True)
    created_at = Column(DateTime, default=utcnow_naive, nullable=False)


class OutboxStatus(str, enum.Enum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    DEAD = "DEAD"


class OutboxEvent(Base):
    """
    Transactional Outbox table written in the SAME SQL transaction as domain mutations.
    Guarantees at-least-once event delivery to local handlers, Redis, RabbitMQ, or Kafka
    with zero dual-write loss or silent enqueue failures.
    """
    __tablename__ = "outbox_events"
    __table_args__ = (
        Index("ix_outbox_status_available_id", "status", "available_at", "id"),
        {"sqlite_autoincrement": True},
    )

    id = Column(Integer, primary_key=True, index=True)
    aggregate_type = Column(String(64), nullable=False, index=True)  # e.g. 'product', 'order', 'checkout_session'
    aggregate_id = Column(String(128), nullable=False, index=True)   # SKU, order_number, session_id, rma_number
    event_type = Column(String(64), nullable=False, index=True)      # e.g. 'product.created', 'order.confirmed'
    payload_json = Column(Text, nullable=False, default="{}")
    status = Column(SQLEnum(OutboxStatus), default=OutboxStatus.PENDING, nullable=False, index=True)
    attempts = Column(Integer, default=0, nullable=False)
    available_at = Column(DateTime, default=utcnow_naive, nullable=False, index=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow_naive, nullable=False)
    published_at = Column(DateTime, nullable=True)


class ProcessedEvent(Base):
    """
    Consumer idempotency ledger preventing duplicate processing under at-least-once outbox delivery.
    """
    __tablename__ = "processed_events"
    __table_args__ = (
        Index("ix_processed_consumer_event", "consumer_name", "event_id", unique=True),
    )

    id = Column(Integer, primary_key=True, index=True)
    consumer_name = Column(String(64), nullable=False)
    event_id = Column(Integer, nullable=False)
    processed_at = Column(DateTime, default=utcnow_naive, nullable=False)
