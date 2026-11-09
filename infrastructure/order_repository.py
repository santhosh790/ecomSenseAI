import uuid
from datetime import date, datetime, timezone
from typing import Any

import pandas as pd
from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    UniqueConstraint,
    Uuid,
    select,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column, relationship

from infrastructure.database import Base, get_engine, get_session_factory


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class SavedOrderRecord(Base):
    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("order_date", "source_file", name="uq_orders_date_source"),
        Index("uq_orders_order_id", "order_id", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Public permanent identity; order_items.order_id below is the internal FK to orders.id.
    order_id: Mapped[uuid.UUID] = mapped_column(Uuid, default=uuid.uuid4, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    order_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    source_file: Mapped[str] = mapped_column(String(512), nullable=False)
    client_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    parser_strategy: Mapped[str] = mapped_column(String(32), default="Generic", nullable=False)
    purchase_order_number: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    total_order_value: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    upload_type: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    uploaded_image_path: Mapped[str] = mapped_column(String(2048), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )
    items: Mapped[list["SavedOrderItemRecord"]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="SavedOrderItemRecord.item_order",
    )


class SavedOrderItemRecord(Base):
    __tablename__ = "order_items"
    __table_args__ = (Index("uq_order_items_item_id", "item_id", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_id: Mapped[uuid.UUID] = mapped_column(Uuid, default=uuid.uuid4, nullable=False)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    item_order: Mapped[int] = mapped_column(Integer, nullable=False)
    item_data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    order: Mapped[SavedOrderRecord] = relationship(back_populates="items")


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_keys"

    caller: Mapped[str] = mapped_column(String(255), primary_key=True)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class OrderConflict(Exception):
    """The save was rejected and nothing was written; `current` is the server order, if any."""

    def __init__(self, reason: str, current: dict[str, Any] | None):
        super().__init__(reason)
        self.reason = reason
        self.current = current


class IdempotencyKeyReused(Exception):
    """The Idempotency-Key was already used with a different request body."""


def _require_database_url(database_url: str | None) -> str:
    if not database_url:
        raise ValueError("DATABASE_URL is not configured.")
    return database_url


def initialize_database(database_url: str):
    from infrastructure import order_repository  # noqa: F401

    Base.metadata.create_all(get_engine(_require_database_url(database_url)))


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _snapshot(order: SavedOrderRecord) -> dict[str, Any]:
    return {
        "order_id": str(order.order_id),
        "revision": order.revision,
        "updated_at": _iso_utc(order.updated_at),
        "deleted_at": _iso_utc(order.deleted_at),
        "order_date": order.order_date.isoformat(),
        "source_file": order.source_file,
        "client_name": order.client_name,
        "parser_strategy": order.parser_strategy,
        "purchase_order_number": order.purchase_order_number,
        "total_order_value": order.total_order_value,
        "upload_type": order.upload_type,
        "items": [{"item_id": str(item.item_id), **item.item_data} for item in order.items],
    }


def _build_items(items: list[dict[str, Any]]) -> list[SavedOrderItemRecord]:
    seen: set[uuid.UUID] = set()
    records = []
    for index, item in enumerate(items, start=1):
        data = dict(item)
        raw_id = data.pop("item_id", None)
        try:
            item_id = uuid.UUID(str(raw_id)) if raw_id not in (None, "") else uuid.uuid4()
        except ValueError as error:
            raise ValueError(f"Invalid item_id: {raw_id!r}.") from error
        if item_id in seen:
            raise ValueError(f"Duplicate item_id: {item_id}.")
        seen.add(item_id)
        records.append(SavedOrderItemRecord(item_id=item_id, item_order=index, item_data=data))
    return records


def save_order(
    database_url: str,
    order_date: date,
    source_file: str,
    items: list[dict[str, Any]],
    client_name: str = "",
    parser_strategy: str = "Generic",
    purchase_order_number: str = "",
    total_order_value: str = "",
    upload_type: str = "",
    uploaded_image_path: str = "",
) -> SavedOrderRecord:
    """Unconditional replace by (date, source_file); bumps the revision so conditional clients see it."""
    database_url = _require_database_url(database_url)
    if not source_file.strip():
        raise ValueError("source_file is required.")
    if not items:
        raise ValueError("At least one order item is required.")

    initialize_database(database_url)
    session_factory = get_session_factory(database_url)
    with session_factory.begin() as session:
        order = session.scalar(
            select(SavedOrderRecord)
            .where(
                SavedOrderRecord.order_date == order_date,
                SavedOrderRecord.source_file == source_file.strip(),
            )
            .with_for_update()
        )
        if order is None:
            order = SavedOrderRecord(
                order_id=uuid.uuid4(),
                revision=1,
                order_date=order_date,
                source_file=source_file.strip(),
            )
            session.add(order)
        else:
            order.revision += 1
            order.updated_at = _utcnow()

        order.client_name = client_name.strip()
        order.parser_strategy = parser_strategy
        order.purchase_order_number = purchase_order_number.strip()
        order.total_order_value = total_order_value.strip()
        order.upload_type = upload_type.strip()
        order.uploaded_image_path = uploaded_image_path.strip()
        order.items.clear()
        session.flush()  # delete old rows before inserting, in case item_ids are reused
        order.items.extend(_build_items(items))
        session.flush()
        record_id = order.id

    with session_factory() as session:
        return session.get(SavedOrderRecord, record_id)


def _find_existing(
    session, order_id: uuid.UUID, order_date: date, source_file: str
) -> tuple[str, SavedOrderRecord] | None:
    by_id = session.scalar(select(SavedOrderRecord).where(SavedOrderRecord.order_id == order_id))
    if by_id is not None:
        return "already_exists", by_id
    by_key = session.scalar(
        select(SavedOrderRecord).where(
            SavedOrderRecord.order_date == order_date,
            SavedOrderRecord.source_file == source_file,
        )
    )
    if by_key is not None:
        return "duplicate_order", by_key
    return None


def save_order_conditional(
    database_url: str,
    *,
    order_id: uuid.UUID,
    expected_revision: int,
    order_date: date,
    source_file: str,
    items: list[dict[str, Any]],
    client_name: str = "",
    parser_strategy: str = "Generic",
    purchase_order_number: str = "",
    total_order_value: str = "",
    upload_type: str = "",
    uploaded_image_path: str = "",
    caller: str = "anonymous",
    idempotency_key: uuid.UUID | None = None,
    request_hash: str = "",
) -> tuple[dict[str, Any], bool]:
    """Compare-and-save in one transaction. Returns (order snapshot, replayed).

    expected_revision=0 creates a new order with the client-generated order_id.
    Raises OrderConflict (nothing written) or IdempotencyKeyReused.
    """
    database_url = _require_database_url(database_url)
    source_file = source_file.strip()
    if not source_file:
        raise ValueError("source_file is required.")
    if not items:
        raise ValueError("At least one order item is required.")
    if expected_revision < 0:
        raise ValueError("expected_revision must be >= 0.")

    initialize_database(database_url)
    session_factory = get_session_factory(database_url)
    with session_factory.begin() as session:
        claim = None
        if idempotency_key is not None:
            claim = IdempotencyRecord(
                caller=caller, idempotency_key=idempotency_key, request_hash=request_hash
            )
            try:
                # Concurrent claims of the same key block here until the first transaction finishes.
                with session.begin_nested():
                    session.add(claim)
            except IntegrityError:
                existing = session.scalar(
                    select(IdempotencyRecord).where(
                        IdempotencyRecord.caller == caller,
                        IdempotencyRecord.idempotency_key == idempotency_key,
                    )
                )
                if existing is None or existing.response is None:
                    raise
                if existing.request_hash != request_hash:
                    raise IdempotencyKeyReused() from None
                return existing.response, True

        order = session.scalar(
            select(SavedOrderRecord).where(SavedOrderRecord.order_id == order_id).with_for_update()
        )
        new_items = _build_items(items)

        def apply_fields(target: SavedOrderRecord):
            target.order_date = order_date
            target.source_file = source_file
            target.client_name = client_name.strip()
            target.parser_strategy = parser_strategy
            target.purchase_order_number = purchase_order_number.strip()
            target.total_order_value = total_order_value.strip()
            target.upload_type = upload_type.strip()
            target.uploaded_image_path = uploaded_image_path.strip()

        if order is None:
            if expected_revision != 0:
                raise OrderConflict("order_not_found", None)
            order = SavedOrderRecord(order_id=order_id, revision=1)
            apply_fields(order)
            order.items.extend(new_items)
            try:
                with session.begin_nested():
                    session.add(order)
            except IntegrityError:
                found = _find_existing(session, order_id, order_date, source_file)
                if found is None:
                    raise ValueError("An item_id is already used by another order.") from None
                reason, current = found
                raise OrderConflict(reason, _snapshot(current)) from None
        else:
            if order.deleted_at is not None:
                raise OrderConflict("order_deleted", _snapshot(order))
            if order.revision != expected_revision:
                raise OrderConflict("revision_mismatch", _snapshot(order))
            try:
                with session.begin_nested():
                    apply_fields(order)
                    order.items.clear()
                    session.flush()  # delete old rows before inserting, in case item_ids are reused
                    order.items.extend(new_items)
                    order.revision += 1
                    order.updated_at = _utcnow()
                    session.flush()
            except IntegrityError:
                found = _find_existing(session, uuid.uuid4(), order_date, source_file)
                if found is None or found[1].order_id == order_id:
                    raise ValueError("An item_id is already used by another order.") from None
                raise OrderConflict("duplicate_order", _snapshot(found[1])) from None

        snapshot = _snapshot(order)
        if claim is not None:
            claim.response = snapshot
        return snapshot, False


def get_order_snapshot(database_url: str, order_date: date, source_file: str) -> dict[str, Any] | None:
    database_url = _require_database_url(database_url)
    initialize_database(database_url)
    session_factory = get_session_factory(database_url)
    with session_factory() as session:
        order = session.scalar(
            select(SavedOrderRecord).where(
                SavedOrderRecord.order_date == order_date,
                SavedOrderRecord.source_file == source_file.strip(),
            )
        )
        return _snapshot(order) if order is not None else None


def load_order_identities(database_url: str, order_date: date) -> dict[str, dict[str, Any]]:
    database_url = _require_database_url(database_url)
    initialize_database(database_url)
    session_factory = get_session_factory(database_url)
    with session_factory() as session:
        orders = session.scalars(
            select(SavedOrderRecord).where(SavedOrderRecord.order_date == order_date)
        ).all()
        return {
            order.source_file: {
                "order_id": str(order.order_id),
                "revision": order.revision,
                "updated_at": _iso_utc(order.updated_at),
            }
            for order in orders
        }


def load_order_rows(
    database_url: str,
    order_date: date,
    source_file: str | None = None,
    include_item_ids: bool = False,
) -> pd.DataFrame:
    database_url = _require_database_url(database_url)
    initialize_database(database_url)
    session_factory = get_session_factory(database_url)
    query = select(SavedOrderRecord).where(SavedOrderRecord.order_date == order_date)
    if source_file:
        query = query.where(SavedOrderRecord.source_file == source_file.strip())
    query = query.order_by(SavedOrderRecord.source_file)

    rows = []
    with session_factory() as session:
        orders = session.scalars(query).all()
        for order in orders:
            for item in order.items:
                row = dict(item.item_data)
                row.update(
                    {
                        "Date": order.order_date.isoformat(),
                        "Source File": order.source_file,
                        "Client Name": order.client_name,
                        "Parser Strategy": order.parser_strategy,
                        "PO Number": order.purchase_order_number,
                        "Total Order Value": order.total_order_value,
                        "Upload Type": order.upload_type,
                        "Uploaded Image Path": order.uploaded_image_path,
                        "Saved At": order.updated_at.isoformat(),
                        "Order": item.item_order,
                    }
                )
                if include_item_ids:
                    row["item_id"] = str(item.item_id)
                rows.append(row)
    return pd.DataFrame(rows).fillna("")


def load_order_index(database_url: str, order_date: date) -> pd.DataFrame:
    database_url = _require_database_url(database_url)
    initialize_database(database_url)
    session_factory = get_session_factory(database_url)
    query = (
        select(SavedOrderRecord)
        .where(SavedOrderRecord.order_date == order_date)
        .order_by(SavedOrderRecord.source_file)
    )
    rows = []
    with session_factory() as session:
        for order in session.scalars(query).all():
            rows.append(
                {
                    "Date": order.order_date.isoformat(),
                    "Source File": order.source_file,
                    "Client Name": order.client_name,
                    "Count": len(order.items),
                    "PO Number": order.purchase_order_number,
                    "Total Order Value": order.total_order_value,
                    "Parser Strategy": order.parser_strategy,
                }
            )
    return pd.DataFrame(rows).fillna("")


def list_order_dates(database_url: str) -> list[str]:
    database_url = _require_database_url(database_url)
    initialize_database(database_url)
    session_factory = get_session_factory(database_url)
    query = select(SavedOrderRecord.order_date).distinct().order_by(SavedOrderRecord.order_date.desc())
    with session_factory() as session:
        return [value.isoformat() for value in session.scalars(query).all()]


def get_order_metadata(database_url: str, order_date: date, source_file: str) -> dict[str, str]:
    database_url = _require_database_url(database_url)
    initialize_database(database_url)
    session_factory = get_session_factory(database_url)
    query = select(SavedOrderRecord).where(
        SavedOrderRecord.order_date == order_date,
        SavedOrderRecord.source_file == source_file.strip(),
    )
    with session_factory() as session:
        order = session.scalar(query)
        if order is None:
            return {}
        return {
            "PO Number": order.purchase_order_number,
            "Total Order Value": order.total_order_value,
            "Client Name": order.client_name,
            "Parser Strategy": order.parser_strategy,
        }


def delete_order(database_url: str, order_date: date, source_file: str) -> bool:
    database_url = _require_database_url(database_url)
    initialize_database(database_url)
    session_factory = get_session_factory(database_url)
    query = select(SavedOrderRecord).where(
        SavedOrderRecord.order_date == order_date,
        SavedOrderRecord.source_file == source_file.strip(),
    )
    with session_factory.begin() as session:
        order = session.scalar(query)
        if order is None:
            return False
        session.delete(order)
    return True
