"""ORM models. This schema is the contract between every agent in this app.

    User            one row per customer account
    ApiCredential   the customer's own Delta API key, secret sealed at rest
    TradingSettings the customer's execution parameters + kill switch
    WebhookToken    the opaque secret in the customer's TradingView alert URL
    SignalLog       every inbound alert, accepted or not
    OrderLog        every order this platform tried to place

Notes for other modules:

* Timestamps are timezone-aware UTC. Use :func:`utcnow`, never
  ``datetime.utcnow()`` (naive) and never local time.
* Status columns are plain strings; the ``SignalStatus`` / ``OrderStatus``
  string enums below are the vocabulary. Both ``SignalStatus.EXECUTED`` and
  ``"executed"`` compare and store identically.
* Idempotency is enforced by the database, not by application logic: see
  ``uq_signal_logs_user_idempotency``. A duplicate insert raises
  ``sqlalchemy.exc.IntegrityError`` even under a race between two concurrent
  webhook deliveries. Catch it and treat it as "already handled".
"""

import enum
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from .crypto import mask_secret
from .db import Base
from .security import normalize_email
from .settings import DEFAULT_DELTA_BASE_URL, is_live_host, normalize_base_url

__all__ = [
    "utcnow",
    "SignalStatus",
    "OrderStatus",
    "User",
    "ApiCredential",
    "TradingSettings",
    "WebhookToken",
    "SignalLog",
    "OrderLog",
    "DEFAULT_SYMBOL",
    "MAX_RAW_PAYLOAD_CHARS",
]

#: Delta India testnet lists BTCUSD. BTCUSDT does NOT exist there.
DEFAULT_SYMBOL = "BTCUSD"

#: TradingView alert bodies are small; anything larger is abuse or a bug.
MAX_RAW_PAYLOAD_CHARS = 20_000


def utcnow() -> datetime:
    """Timezone-aware current UTC time (the default for every timestamp)."""
    return datetime.now(timezone.utc)


class SignalStatus(enum.StrEnum):
    """Lifecycle of an inbound webhook alert."""

    RECEIVED = "received"          # parsed, not yet acted on
    DUPLICATE = "duplicate"        # same idempotency key already handled
    REJECTED = "rejected"          # bad token / bad payload / unknown signal
    DISABLED = "disabled"          # kill switch: trading_enabled is False
    BLOCKED = "blocked"            # would breach max_position_size, or no credential
    EXECUTED = "executed"          # order accepted by Delta
    FAILED = "failed"              # order attempted and Delta refused it


class OrderStatus(enum.StrEnum):
    """Outcome of a single order attempt."""

    PLACED = "placed"              # Delta accepted the order
    FAILED = "failed"              # Delta rejected it or the call errored
    CANCELLED = "cancelled"


class User(Base):
    """A customer account. Owns credentials, settings, tokens and logs."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    credentials: Mapped[List["ApiCredential"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        order_by="ApiCredential.id.desc()",
        lazy="selectin",
    )
    trading_settings: Mapped[Optional["TradingSettings"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", uselist=False, lazy="selectin"
    )
    webhook_tokens: Mapped[List["WebhookToken"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        order_by="WebhookToken.id.desc()",
        lazy="selectin",
    )
    signals: Mapped[List["SignalLog"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", lazy="noload"
    )
    orders: Mapped[List["OrderLog"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", lazy="noload"
    )

    @validates("email")
    def _normalize_email(self, _key: str, value: str) -> str:
        """Guarantee the lowercase invariant no matter which router writes it."""
        return normalize_email(value)

    @property
    def active_credential(self) -> Optional["ApiCredential"]:
        """The credential this user trades with.

        v1 keeps exactly one live credential per user; ``credentials`` is
        ordered newest-first, so the newest row wins. Saving a new key
        supersedes the old one.
        """
        return self.credentials[0] if self.credentials else None

    @property
    def active_webhook_token(self) -> Optional["WebhookToken"]:
        """The newest active webhook token, or ``None`` if the user has none."""
        for token in self.webhook_tokens:
            if token.is_active:
                return token
        return None

    def __repr__(self) -> str:
        return f"<User id={self.id} email={self.email!r}>"


class ApiCredential(Base):
    """A customer's own Delta Exchange API key.

    ``api_secret_encrypted`` holds Fernet ciphertext. The plaintext exists only
    for the duration of an order call - decrypt with
    ``webapp.crypto.decrypt_secret`` and never store, log or render it.

    Delta keys are HOST-SPECIFIC and IP-WHITELISTED, so ``base_url`` is part of
    the credential, and ``last_error`` exists to surface
    ``ip_not_whitelisted_for_api_key`` (whose body carries the client_ip the
    user must whitelist), ``invalid_api_key`` (key belongs to another host) and
    ``expired_signature`` (server clock skew) back to the user by name.
    """

    __tablename__ = "api_credentials"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    label: Mapped[str] = mapped_column(String(120), default="Delta API key", nullable=False)
    base_url: Mapped[str] = mapped_column(
        String(255), default=DEFAULT_DELTA_BASE_URL, nullable=False
    )
    api_key: Mapped[str] = mapped_column(String(255), nullable=False)
    api_secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    verified_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="credentials")

    @validates("base_url")
    def _normalize_base_url(self, _key: str, value: Optional[str]) -> str:
        return normalize_base_url(value)

    @property
    def api_key_masked(self) -> str:
        """Safe for templates and logs. The SECRET is never rendered at all."""
        return mask_secret(self.api_key)

    @property
    def is_live(self) -> bool:
        """True when this credential points at a real-money Delta host."""
        return is_live_host(self.base_url)

    @property
    def is_verified(self) -> bool:
        return self.verified_at is not None

    def __repr__(self) -> str:
        return (
            f"<ApiCredential id={self.id} user_id={self.user_id} "
            f"host={self.base_url!r} key={self.api_key_masked}>"
        )


class TradingSettings(Base):
    """Per-user execution parameters. One row per user.

    ``trading_enabled`` is the KILL SWITCH and defaults to ``False``: a brand
    new account cannot place an order until the user deliberately turns it on.
    """

    __tablename__ = "trading_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True, nullable=False
    )
    symbol: Mapped[str] = mapped_column(String(40), default=DEFAULT_SYMBOL, nullable=False)
    position_size: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    order_type: Mapped[str] = mapped_column(String(20), default="MARKET", nullable=False)
    max_position_size: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    trading_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="trading_settings")

    @validates("symbol")
    def _normalize_symbol(self, _key: str, value: Optional[str]) -> str:
        return (value or DEFAULT_SYMBOL).strip().upper() or DEFAULT_SYMBOL

    @validates("order_type")
    def _normalize_order_type(self, _key: str, value: Optional[str]) -> str:
        """Keep the BUY/SELL + LIMIT/MARKET vocabulary DeltaExchangeAPI expects."""
        token = (value or "MARKET").strip().upper()
        return token if token in {"MARKET", "LIMIT"} else "MARKET"

    def __repr__(self) -> str:
        return (
            f"<TradingSettings user_id={self.user_id} symbol={self.symbol!r} "
            f"size={self.position_size} enabled={self.trading_enabled}>"
        )


class WebhookToken(Base):
    """The opaque secret in ``{WEBAPP_BASE_URL}/hook/{token}``.

    Generated with ``secrets.token_urlsafe(32)``, compared in constant time, and
    rotatable: deactivate the old row and insert a new one so an old TradingView
    alert stops working immediately.
    """

    __tablename__ = "webhook_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    token: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    last_used_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    user: Mapped["User"] = relationship(back_populates="webhook_tokens")

    @property
    def token_masked(self) -> str:
        return mask_secret(self.token, keep=6)

    def __repr__(self) -> str:
        return (
            f"<WebhookToken id={self.id} user_id={self.user_id} "
            f"token={self.token_masked} active={self.is_active}>"
        )


class SignalLog(Base):
    """Every inbound alert, whether or not it produced an order.

    The ``(user_id, idempotency_key)`` unique constraint is what makes the
    webhook idempotent at the DATABASE level. SQL treats NULLs as distinct, so
    alerts that carry no key are all accepted and never deduplicated - which is
    the behaviour we want, since there is nothing to dedupe on.
    """

    __tablename__ = "signal_logs"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_signal_logs_user_idempotency"),
        Index("ix_signal_logs_user_received", "user_id", "received_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True, nullable=False
    )
    source_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    raw_payload: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    signal: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    symbol: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(191), index=True, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), default=SignalStatus.RECEIVED, index=True, nullable=False
    )
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    user: Mapped["User"] = relationship(back_populates="signals")
    orders: Mapped[List["OrderLog"]] = relationship(
        back_populates="signal_log", cascade="all, delete-orphan", lazy="selectin"
    )

    @validates("raw_payload")
    def _cap_payload(self, _key: str, value: Optional[str]) -> Optional[str]:
        """Never let an oversized alert body bloat the table."""
        if value is None:
            return None
        text = str(value)
        if len(text) <= MAX_RAW_PAYLOAD_CHARS:
            return text
        return text[:MAX_RAW_PAYLOAD_CHARS] + "...[truncated]"

    @validates("status")
    def _coerce_status(self, _key: str, value) -> str:
        return str(value) if value is not None else str(SignalStatus.RECEIVED)

    @validates("signal", "symbol")
    def _upper(self, _key: str, value: Optional[str]) -> Optional[str]:
        return value.strip().upper() if isinstance(value, str) and value.strip() else None

    @property
    def was_traded(self) -> bool:
        return self.status == SignalStatus.EXECUTED

    def __repr__(self) -> str:
        return (
            f"<SignalLog id={self.id} user_id={self.user_id} "
            f"signal={self.signal!r} status={self.status!r}>"
        )


class OrderLog(Base):
    """One order this platform tried to place on the customer's behalf.

    ``raw_response`` is the JSON Delta returned (or the error text). It is an
    audit trail the user can read, so it must never contain credentials.
    """

    __tablename__ = "order_logs"
    __table_args__ = (Index("ix_order_logs_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    signal_log_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("signal_logs.id", ondelete="SET NULL"), index=True, nullable=True
    )
    exchange_order_id: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    side: Mapped[str] = mapped_column(String(10), nullable=False)
    order_type: Mapped[str] = mapped_column(String(20), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default=OrderStatus.PLACED, nullable=False)
    raw_response: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True, nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="orders")
    signal_log: Mapped[Optional["SignalLog"]] = relationship(back_populates="orders")

    @validates("side")
    def _normalize_side(self, _key: str, value: Optional[str]) -> str:
        """DeltaExchangeAPI.place_order takes BUY / SELL and translates internally."""
        return (value or "").strip().upper()

    @validates("order_type")
    def _normalize_order_type(self, _key: str, value: Optional[str]) -> str:
        return (value or "MARKET").strip().upper()

    @validates("status", "exchange_order_id")
    def _coerce_str(self, _key: str, value):
        return None if value is None else str(value)

    @validates("raw_response")
    def _cap_response(self, _key: str, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        text = str(value)
        return text if len(text) <= MAX_RAW_PAYLOAD_CHARS else text[:MAX_RAW_PAYLOAD_CHARS] + "...[truncated]"

    @property
    def succeeded(self) -> bool:
        return self.status == OrderStatus.PLACED

    def __repr__(self) -> str:
        return (
            f"<OrderLog id={self.id} user_id={self.user_id} {self.side} "
            f"{self.size} {self.order_type} status={self.status!r}>"
        )
