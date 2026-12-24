import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Literal, Optional
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from payments import PaymentProviderError, StripeGateway, verify_stripe_webhook


logger = logging.getLogger(__name__)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Datetime must include a timezone.")
    return parsed.astimezone(timezone.utc)


def return_deadline(value: str, cutoff_days: int) -> datetime:
    starts_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    deadline_date = starts_at.date() - timedelta(days=cutoff_days)
    return datetime.combine(deadline_date, time.max, starts_at.tzinfo).astimezone(timezone.utc)


def validate_event_image(value: Optional[str]) -> Optional[str]:
    if value is None or value == "":
        return value
    if (
        not value.startswith("/assets/events/")
        or any(part in (".", "..") for part in value.split("/"))
        or not re.fullmatch(r"/assets/events/[A-Za-z0-9_./-]+\.(?:jpg|jpeg|png|webp|avif)", value, re.I)
    ):
        raise ValueError("Event images must use a local /assets/events/ path.")
    return value


class ZoneInput(BaseModel):
    id: str = Field(..., min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    name: str = Field(..., min_length=1, max_length=120)
    price_cents: int = Field(..., ge=1, le=100_000_000)
    capacity: int = Field(..., ge=1, le=1_000_000)


class EventInput(BaseModel):
    id: str = Field(..., min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    name: str = Field(..., min_length=1, max_length=200)
    artists: List[str] = Field(default_factory=list, max_length=10)
    description: str = Field("", max_length=2000)
    venue_name: str = Field("", max_length=200)
    venue_model: Literal["rajmangala", "impact", "arena"] = "arena"
    category: str = Field("Concert", min_length=1, max_length=80)
    featured: bool = False
    cover_image: str = Field("", max_length=300)
    gallery_images: List[str] = Field(default_factory=list, max_length=8)
    seat_map_image: str = Field("", max_length=300)
    starts_at: str
    return_cutoff_days: int = Field(5, ge=0, le=365)
    refund_basis_points: int = Field(8000, ge=0, le=10000)
    zones: List[ZoneInput] = Field(..., min_items=1, max_items=100)

    @field_validator("artists")
    @classmethod
    def clean_artists(cls, values: List[str]) -> List[str]:
        clean = [artist.strip() for artist in values]
        if any(not artist or len(artist) > 120 for artist in clean):
            raise ValueError("Artist names must contain 1 to 120 characters.")
        return clean

    @field_validator("cover_image", "seat_map_image")
    @classmethod
    def validate_images(cls, value: str) -> str:
        return validate_event_image(value) or ""

    @field_validator("gallery_images")
    @classmethod
    def validate_gallery_images(cls, values: List[str]) -> List[str]:
        return [validate_event_image(value) or "" for value in values]

    @field_validator("starts_at")
    @classmethod
    def starts_at_must_have_timezone(cls, value: str) -> str:
        parse_datetime(value)
        return value

    @field_validator("zones")
    @classmethod
    def zone_ids_must_be_unique(cls, value: List[ZoneInput]) -> List[ZoneInput]:
        ids = [zone.id for zone in value]
        if len(ids) != len(set(ids)):
            raise ValueError("Zone IDs must be unique within an event.")
        return value


class EventMetadataInput(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    artists: Optional[List[str]] = Field(default=None, max_length=10)
    description: Optional[str] = Field(default=None, max_length=2000)
    venue_name: Optional[str] = Field(default=None, max_length=200)
    venue_model: Optional[Literal["rajmangala", "impact", "arena"]] = None
    category: Optional[str] = Field(default=None, min_length=1, max_length=80)
    featured: Optional[bool] = None
    cover_image: Optional[str] = Field(default=None, max_length=300)
    gallery_images: Optional[List[str]] = Field(default=None, max_length=8)
    seat_map_image: Optional[str] = Field(default=None, max_length=300)

    @field_validator("artists")
    @classmethod
    def clean_artists(cls, values: Optional[List[str]]) -> Optional[List[str]]:
        if values is None:
            return values
        clean = [artist.strip() for artist in values]
        if any(not artist or len(artist) > 120 for artist in clean):
            raise ValueError("Artist names must contain 1 to 120 characters.")
        return clean

    @field_validator("cover_image", "seat_map_image")
    @classmethod
    def validate_images(cls, value: Optional[str]) -> Optional[str]:
        return validate_event_image(value)

    @field_validator("gallery_images")
    @classmethod
    def validate_gallery_images(cls, values: Optional[List[str]]) -> Optional[List[str]]:
        if values is None:
            return values
        return [validate_event_image(value) or "" for value in values]


class OrderInput(BaseModel):
    zone_id: str = Field(..., min_length=1, max_length=80)
    names: List[str] = Field(..., min_items=1, max_items=4)
    accepted_rules: bool
    payment_method: Literal["promptpay", "card"] = "promptpay"
    customer_email: Optional[str] = Field(default=None, min_length=3, max_length=254)

    @field_validator("names")
    @classmethod
    def names_must_include_first_and_last_name(cls, values: List[str]) -> List[str]:
        clean = [name.strip() for name in values]
        if any(len(name) > 160 or len(name.split()) < 2 for name in clean):
            raise ValueError("Each attendee must provide a first and last name.")
        return clean

    @field_validator("customer_email")
    @classmethod
    def customer_email_must_be_valid(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and not re.fullmatch(
            r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+",
            value,
        ):
            raise ValueError("A valid customer email address is required.")
        return value


def create_app(
    database_path: Optional[str] = None,
    admin_token: Optional[str] = None,
    payment_mode: Optional[str] = None,
    environment: Optional[str] = None,
    stripe_gateway: Optional[StripeGateway] = None,
    stripe_webhook_secret: Optional[str] = None,
    stripe_success_url: Optional[str] = None,
    stripe_publishable_key: Optional[str] = None,
) -> FastAPI:
    db_path = database_path or os.environ.get(
        "TICKET_DB_PATH", str(Path(__file__).with_name("ticket-return.sqlite3"))
    )
    configured_admin_token = admin_token if admin_token is not None else os.environ.get("TICKET_ADMIN_TOKEN")
    configured_payment_mode = payment_mode or os.environ.get("TICKET_PAYMENT_MODE", "demo")
    configured_environment = environment or os.environ.get("APP_ENV", "development")
    configured_webhook_secret = stripe_webhook_secret or os.environ.get("STRIPE_WEBHOOK_SECRET")
    configured_success_url = stripe_success_url or os.environ.get("TICKET_SUCCESS_URL")
    configured_publishable_key = stripe_publishable_key or os.environ.get("STRIPE_PUBLISHABLE_KEY")
    stripe_secret_key = os.environ.get("STRIPE_SECRET_KEY")
    if configured_payment_mode not in ("demo", "stripe", "disabled"):
        raise RuntimeError("TICKET_PAYMENT_MODE must be demo, stripe, or disabled.")
    if configured_payment_mode == "stripe":
        if stripe_gateway is None:
            if not stripe_secret_key:
                raise RuntimeError("STRIPE_SECRET_KEY is required for Stripe checkout.")
            stripe_gateway = StripeGateway(stripe_secret_key)
        if not configured_webhook_secret or not configured_success_url or not configured_publishable_key:
            raise RuntimeError(
                "STRIPE_WEBHOOK_SECRET, TICKET_SUCCESS_URL, and STRIPE_PUBLISHABLE_KEY are required for embedded Stripe checkout."
            )
        parsed_redirect = urlparse(configured_success_url.replace("{CHECKOUT_SESSION_ID}", "session"))
        if parsed_redirect.scheme not in ("https", "http") or not parsed_redirect.netloc:
            raise RuntimeError("Stripe return URL must be an absolute HTTP(S) URL.")
        if configured_environment == "production" and parsed_redirect.scheme != "https":
            raise RuntimeError("Stripe return URL must use HTTPS in production.")
        if configured_environment == "production":
            raise RuntimeError(
                "Live checkout is disabled until production authentication, privacy, monitoring, and payment reconciliation gates are complete."
            )
        if stripe_secret_key and stripe_secret_key.startswith("sk_live_"):
            raise RuntimeError("Live Stripe keys are not allowed outside production.")
        if configured_publishable_key.startswith("pk_live_"):
            raise RuntimeError("Live Stripe publishable keys are not allowed outside production.")
    elif configured_environment == "production" and configured_payment_mode == "demo":
        raise RuntimeError("Production startup cannot use demo payments.")

    @contextmanager
    def connection():
        conn = sqlite3.connect(db_path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
        finally:
            conn.close()

    def initialize_database() -> None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    artists TEXT NOT NULL DEFAULT '[]',
                    description TEXT NOT NULL DEFAULT '',
                    venue_name TEXT NOT NULL DEFAULT '',
                    venue_model TEXT NOT NULL DEFAULT 'arena',
                    category TEXT NOT NULL DEFAULT 'Concert',
                    featured INTEGER NOT NULL DEFAULT 0,
                    cover_image TEXT NOT NULL DEFAULT '',
                    gallery_images TEXT NOT NULL DEFAULT '[]',
                    seat_map_image TEXT NOT NULL DEFAULT '',
                    starts_at TEXT NOT NULL,
                    return_cutoff_days INTEGER NOT NULL CHECK(return_cutoff_days >= 0),
                    refund_basis_points INTEGER NOT NULL CHECK(refund_basis_points BETWEEN 0 AND 10000),
                    status TEXT NOT NULL CHECK(status IN ('published', 'cancelled'))
                );
                CREATE TABLE IF NOT EXISTS zones (
                    id TEXT NOT NULL,
                    event_id TEXT NOT NULL REFERENCES events(id),
                    name TEXT NOT NULL,
                    price_cents INTEGER NOT NULL CHECK(price_cents > 0),
                    capacity INTEGER NOT NULL CHECK(capacity > 0),
                    available INTEGER NOT NULL CHECK(available >= 0 AND available <= capacity),
                    PRIMARY KEY(event_id, id)
                );
                CREATE TABLE IF NOT EXISTS orders (
                    id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL REFERENCES events(id),
                    zone_id TEXT NOT NULL,
                    access_token_hash TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('paid', 'refunded')),
                    quantity INTEGER NOT NULL CHECK(quantity BETWEEN 1 AND 4),
                    total_cents INTEGER NOT NULL CHECK(total_cents > 0),
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(event_id, zone_id) REFERENCES zones(event_id, id)
                );
                CREATE TABLE IF NOT EXISTS tickets (
                    id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL REFERENCES orders(id),
                    attendee_name TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('active', 'returned')),
                    refund_cents INTEGER,
                    returned_at TEXT
                );
                CREATE TABLE IF NOT EXISTS checkout_reservations (
                    id TEXT PRIMARY KEY,
                    idempotency_key_hash TEXT NOT NULL UNIQUE,
                    event_id TEXT NOT NULL REFERENCES events(id),
                    zone_id TEXT NOT NULL,
                    access_token_hash TEXT NOT NULL,
                    attendee_data TEXT NOT NULL,
                    customer_email TEXT NOT NULL,
                    payment_method TEXT NOT NULL CHECK(payment_method IN ('promptpay', 'card')),
                    status TEXT NOT NULL CHECK(status IN ('pending', 'paid', 'failed', 'expired')),
                    quantity INTEGER NOT NULL CHECK(quantity BETWEEN 1 AND 4),
                    total_cents INTEGER NOT NULL CHECK(total_cents > 0),
                    expires_at TEXT NOT NULL,
                    stripe_session_id TEXT UNIQUE,
                    checkout_url TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(event_id, zone_id) REFERENCES zones(event_id, id)
                );
                CREATE TABLE IF NOT EXISTS gateway_payments (
                    order_id TEXT PRIMARY KEY REFERENCES orders(id),
                    stripe_session_id TEXT NOT NULL UNIQUE,
                    stripe_payment_intent_id TEXT NOT NULL,
                    payment_method TEXT NOT NULL CHECK(payment_method IN ('promptpay', 'card')),
                    status TEXT NOT NULL CHECK(status IN ('paid', 'refunded'))
                );
                CREATE TABLE IF NOT EXISTS ticket_returns (
                    id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL REFERENCES orders(id),
                    ticket_id TEXT NOT NULL REFERENCES tickets(id),
                    amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
                    status TEXT NOT NULL CHECK(status IN ('pending', 'succeeded', 'failed')),
                    stripe_refund_id TEXT UNIQUE,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS processed_webhook_events (
                    id TEXT PRIMARY KEY,
                    processed_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_status_date ON events(status, starts_at);
                CREATE INDEX IF NOT EXISTS idx_tickets_order_id ON tickets(order_id);
                CREATE INDEX IF NOT EXISTS idx_checkout_reservations_status ON checkout_reservations(status, expires_at);
                CREATE INDEX IF NOT EXISTS idx_ticket_returns_ticket ON ticket_returns(ticket_id, created_at);
                """
            )
            existing_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()
            }
            migrations = {
                "artists": "TEXT NOT NULL DEFAULT '[]'",
                "description": "TEXT NOT NULL DEFAULT ''",
                "venue_name": "TEXT NOT NULL DEFAULT ''",
                "venue_model": "TEXT NOT NULL DEFAULT 'arena'",
                "category": "TEXT NOT NULL DEFAULT 'Concert'",
                "featured": "INTEGER NOT NULL DEFAULT 0",
                "cover_image": "TEXT NOT NULL DEFAULT ''",
                "gallery_images": "TEXT NOT NULL DEFAULT '[]'",
                "seat_map_image": "TEXT NOT NULL DEFAULT ''",
            }
            for name, definition in migrations.items():
                if name not in existing_columns:
                    conn.execute(
                        "ALTER TABLE events ADD COLUMN {} {}".format(name, definition)
                    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        initialize_database()
        yield

    is_production = configured_environment == "production"
    app = FastAPI(
        title="Ticket Return API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None if is_production else "/docs",
        redoc_url=None if is_production else "/redoc",
        openapi_url=None if is_production else "/openapi.json",
    )
    assets_path = Path(__file__).parent.parent / "assets"
    if assets_path.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_path), name="assets")

    @app.get("/", include_in_schema=False)
    def home_page() -> FileResponse:
        return FileResponse(Path(__file__).parent.parent / "ticket-return.html")

    @app.get("/checkout", include_in_schema=False)
    def checkout_page(request: Request) -> RedirectResponse:
        query = "?{}".format(request.url.query) if request.url.query else ""
        return RedirectResponse(url="/" + query, status_code=307)

    @app.get("/demo", include_in_schema=False)
    def legacy_demo_page() -> FileResponse:
        return FileResponse(Path(__file__).parent.parent / "ticket-return.html")

    def require_admin(x_admin_token: Optional[str] = Header(default=None)) -> None:
        if not configured_admin_token:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Admin API is disabled until TICKET_ADMIN_TOKEN is configured.",
            )
        if not x_admin_token or not hmac.compare_digest(x_admin_token, configured_admin_token):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid admin token.")

    def order_from_token(order_id: str, authorization: Optional[str]) -> sqlite3.Row:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="A bearer access token is required.")
        token = authorization[7:]
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with connection() as conn:
            order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not order or not hmac.compare_digest(order["access_token_hash"], token_hash):
            raise HTTPException(status_code=404, detail="Order not found.")
        return order

    def create_stripe_checkout(
        event_id: str, payload: OrderInput, idempotency_key: Optional[str]
    ) -> Dict[str, object]:
        if not stripe_gateway or not configured_success_url or not configured_publishable_key:
            raise HTTPException(status_code=503, detail="Stripe checkout is not configured.")
        if not idempotency_key or len(idempotency_key) < 32 or len(idempotency_key) > 200:
            raise HTTPException(status_code=400, detail="A random Idempotency-Key of at least 32 characters is required.")
        key_hash = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
        if not payload.customer_email:
            raise HTTPException(status_code=422, detail="A valid email is required for payment receipts and refund notices.")
        now = utc_now()
        existing_session_id = None

        with connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            reservation = conn.execute(
                "SELECT * FROM checkout_reservations WHERE idempotency_key_hash = ?",
                (key_hash,),
            ).fetchone()
            if reservation:
                matches_request = (
                    reservation["event_id"] == event_id
                    and reservation["zone_id"] == payload.zone_id
                    and reservation["payment_method"] == payload.payment_method
                    and json.loads(reservation["attendee_data"])
                    == payload.names
                    and reservation["customer_email"] == payload.customer_email
                )
                if not matches_request:
                    conn.rollback()
                    raise HTTPException(status_code=409, detail="Idempotency key was already used for a different request.")
                if reservation["status"] != "pending":
                    conn.rollback()
                    raise HTTPException(status_code=409, detail="This checkout request is no longer pending.")
                if reservation["checkout_url"]:
                    conn.commit()
                    return {
                        "mode": "stripe",
                        "checkout_id": reservation["id"],
                        "access_token": idempotency_key,
                        "status": "pending_payment",
                        "checkout_url": reservation["checkout_url"],
                        "expires_at": reservation["expires_at"],
                    }
                if reservation["stripe_session_id"]:
                    existing_session_id = reservation["stripe_session_id"]
                    conn.commit()
                else:
                    conn.commit()
            else:
                event = conn.execute(
                    "SELECT name, starts_at FROM events WHERE id = ? AND status = 'published'",
                    (event_id,),
                ).fetchone()
                zone = conn.execute(
                    "SELECT name, price_cents, available FROM zones WHERE event_id = ? AND id = ?",
                    (event_id, payload.zone_id),
                ).fetchone()
                if not event or not zone:
                    conn.rollback()
                    raise HTTPException(status_code=404, detail="Event or zone not found.")
                if parse_datetime(event["starts_at"]) <= now:
                    conn.rollback()
                    raise HTTPException(status_code=409, detail="This event has already started.")
                if zone["available"] < len(payload.names):
                    conn.rollback()
                    raise HTTPException(status_code=409, detail="Insufficient inventory.")
                checkout_id = str(uuid.uuid4())
                expires_at = now + timedelta(minutes=31)
                total_cents = zone["price_cents"] * len(payload.names)
                if payload.payment_method == "promptpay" and not 1000 <= total_cents <= 99_999_999:
                    conn.rollback()
                    raise HTTPException(
                        status_code=422,
                        detail="PromptPay supports totals from ฿10.00 to ฿999,999.99.",
                    )
                conn.execute(
                    "UPDATE zones SET available = available - ? WHERE event_id = ? AND id = ?",
                    (len(payload.names), event_id, payload.zone_id),
                )
                conn.execute(
                    """INSERT INTO checkout_reservations
                       (id, idempotency_key_hash, event_id, zone_id, access_token_hash,
                        attendee_data, customer_email, payment_method, status, quantity, total_cents,
                        expires_at, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)""",
                    (
                        checkout_id,
                        key_hash,
                        event_id,
                        payload.zone_id,
                        key_hash,
                        json.dumps(payload.names, ensure_ascii=False),
                        payload.customer_email,
                        payload.payment_method,
                        len(payload.names),
                        total_cents,
                        expires_at.isoformat(),
                        now.isoformat(),
                    ),
                )
                conn.commit()
                reservation = conn.execute(
                    "SELECT * FROM checkout_reservations WHERE id = ?", (checkout_id,)
                ).fetchone()

        if existing_session_id:
            try:
                session = stripe_gateway.retrieve_checkout_session(existing_session_id)
            except PaymentProviderError as exc:
                logger.warning("Stripe checkout session retrieval failed for checkout %s.", reservation["id"])
                raise HTTPException(
                    status_code=502,
                    detail="Could not retrieve the existing payment session. Retry using the same Idempotency-Key.",
                ) from exc
        else:
            with connection() as conn:
                event = conn.execute(
                    "SELECT name FROM events WHERE id = ?", (reservation["event_id"],)
                ).fetchone()
                zone = conn.execute(
                    "SELECT name FROM zones WHERE event_id = ? AND id = ?",
                    (reservation["event_id"], reservation["zone_id"]),
                ).fetchone()
            try:
                session = stripe_gateway.create_checkout_session(
                    checkout_id=reservation["id"],
                    event_name=event["name"],
                    zone_name=zone["name"],
                    quantity=reservation["quantity"],
                    amount_cents=reservation["total_cents"],
                    payment_method=reservation["payment_method"],
                    customer_email=reservation["customer_email"],
                    return_url=configured_success_url,
                    expires_at=int(parse_datetime(reservation["expires_at"]).timestamp()),
                )
            except PaymentProviderError as exc:
                logger.warning("Stripe checkout session creation failed for checkout %s.", reservation["id"])
                if not exc.retryable:
                    with connection() as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        try:
                            current = conn.execute(
                                "SELECT status, event_id, zone_id, quantity FROM checkout_reservations WHERE id = ?",
                                (reservation["id"],),
                            ).fetchone()
                            if current and current["status"] == "pending":
                                restored = conn.execute(
                                    """UPDATE zones SET available = available + ?
                                       WHERE event_id = ? AND id = ? AND available + ? <= capacity""",
                                    (
                                        current["quantity"],
                                        current["event_id"],
                                        current["zone_id"],
                                        current["quantity"],
                                    ),
                                )
                                if restored.rowcount != 1:
                                    raise HTTPException(status_code=409, detail="Inventory state is inconsistent.")
                                conn.execute(
                                    "UPDATE checkout_reservations SET status = 'failed' WHERE id = ?",
                                    (reservation["id"],),
                                )
                            conn.commit()
                        except Exception:
                            conn.rollback()
                            raise
                raise HTTPException(status_code=502, detail="Could not start payment. Retry using the same Idempotency-Key.") from exc

        with connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """UPDATE checkout_reservations
                   SET stripe_session_id = ?, checkout_url = NULL
                   WHERE id = ? AND status = 'pending'""",
                (session["session_id"], reservation["id"]),
            )
            conn.commit()
            saved = conn.execute(
                "SELECT status, stripe_session_id FROM checkout_reservations WHERE id = ?",
                (reservation["id"],),
            ).fetchone()
        if not saved or saved["status"] != "pending" or saved["stripe_session_id"] != session["session_id"]:
            raise HTTPException(status_code=409, detail="Checkout is no longer available.")
        return {
            "mode": "stripe",
            "checkout_id": reservation["id"],
            "access_token": idempotency_key,
            "status": "pending_payment",
            "session_id": session["session_id"],
            "checkout_client_secret": session["client_secret"],
            "publishable_key": configured_publishable_key,
            "expires_at": reservation["expires_at"],
        }

    def finish_stripe_return(
        conn: sqlite3.Connection,
        return_id: str,
        refund_status: str,
        refund_id: Optional[str] = None,
    ) -> None:
        returned = conn.execute(
            "SELECT * FROM ticket_returns WHERE id = ?", (return_id,)
        ).fetchone()
        if not returned or returned["status"] in ("succeeded", "failed"):
            return
        if refund_id:
            conn.execute(
                "UPDATE ticket_returns SET stripe_refund_id = ? WHERE id = ?",
                (refund_id, return_id),
            )
        if refund_status == "failed":
            conn.execute(
                "UPDATE ticket_returns SET status = 'failed' WHERE id = ?",
                (return_id,),
            )
            return
        if refund_status != "succeeded":
            return

        order = conn.execute(
            "SELECT event_id, zone_id FROM orders WHERE id = ?", (returned["order_id"],)
        ).fetchone()
        ticket = conn.execute(
            "SELECT status FROM tickets WHERE id = ?", (returned["ticket_id"],)
        ).fetchone()
        if not order or not ticket or ticket["status"] != "active":
            raise HTTPException(status_code=409, detail="Ticket state changed before refund confirmation.")
        changed = conn.execute(
            """UPDATE tickets SET status = 'returned', refund_cents = ?, returned_at = ?
               WHERE id = ? AND status = 'active'""",
            (returned["amount_cents"], utc_now().isoformat(), returned["ticket_id"]),
        )
        if changed.rowcount != 1:
            raise HTTPException(status_code=409, detail="Ticket was already returned.")
        inventory_update = conn.execute(
            """UPDATE zones SET available = available + 1
               WHERE event_id = ? AND id = ? AND available < capacity""",
            (order["event_id"], order["zone_id"]),
        )
        if inventory_update.rowcount != 1:
            raise HTTPException(status_code=409, detail="Inventory state is inconsistent.")
        conn.execute(
            "UPDATE ticket_returns SET status = 'succeeded' WHERE id = ?", (return_id,)
        )
        active_tickets = conn.execute(
            "SELECT COUNT(*) FROM tickets WHERE order_id = ? AND status = 'active'",
            (returned["order_id"],),
        ).fetchone()[0]
        if active_tickets == 0:
            conn.execute(
                "UPDATE orders SET status = 'refunded' WHERE id = ?", (returned["order_id"],)
            )
            conn.execute(
                "UPDATE gateway_payments SET status = 'refunded' WHERE order_id = ?",
                (returned["order_id"],),
            )

    def process_stripe_event(event: Dict[str, object]) -> None:
        event_id = event.get("id")
        event_type = event.get("type")
        data = event.get("data")
        obj = data.get("object") if isinstance(data, dict) else None
        if not isinstance(event_id, str) or not isinstance(event_type, str) or not isinstance(obj, dict):
            raise HTTPException(status_code=400, detail="Malformed Stripe event.")
        now = utc_now().isoformat()
        with connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                exists = conn.execute(
                    "SELECT 1 FROM processed_webhook_events WHERE id = ?", (event_id,)
                ).fetchone()
                if exists:
                    conn.commit()
                    return

                if event_type in (
                    "checkout.session.completed",
                    "checkout.session.async_payment_succeeded",
                ):
                    checkout_id = (obj.get("metadata") or {}).get("checkout_id")
                    session_id = obj.get("id")
                    if not isinstance(checkout_id, str) or not isinstance(session_id, str):
                        raise HTTPException(status_code=400, detail="Stripe checkout event is missing its reference.")
                    reservation = conn.execute(
                        "SELECT * FROM checkout_reservations WHERE id = ?",
                        (checkout_id,),
                    ).fetchone()
                    if not reservation or reservation["stripe_session_id"] != session_id:
                        raise HTTPException(status_code=400, detail="Unknown Stripe checkout session.")
                    if (
                        obj.get("mode") != "payment"
                        or obj.get("currency") != "thb"
                        or obj.get("amount_total") != reservation["total_cents"]
                    ):
                        raise HTTPException(status_code=400, detail="Stripe checkout amount or currency mismatch.")
                    payment_intent = obj.get("payment_intent")
                    if isinstance(payment_intent, dict):
                        payment_intent = payment_intent.get("id")
                    payment_status = obj.get("payment_status")
                    if event_type == "checkout.session.async_payment_succeeded" and payment_status != "paid":
                        raise HTTPException(status_code=400, detail="Stripe reported success without a paid session.")
                    if payment_status == "paid" and reservation["status"] == "pending":
                        if not isinstance(payment_intent, str) or not payment_intent:
                            raise HTTPException(status_code=400, detail="Stripe session is missing its payment intent.")
                        ticket_data = json.loads(reservation["attendee_data"])
                        ticket_ids = [str(uuid.uuid4()) for _ in ticket_data]
                        conn.execute(
                            """INSERT INTO orders
                               (id, event_id, zone_id, access_token_hash, status, quantity, total_cents, created_at)
                               VALUES (?, ?, ?, ?, 'paid', ?, ?, ?)""",
                            (
                                checkout_id,
                                reservation["event_id"],
                                reservation["zone_id"],
                                reservation["access_token_hash"],
                                reservation["quantity"],
                                reservation["total_cents"],
                                now,
                            ),
                        )
                        conn.executemany(
                            "INSERT INTO tickets (id, order_id, attendee_name, status) VALUES (?, ?, ?, 'active')",
                            [
                                (ticket_id, checkout_id, name)
                                for ticket_id, name in zip(ticket_ids, ticket_data)
                            ],
                        )
                        conn.execute(
                            "INSERT INTO gateway_payments VALUES (?, ?, ?, ?, 'paid')",
                            (
                                checkout_id,
                                session_id,
                                payment_intent,
                                reservation["payment_method"],
                            ),
                        )
                        conn.execute(
                            "UPDATE checkout_reservations SET status = 'paid' WHERE id = ?",
                            (checkout_id,),
                        )
                    elif reservation["status"] in ("failed", "expired"):
                        logger.error(
                            "Stripe reported payment for non-pending checkout %s; manual reconciliation required.",
                            checkout_id,
                        )
                elif event_type in (
                    "checkout.session.expired",
                    "checkout.session.async_payment_failed",
                ):
                    checkout_id = (obj.get("metadata") or {}).get("checkout_id")
                    session_id = obj.get("id")
                    reservation = conn.execute(
                        "SELECT * FROM checkout_reservations WHERE id = ?", (checkout_id,)
                    ).fetchone() if isinstance(checkout_id, str) else None
                    if reservation and reservation["stripe_session_id"] == session_id and reservation["status"] == "pending":
                        inventory_update = conn.execute(
                            """UPDATE zones SET available = available + ?
                               WHERE event_id = ? AND id = ? AND available + ? <= capacity""",
                            (
                                reservation["quantity"],
                                reservation["event_id"],
                                reservation["zone_id"],
                                reservation["quantity"],
                            ),
                        )
                        if inventory_update.rowcount != 1:
                            raise HTTPException(status_code=409, detail="Inventory state is inconsistent.")
                        conn.execute(
                            "UPDATE checkout_reservations SET status = ? WHERE id = ?",
                            (
                                "expired" if event_type == "checkout.session.expired" else "failed",
                                checkout_id,
                            ),
                        )
                elif event_type in ("refund.updated", "refund.failed"):
                    metadata = obj.get("metadata") or {}
                    return_id = metadata.get("return_id") if isinstance(metadata, dict) else None
                    if isinstance(return_id, str):
                        returned = conn.execute(
                            "SELECT id, stripe_refund_id FROM ticket_returns WHERE id = ?",
                            (return_id,),
                        ).fetchone()
                    else:
                        returned = conn.execute(
                            "SELECT id FROM ticket_returns WHERE stripe_refund_id = ?",
                            (obj.get("id"),),
                        ).fetchone()
                        return_id = returned["id"] if returned else None
                    if returned and return_id:
                        refund_payment_intent = obj.get("payment_intent")
                        payment = conn.execute(
                            """SELECT stripe_payment_intent_id FROM gateway_payments
                               WHERE order_id = (SELECT order_id FROM ticket_returns WHERE id = ?)""",
                            (return_id,),
                        ).fetchone()
                        if payment and refund_payment_intent and refund_payment_intent != payment["stripe_payment_intent_id"]:
                            raise HTTPException(status_code=400, detail="Stripe refund payment reference mismatch.")
                        if obj.get("amount") != conn.execute(
                            "SELECT amount_cents FROM ticket_returns WHERE id = ?", (return_id,)
                        ).fetchone()["amount_cents"]:
                            raise HTTPException(status_code=400, detail="Stripe refund amount mismatch.")
                        refund_status = "failed" if event_type == "refund.failed" else obj.get("status")
                        finish_stripe_return(
                            conn,
                            return_id,
                            refund_status if refund_status in ("succeeded", "failed") else "pending",
                            obj.get("id") if isinstance(obj.get("id"), str) else None,
                        )

                conn.execute(
                    "INSERT INTO processed_webhook_events (id, processed_at) VALUES (?, ?)",
                    (event_id, now),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    @app.get("/health")
    def health() -> Dict[str, str]:
        return {"status": "ok", "payment_mode": configured_payment_mode}

    @app.post("/api/admin/events", status_code=201, dependencies=[Depends(require_admin)])
    def create_event(payload: EventInput) -> Dict[str, object]:
        parse_datetime(payload.starts_at)
        starts_at = payload.starts_at
        with connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """INSERT INTO events
                       (id, name, artists, description, venue_name, venue_model, category,
                        featured, cover_image, gallery_images, seat_map_image, starts_at,
                        return_cutoff_days, refund_basis_points, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'published')""",
                    (
                        payload.id,
                        payload.name,
                        json.dumps(payload.artists, ensure_ascii=False),
                        payload.description,
                        payload.venue_name,
                        payload.venue_model,
                        payload.category,
                        int(payload.featured),
                        payload.cover_image,
                        json.dumps(payload.gallery_images, ensure_ascii=False),
                        payload.seat_map_image,
                        starts_at,
                        payload.return_cutoff_days,
                        payload.refund_basis_points,
                    ),
                )
                conn.executemany(
                    """INSERT INTO zones
                       (id, event_id, name, price_cents, capacity, available)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    [
                        (z.id, payload.id, z.name, z.price_cents, z.capacity, z.capacity)
                        for z in payload.zones
                    ],
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise HTTPException(status_code=409, detail="Event or zone already exists.") from exc
        return {"id": payload.id, "status": "published"}

    @app.patch("/api/admin/events/{event_id}", dependencies=[Depends(require_admin)])
    def update_event_metadata(event_id: str, payload: EventMetadataInput) -> Dict[str, str]:
        fields = payload.model_dump(exclude_unset=True)
        if not fields:
            raise HTTPException(status_code=422, detail="At least one event metadata field is required.")
        if any(value is None for value in fields.values()):
            raise HTTPException(status_code=422, detail="Event metadata fields cannot be null.")
        if "artists" in fields:
            fields["artists"] = json.dumps(fields["artists"], ensure_ascii=False)
        if "gallery_images" in fields:
            fields["gallery_images"] = json.dumps(fields["gallery_images"], ensure_ascii=False)
        if "featured" in fields:
            fields["featured"] = int(fields["featured"])
        assignments = ", ".join("{} = ?".format(name) for name in fields)
        with connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                "UPDATE events SET {} WHERE id = ? AND status = 'published'".format(assignments),
                list(fields.values()) + [event_id],
            )
            if changed.rowcount != 1:
                conn.rollback()
                raise HTTPException(status_code=404, detail="Event not found.")
            conn.commit()
        return {"id": event_id, "status": "updated"}

    @app.get("/api/events")
    def list_events() -> List[Dict[str, object]]:
        with connection() as conn:
            rows = conn.execute(
                """SELECT e.id, e.name, e.artists, e.description, e.venue_name,
                          e.venue_model, e.category, e.featured, e.cover_image,
                          e.gallery_images, e.seat_map_image, e.starts_at,
                          e.return_cutoff_days, e.refund_basis_points,
                          (SELECT MIN(z.price_cents) FROM zones z WHERE z.event_id = e.id)
                              AS min_price_cents,
                          (SELECT COALESCE(SUM(z.available), 0) FROM zones z WHERE z.event_id = e.id)
                              AS available_tickets
                   FROM events e
                   WHERE e.status = 'published'
                   ORDER BY e.starts_at"""
            ).fetchall()
        events = []
        for row in rows:
            event = dict(row)
            event["artists"] = json.loads(event["artists"])
            event["gallery_images"] = json.loads(event["gallery_images"])
            event["featured"] = bool(event["featured"])
            events.append(event)
        return events

    @app.get("/api/events/{event_id}")
    def get_event(event_id: str) -> Dict[str, object]:
        with connection() as conn:
            event = conn.execute(
                """SELECT id, name, artists, description, venue_name, venue_model,
                          category, featured, cover_image, gallery_images, seat_map_image,
                          starts_at, return_cutoff_days,
                          refund_basis_points
                   FROM events WHERE id = ? AND status = 'published'""",
                (event_id,),
            ).fetchone()
            if not event:
                raise HTTPException(status_code=404, detail="Event not found.")
            zones = conn.execute(
                "SELECT id, name, price_cents, available FROM zones WHERE event_id = ? ORDER BY id",
                (event_id,),
            ).fetchall()
        event_data = dict(event)
        event_data["artists"] = json.loads(event_data["artists"])
        event_data["gallery_images"] = json.loads(event_data["gallery_images"])
        event_data["featured"] = bool(event_data["featured"])
        return {"event": event_data, "zones": [dict(row) for row in zones]}

    @app.post("/api/events/{event_id}/orders", status_code=201)
    def create_order(
        event_id: str,
        payload: OrderInput,
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ) -> Dict[str, object]:
        if configured_payment_mode == "disabled":
            raise HTTPException(
                status_code=503,
                detail="Checkout is disabled until a payment gateway is configured.",
            )
        if not payload.accepted_rules:
            raise HTTPException(status_code=422, detail="You must accept the event return rules.")
        if configured_payment_mode == "stripe":
            return create_stripe_checkout(event_id, payload, idempotency_key)
        order_id = str(uuid.uuid4())
        access_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(access_token.encode("utf-8")).hexdigest()
        ticket_ids = [str(uuid.uuid4()) for _ in payload.names]
        now = utc_now()

        with connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                event = conn.execute(
                    "SELECT starts_at FROM events WHERE id = ? AND status = 'published'",
                    (event_id,),
                ).fetchone()
                zone = conn.execute(
                    "SELECT price_cents, available FROM zones WHERE event_id = ? AND id = ?",
                    (event_id, payload.zone_id),
                ).fetchone()
                if not event or not zone:
                    raise HTTPException(status_code=404, detail="Event or zone not found.")
                if parse_datetime(event["starts_at"]) <= now:
                    raise HTTPException(status_code=409, detail="This event has already started.")
                if zone["available"] < len(payload.names):
                    raise HTTPException(status_code=409, detail="Insufficient inventory.")
                total_cents = zone["price_cents"] * len(payload.names)
                conn.execute(
                    "UPDATE zones SET available = available - ? WHERE event_id = ? AND id = ?",
                    (len(payload.names), event_id, payload.zone_id),
                )
                conn.execute(
                    """INSERT INTO orders
                       (id, event_id, zone_id, access_token_hash, status, quantity, total_cents, created_at)
                       VALUES (?, ?, ?, ?, 'paid', ?, ?, ?)""",
                    (
                        order_id,
                        event_id,
                        payload.zone_id,
                        token_hash,
                        len(payload.names),
                        total_cents,
                        now.isoformat(),
                    ),
                )
                conn.executemany(
                    "INSERT INTO tickets (id, order_id, attendee_name, status) VALUES (?, ?, ?, 'active')",
                    [(ticket_id, order_id, name) for ticket_id, name in zip(ticket_ids, payload.names)],
                )
                conn.commit()
            except HTTPException:
                conn.rollback()
                raise
            except Exception:
                conn.rollback()
                raise

        return {
            "mode": "demo",
            "order_id": order_id,
            "access_token": access_token,
            "status": "paid",
            "payment_method": payload.payment_method,
            "total_cents": total_cents,
            "tickets": [
                {"id": ticket_id, "attendee_name": name, "status": "active"}
                for ticket_id, name in zip(ticket_ids, payload.names)
            ],
        }

    @app.post("/api/payments/stripe/webhook")
    async def stripe_webhook(
        request: Request,
        stripe_signature: Optional[str] = Header(default=None, alias="Stripe-Signature"),
    ) -> Dict[str, bool]:
        if not configured_webhook_secret:
            raise HTTPException(status_code=503, detail="Stripe webhook is not configured.")
        raw_body = await request.body()
        try:
            event = verify_stripe_webhook(raw_body, stripe_signature, configured_webhook_secret)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Stripe webhook signature or payload.") from exc
        process_stripe_event(event)
        return {"received": True}

    @app.get("/api/checkouts/by-session/{session_id}")
    def get_checkout_by_session(
        session_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, object]:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="A bearer access token is required.")
        supplied_hash = hashlib.sha256(authorization[7:].encode("utf-8")).hexdigest()
        with connection() as conn:
            reservation = conn.execute(
                "SELECT * FROM checkout_reservations WHERE stripe_session_id = ?",
                (session_id,),
            ).fetchone()
            if not reservation or not hmac.compare_digest(
                reservation["access_token_hash"], supplied_hash
            ):
                raise HTTPException(status_code=404, detail="Checkout not found.")
            if reservation["status"] != "paid":
                return {
                    "checkout_id": reservation["id"],
                    "status": reservation["status"],
                    "expires_at": reservation["expires_at"],
                }
            order = conn.execute(
                "SELECT status, quantity, total_cents FROM orders WHERE id = ?",
                (reservation["id"],),
            ).fetchone()
            tickets = conn.execute(
                "SELECT id, attendee_name, status FROM tickets WHERE order_id = ? ORDER BY id",
                (reservation["id"],),
            ).fetchall()
        return {
            "checkout_id": reservation["id"],
            "status": "paid",
            "order": dict(order),
            "tickets": [dict(ticket) for ticket in tickets],
        }

    @app.get("/api/orders/{order_id}")
    def get_order(
        order_id: str, authorization: Optional[str] = Header(default=None)
    ) -> Dict[str, object]:
        order = order_from_token(order_id, authorization)
        with connection() as conn:
            tickets = conn.execute(
                "SELECT id, attendee_name, status, refund_cents, returned_at FROM tickets WHERE order_id = ? ORDER BY id",
                (order_id,),
            ).fetchall()
        return {
            "order_id": order["id"],
            "event_id": order["event_id"],
            "status": order["status"],
            "quantity": order["quantity"],
            "total_cents": order["total_cents"],
            "tickets": [dict(ticket) for ticket in tickets],
        }

    def request_stripe_return(order: sqlite3.Row, ticket_id: str) -> Dict[str, object]:
        if not stripe_gateway:
            raise HTTPException(status_code=503, detail="Stripe refunds are not configured.")
        if order["status"] != "paid":
            raise HTTPException(status_code=409, detail="Order is not eligible for a refund.")
        now = utc_now()
        with connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                event = conn.execute(
                    "SELECT starts_at, return_cutoff_days, refund_basis_points FROM events WHERE id = ?",
                    (order["event_id"],),
                ).fetchone()
                ticket = conn.execute(
                    "SELECT id, status FROM tickets WHERE id = ? AND order_id = ?",
                    (ticket_id, order["id"]),
                ).fetchone()
                zone = conn.execute(
                    "SELECT price_cents FROM zones WHERE event_id = ? AND id = ?",
                    (order["event_id"], order["zone_id"]),
                ).fetchone()
                payment = conn.execute(
                    "SELECT stripe_payment_intent_id FROM gateway_payments WHERE order_id = ?",
                    (order["id"],),
                ).fetchone()
                if not ticket or not event or not zone or not payment:
                    raise HTTPException(status_code=404, detail="Ticket payment was not found.")
                if ticket["status"] != "active":
                    raise HTTPException(status_code=409, detail="Ticket has already been returned.")
                deadline = return_deadline(event["starts_at"], event["return_cutoff_days"])
                if now >= parse_datetime(event["starts_at"]) or now > deadline:
                    raise HTTPException(status_code=409, detail="The return deadline has passed.")
                pending = conn.execute(
                    """SELECT * FROM ticket_returns
                       WHERE ticket_id = ? AND status = 'pending'
                       ORDER BY created_at DESC LIMIT 1""",
                    (ticket_id,),
                ).fetchone()
                if pending and pending["stripe_refund_id"]:
                    conn.commit()
                    return {
                        "mode": "stripe",
                        "ticket_id": ticket_id,
                        "status": "refund_pending",
                        "refund_cents": pending["amount_cents"],
                    }
                if pending:
                    return_id = pending["id"]
                    refund_cents = pending["amount_cents"]
                else:
                    return_id = str(uuid.uuid4())
                    refund_cents = (
                        zone["price_cents"] * event["refund_basis_points"] + 5000
                    ) // 10000
                    conn.execute(
                        """INSERT INTO ticket_returns
                           (id, order_id, ticket_id, amount_cents, status, created_at)
                           VALUES (?, ?, ?, ?, 'pending', ?)""",
                        (return_id, order["id"], ticket_id, refund_cents, now.isoformat()),
                    )
                conn.commit()
            except HTTPException:
                conn.rollback()
                raise
            except Exception:
                conn.rollback()
                raise

        try:
            refund = stripe_gateway.create_refund(
                payment_intent_id=payment["stripe_payment_intent_id"],
                amount_cents=refund_cents,
                return_id=return_id,
            )
        except PaymentProviderError as exc:
            logger.warning("Stripe refund request failed for return %s.", return_id)
            if not exc.retryable:
                with connection() as conn:
                    conn.execute(
                        "UPDATE ticket_returns SET status = 'failed' WHERE id = ? AND status = 'pending'",
                        (return_id,),
                    )
            raise HTTPException(
                status_code=502,
                detail=(
                    "Refund request was rejected. Contact support before trying again."
                    if not exc.retryable
                    else "Refund status is being checked. Retry later using the same ticket; do not make a second purchase."
                ),
            ) from exc
        if (
            refund.get("amount") != refund_cents
            or refund.get("payment_intent") != payment["stripe_payment_intent_id"]
            or (refund.get("metadata") or {}).get("return_id") != return_id
        ):
            logger.error("Stripe refund response did not match return %s.", return_id)
            raise HTTPException(status_code=502, detail="Refund response requires reconciliation.")
        refund_id = refund["id"]
        refund_status = refund["status"]
        with connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE ticket_returns SET stripe_refund_id = ? WHERE id = ? AND status = 'pending'",
                    (refund_id, return_id),
                )
                if refund_status in ("succeeded", "failed"):
                    finish_stripe_return(conn, return_id, refund_status, refund_id)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return {
            "mode": "stripe",
            "ticket_id": ticket_id,
            "status": "returned" if refund_status == "succeeded" else "refund_pending",
            "refund_cents": refund_cents,
            "stripe_refund_status": refund_status,
        }

    @app.post("/api/orders/{order_id}/tickets/{ticket_id}/return")
    def return_ticket(
        order_id: str,
        ticket_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, object]:
        if configured_payment_mode == "disabled":
            raise HTTPException(
                status_code=503,
                detail="Returns are disabled until a payment gateway is configured.",
            )
        order = order_from_token(order_id, authorization)
        if configured_payment_mode == "stripe":
            return request_stripe_return(order, ticket_id)
        now = utc_now()
        with connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                event = conn.execute(
                    "SELECT starts_at, return_cutoff_days, refund_basis_points FROM events WHERE id = ?",
                    (order["event_id"],),
                ).fetchone()
                ticket = conn.execute(
                    "SELECT id, status FROM tickets WHERE id = ? AND order_id = ?",
                    (ticket_id, order_id),
                ).fetchone()
                zone = conn.execute(
                    "SELECT price_cents, capacity, available FROM zones WHERE event_id = ? AND id = ?",
                    (order["event_id"], order["zone_id"]),
                ).fetchone()
                if not ticket or not event or not zone:
                    raise HTTPException(status_code=404, detail="Ticket not found.")
                if ticket["status"] != "active":
                    raise HTTPException(status_code=409, detail="Ticket has already been returned.")
                deadline = return_deadline(event["starts_at"], event["return_cutoff_days"])
                if now >= parse_datetime(event["starts_at"]) or now > deadline:
                    raise HTTPException(status_code=409, detail="The return deadline has passed.")
                refund_cents = (
                    zone["price_cents"] * event["refund_basis_points"] + 5000
                ) // 10000
                conn.execute(
                    "UPDATE tickets SET status = 'returned', refund_cents = ?, returned_at = ? WHERE id = ?",
                    (refund_cents, now.isoformat(), ticket_id),
                )
                inventory_update = conn.execute(
                    """UPDATE zones SET available = available + 1
                       WHERE event_id = ? AND id = ? AND available < capacity""",
                    (order["event_id"], order["zone_id"]),
                )
                if inventory_update.rowcount != 1:
                    raise HTTPException(status_code=409, detail="Inventory state is inconsistent.")
                active_tickets = conn.execute(
                    "SELECT COUNT(*) FROM tickets WHERE order_id = ? AND status = 'active'",
                    (order_id,),
                ).fetchone()[0]
                if active_tickets == 0:
                    conn.execute("UPDATE orders SET status = 'refunded' WHERE id = ?", (order_id,))
                conn.commit()
            except HTTPException:
                conn.rollback()
                raise
            except Exception:
                conn.rollback()
                raise
        return {
            "mode": "demo",
            "ticket_id": ticket_id,
            "status": "returned",
            "refund_cents": refund_cents,
            "returned_at": now.isoformat(),
        }

    return app


app = create_app()
