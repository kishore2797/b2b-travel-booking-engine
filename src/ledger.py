"""SQLite-backed ACID multi-currency B2B agency wallet and escrow ledger."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterator

CURRENCY_EXPONENTS: dict[str, int] = {
    "AED": 2,
    "USD": 2,
    "EUR": 2,
    "GBP": 2,
    "SAR": 2,
    "INR": 2,
    "SGD": 2,
    "JPY": 0,
    "BHD": 3,
    "KWD": 3,
    "OMR": 3,
}


class LedgerError(Exception):
    """Base exception for wallet and escrow ledger operations."""


class InsufficientFundsError(LedgerError):
    """Raised when available or escrow balance is insufficient for an operation."""


class IdempotencyConflictError(LedgerError):
    """Raised when an idempotency key is reused with different parameters."""


class WalletNotFoundError(LedgerError):
    """Raised when a requested agency/currency wallet does not exist."""


class HoldNotFoundError(LedgerError):
    """Raised when a requested escrow hold ID does not exist."""


class InvalidHoldStateError(LedgerError):
    """Raised when a hold operation is invalid for the hold's current state."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def normalize_currency(currency: str) -> str:
    """Validate and normalize a 3-letter ISO currency code."""
    code = currency.strip().upper()
    if len(code) != 3 or not code.isalpha():
        raise LedgerError(f"Invalid currency code: {currency!r}")
    return code


def currency_exponent(currency: str) -> int:
    """Return decimal exponent (minor unit scale) for an ISO currency."""
    return CURRENCY_EXPONENTS.get(normalize_currency(currency), 2)


def to_minor_units(amount: Decimal | int | float | str, currency: str) -> int:
    """Convert a monetary amount to integer minor units using half-up rounding."""
    exp = currency_exponent(currency)
    dec = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    if not dec.is_finite():
        raise LedgerError(f"Amount must be finite, got {amount!r}")
    quantum = Decimal(10) ** (-exp)
    scaled = dec.quantize(quantum, rounding=ROUND_HALF_UP) * (Decimal(10) ** exp)
    return int(scaled)


def from_minor_units(minor: int, currency: str) -> Decimal:
    """Convert integer minor units back to a quantized Decimal."""
    exp = currency_exponent(currency)
    quantum = Decimal(10) ** (-exp)
    return (Decimal(minor) / (Decimal(10) ** exp)).quantize(quantum)


@dataclass(frozen=True)
class WalletBalance:
    """Snapshot of an agency wallet balance in a single currency."""

    agency_id: str
    currency: str
    available: Decimal
    escrow: Decimal
    total: Decimal
    updated_at: str


@dataclass(frozen=True)
class LedgerEntry:
    """Immutable audit record of a wallet or escrow state transition."""

    entry_id: str
    idempotency_key: str
    agency_id: str
    currency: str
    entry_type: str
    amount: Decimal
    balance_after: Decimal
    escrow_after: Decimal
    reference_id: str | None
    hold_id: str | None
    metadata: dict[str, Any]
    created_at: str
    idempotent_replay: bool = False


@dataclass(frozen=True)
class HoldRecord:
    """Escrow hold state for a pending or confirmed B2B booking."""

    hold_id: str
    agency_id: str
    currency: str
    amount: Decimal
    captured: Decimal
    released: Decimal
    remaining: Decimal
    status: str
    reference_id: str | None
    created_at: str
    updated_at: str


class Ledger:
    """SQLite-backed ACID multi-currency wallet and escrow ledger."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        self._conn = sqlite3.connect(
            self._db_path,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        if self._db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL;")
        self._init_schema()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS wallets (
                    agency_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    available_minor INTEGER NOT NULL DEFAULT 0 CHECK (available_minor >= 0),
                    escrow_minor INTEGER NOT NULL DEFAULT 0 CHECK (escrow_minor >= 0),
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (agency_id, currency)
                );

                CREATE TABLE IF NOT EXISTS holds (
                    hold_id TEXT PRIMARY KEY,
                    agency_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
                    captured_minor INTEGER NOT NULL DEFAULT 0 CHECK (captured_minor >= 0),
                    released_minor INTEGER NOT NULL DEFAULT 0 CHECK (released_minor >= 0),
                    status TEXT NOT NULL,
                    reference_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (agency_id, currency) REFERENCES wallets (agency_id, currency)
                );

                CREATE TABLE IF NOT EXISTS ledger_entries (
                    entry_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    request_fingerprint TEXT NOT NULL,
                    agency_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    entry_type TEXT NOT NULL,
                    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
                    balance_after_minor INTEGER NOT NULL CHECK (balance_after_minor >= 0),
                    escrow_after_minor INTEGER NOT NULL CHECK (escrow_after_minor >= 0),
                    reference_id TEXT,
                    hold_id TEXT,
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (agency_id, currency) REFERENCES wallets (agency_id, currency)
                );

                CREATE INDEX IF NOT EXISTS idx_ledger_agency_currency
                    ON ledger_entries (agency_id, currency, created_at);
                """
            )

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    @staticmethod
    def _validate_non_empty(value: str, field_name: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise LedgerError(f"{field_name} must be a non-empty string")
        return cleaned

    @staticmethod
    def _validate_positive_minor(
        amount: Decimal | int | float | str, currency: str
    ) -> int:
        minor = to_minor_units(amount, currency)
        if minor <= 0:
            raise LedgerError("Amount must be strictly positive")
        return minor

    @staticmethod
    def _fingerprint(
        entry_type: str,
        agency_id: str,
        currency: str,
        amount_minor: int,
        reference_id: str | None,
        hold_id: str | None,
    ) -> str:
        return "|".join(
            [
                entry_type,
                agency_id,
                currency,
                str(amount_minor),
                reference_id or "",
                hold_id or "",
            ]
        )

    def _row_to_entry(
        self, row: sqlite3.Row, *, idempotent_replay: bool = False
    ) -> LedgerEntry:
        ccy = row["currency"]
        return LedgerEntry(
            entry_id=row["entry_id"],
            idempotency_key=row["idempotency_key"],
            agency_id=row["agency_id"],
            currency=ccy,
            entry_type=row["entry_type"],
            amount=from_minor_units(row["amount_minor"], ccy),
            balance_after=from_minor_units(row["balance_after_minor"], ccy),
            escrow_after=from_minor_units(row["escrow_after_minor"], ccy),
            reference_id=row["reference_id"],
            hold_id=row["hold_id"],
            metadata=json.loads(row["metadata_json"]),
            created_at=row["created_at"],
            idempotent_replay=idempotent_replay,
        )

    def _row_to_hold(self, row: sqlite3.Row) -> HoldRecord:
        ccy = row["currency"]
        rem = row["amount_minor"] - row["captured_minor"] - row["released_minor"]
        return HoldRecord(
            hold_id=row["hold_id"],
            agency_id=row["agency_id"],
            currency=ccy,
            amount=from_minor_units(row["amount_minor"], ccy),
            captured=from_minor_units(row["captured_minor"], ccy),
            released=from_minor_units(row["released_minor"], ccy),
            remaining=from_minor_units(rem, ccy),
            status=row["status"],
            reference_id=row["reference_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _check_idempotency(
        self, idempotency_key: str, fingerprint: str
    ) -> LedgerEntry | None:
        row = self._conn.execute(
            "SELECT * FROM ledger_entries WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if row is None:
            return None
        if row["request_fingerprint"] != fingerprint:
            raise IdempotencyConflictError(
                f"Idempotency key {idempotency_key!r} already used with different parameters"
            )
        return self._row_to_entry(row, idempotent_replay=True)

    def _ensure_wallet_row(self, agency_id: str, currency: str) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM wallets WHERE agency_id = ? AND currency = ?",
            (agency_id, currency),
        ).fetchone()
        if row is not None:
            return row
        now = _utc_now_iso()
        self._conn.execute(
            """
            INSERT INTO wallets (agency_id, currency, available_minor, escrow_minor, updated_at)
            VALUES (?, ?, 0, 0, ?)
            """,
            (agency_id, currency, now),
        )
        return self._conn.execute(
            "SELECT * FROM wallets WHERE agency_id = ? AND currency = ?",
            (agency_id, currency),
        ).fetchone()

    def _require_wallet_row(self, agency_id: str, currency: str) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM wallets WHERE agency_id = ? AND currency = ?",
            (agency_id, currency),
        ).fetchone()
        if row is None:
            raise WalletNotFoundError(
                f"Wallet not found for agency={agency_id!r}, currency={currency!r}"
            )
        return row

    def _insert_entry(
        self,
        *,
        idempotency_key: str,
        fingerprint: str,
        agency_id: str,
        currency: str,
        entry_type: str,
        amount_minor: int,
        balance_after_minor: int,
        escrow_after_minor: int,
        reference_id: str | None,
        hold_id: str | None,
        metadata: dict[str, Any] | None,
    ) -> LedgerEntry:
        entry_id = f"led_{uuid.uuid4().hex[:16]}"
        now = _utc_now_iso()
        meta_json = json.dumps(metadata or {}, sort_keys=True)
        self._conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_id, idempotency_key, request_fingerprint,
                agency_id, currency, entry_type, amount_minor,
                balance_after_minor, escrow_after_minor,
                reference_id, hold_id, metadata_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id,
                idempotency_key,
                fingerprint,
                agency_id,
                currency,
                entry_type,
                amount_minor,
                balance_after_minor,
                escrow_after_minor,
                reference_id,
                hold_id,
                meta_json,
                now,
            ),
        )
        row = self._conn.execute(
            "SELECT * FROM ledger_entries WHERE entry_id = ?", (entry_id,)
        ).fetchone()
        return self._row_to_entry(row, idempotent_replay=False)

    def get_balance(self, agency_id: str, currency: str) -> WalletBalance:
        """Return current available and escrow balances for an agency wallet."""
        agency = self._validate_non_empty(agency_id, "agency_id")
        ccy = normalize_currency(currency)
        row = self._conn.execute(
            "SELECT * FROM wallets WHERE agency_id = ? AND currency = ?",
            (agency, ccy),
        ).fetchone()
        if row is None:
            raise WalletNotFoundError(
                f"Wallet not found for agency={agency!r}, currency={ccy!r}"
            )
        avail = from_minor_units(row["available_minor"], ccy)
        escrow = from_minor_units(row["escrow_minor"], ccy)
        return WalletBalance(
            agency_id=agency,
            currency=ccy,
            available=avail,
            escrow=escrow,
            total=avail + escrow,
            updated_at=row["updated_at"],
        )

    def credit(
        self,
        agency_id: str,
        currency: str,
        amount: Decimal | int | float | str,
        idempotency_key: str,
        reference_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> LedgerEntry:
        """Credit funds into an agency's available wallet balance (creates wallet if needed)."""
        agency = self._validate_non_empty(agency_id, "agency_id")
        idem = self._validate_non_empty(idempotency_key, "idempotency_key")
        ccy = normalize_currency(currency)
        amount_minor = self._validate_positive_minor(amount, ccy)
        fp = self._fingerprint("CREDIT", agency, ccy, amount_minor, reference_id, None)

        with self._transaction():
            replay = self._check_idempotency(idem, fp)
            if replay is not None:
                return replay
            wallet = self._ensure_wallet_row(agency, ccy)
            new_avail = wallet["available_minor"] + amount_minor
            escrow = wallet["escrow_minor"]
            self._conn.execute(
                "UPDATE wallets SET available_minor = ?, updated_at = ? WHERE agency_id = ? AND currency = ?",
                (new_avail, _utc_now_iso(), agency, ccy),
            )
            return self._insert_entry(
                idempotency_key=idem,
                fingerprint=fp,
                agency_id=agency,
                currency=ccy,
                entry_type="CREDIT",
                amount_minor=amount_minor,
                balance_after_minor=new_avail,
                escrow_after_minor=escrow,
                reference_id=reference_id,
                hold_id=None,
                metadata=metadata,
            )

    def debit(
        self,
        agency_id: str,
        currency: str,
        amount: Decimal | int | float | str,
        idempotency_key: str,
        reference_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> LedgerEntry:
        """Debit funds from an agency's available wallet balance, preventing overdrafts."""
        agency = self._validate_non_empty(agency_id, "agency_id")
        idem = self._validate_non_empty(idempotency_key, "idempotency_key")
        ccy = normalize_currency(currency)
        amount_minor = self._validate_positive_minor(amount, ccy)
        fp = self._fingerprint("DEBIT", agency, ccy, amount_minor, reference_id, None)

        with self._transaction():
            replay = self._check_idempotency(idem, fp)
            if replay is not None:
                return replay
            wallet = self._require_wallet_row(agency, ccy)
            if wallet["available_minor"] < amount_minor:
                raise InsufficientFundsError(
                    f"Insufficient {ccy} available balance for {agency}: "
                    f"available={from_minor_units(wallet['available_minor'], ccy)}, "
                    f"requested={from_minor_units(amount_minor, ccy)}"
                )
            new_avail = wallet["available_minor"] - amount_minor
            escrow = wallet["escrow_minor"]
            self._conn.execute(
                "UPDATE wallets SET available_minor = ?, updated_at = ? WHERE agency_id = ? AND currency = ?",
                (new_avail, _utc_now_iso(), agency, ccy),
            )
            return self._insert_entry(
                idempotency_key=idem,
                fingerprint=fp,
                agency_id=agency,
                currency=ccy,
                entry_type="DEBIT",
                amount_minor=amount_minor,
                balance_after_minor=new_avail,
                escrow_after_minor=escrow,
                reference_id=reference_id,
                hold_id=None,
                metadata=metadata,
            )

    def hold(
        self,
        agency_id: str,
        currency: str,
        amount: Decimal | int | float | str,
        idempotency_key: str,
        reference_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[HoldRecord, LedgerEntry]:
        """Place funds in escrow (available -> escrow) for a pending booking."""
        agency = self._validate_non_empty(agency_id, "agency_id")
        idem = self._validate_non_empty(idempotency_key, "idempotency_key")
        ccy = normalize_currency(currency)
        amount_minor = self._validate_positive_minor(amount, ccy)
        fp = self._fingerprint("HOLD", agency, ccy, amount_minor, reference_id, None)

        with self._transaction():
            replay = self._check_idempotency(idem, fp)
            if replay is not None:
                hold_row = self._conn.execute(
                    "SELECT * FROM holds WHERE hold_id = ?", (replay.hold_id,)
                ).fetchone()
                return self._row_to_hold(hold_row), replay

            wallet = self._require_wallet_row(agency, ccy)
            if wallet["available_minor"] < amount_minor:
                raise InsufficientFundsError(
                    f"Insufficient {ccy} available balance to hold for {agency}: "
                    f"available={from_minor_units(wallet['available_minor'], ccy)}, "
                    f"requested={from_minor_units(amount_minor, ccy)}"
                )
            new_avail = wallet["available_minor"] - amount_minor
            new_escrow = wallet["escrow_minor"] + amount_minor
            now = _utc_now_iso()
            hold_id = f"hold_{uuid.uuid4().hex[:16]}"
            self._conn.execute(
                "UPDATE wallets SET available_minor = ?, escrow_minor = ?, updated_at = ? "
                "WHERE agency_id = ? AND currency = ?",
                (new_avail, new_escrow, now, agency, ccy),
            )
            self._conn.execute(
                """
                INSERT INTO holds (
                    hold_id, agency_id, currency, amount_minor,
                    captured_minor, released_minor, status, reference_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 0, 0, 'HELD', ?, ?, ?)
                """,
                (hold_id, agency, ccy, amount_minor, reference_id, now, now),
            )
            entry = self._insert_entry(
                idempotency_key=idem,
                fingerprint=fp,
                agency_id=agency,
                currency=ccy,
                entry_type="HOLD",
                amount_minor=amount_minor,
                balance_after_minor=new_avail,
                escrow_after_minor=new_escrow,
                reference_id=reference_id,
                hold_id=hold_id,
                metadata=metadata,
            )
            hold_row = self._conn.execute(
                "SELECT * FROM holds WHERE hold_id = ?", (hold_id,)
            ).fetchone()
            return self._row_to_hold(hold_row), entry

    def capture(
        self,
        hold_id: str,
        idempotency_key: str,
        amount: Decimal | int | float | str | None = None,
        release_remainder: bool = True,
        metadata: dict[str, Any] | None = None,
    ) -> LedgerEntry:
        """Capture escrowed funds upon supplier booking confirmation."""
        hid = self._validate_non_empty(hold_id, "hold_id")
        idem = self._validate_non_empty(idempotency_key, "idempotency_key")

        with self._transaction():
            hold_row = self._conn.execute(
                "SELECT * FROM holds WHERE hold_id = ?", (hid,)
            ).fetchone()
            if hold_row is None:
                raise HoldNotFoundError(f"Hold not found: {hid!r}")

            agency = hold_row["agency_id"]
            ccy = hold_row["currency"]
            remaining_minor = (
                hold_row["amount_minor"]
                - hold_row["captured_minor"]
                - hold_row["released_minor"]
            )
            capture_minor = (
                remaining_minor
                if amount is None
                else self._validate_positive_minor(amount, ccy)
            )
            fp = self._fingerprint(
                "CAPTURE", agency, ccy, capture_minor, hold_row["reference_id"], hid
            )
            replay = self._check_idempotency(idem, fp)
            if replay is not None:
                return replay

            if hold_row["status"] not in ("HELD", "PARTIALLY_CAPTURED"):
                raise InvalidHoldStateError(
                    f"Cannot capture hold {hid!r} in status {hold_row['status']!r}"
                )
            if capture_minor > remaining_minor:
                raise InsufficientFundsError(
                    f"Capture amount {from_minor_units(capture_minor, ccy)} exceeds "
                    f"remaining hold {from_minor_units(remaining_minor, ccy)}"
                )

            wallet = self._require_wallet_row(agency, ccy)
            new_captured = hold_row["captured_minor"] + capture_minor
            extra_release = (
                (remaining_minor - capture_minor) if release_remainder else 0
            )
            new_released = hold_row["released_minor"] + extra_release
            total_escrow_deduction = capture_minor + extra_release

            new_escrow = wallet["escrow_minor"] - total_escrow_deduction
            new_avail = wallet["available_minor"] + extra_release
            now = _utc_now_iso()

            if new_captured + new_released >= hold_row["amount_minor"]:
                new_status = "CAPTURED"
            else:
                new_status = "PARTIALLY_CAPTURED"

            self._conn.execute(
                "UPDATE wallets SET available_minor = ?, escrow_minor = ?, updated_at = ? "
                "WHERE agency_id = ? AND currency = ?",
                (new_avail, new_escrow, now, agency, ccy),
            )
            self._conn.execute(
                "UPDATE holds SET captured_minor = ?, released_minor = ?, status = ?, updated_at = ? "
                "WHERE hold_id = ?",
                (new_captured, new_released, new_status, now, hid),
            )
            return self._insert_entry(
                idempotency_key=idem,
                fingerprint=fp,
                agency_id=agency,
                currency=ccy,
                entry_type="CAPTURE",
                amount_minor=capture_minor,
                balance_after_minor=new_avail,
                escrow_after_minor=new_escrow,
                reference_id=hold_row["reference_id"],
                hold_id=hid,
                metadata=metadata,
            )

    def release_hold(
        self,
        hold_id: str,
        idempotency_key: str,
        metadata: dict[str, Any] | None = None,
    ) -> LedgerEntry:
        """Release all remaining escrowed funds back to the agency's available balance."""
        hid = self._validate_non_empty(hold_id, "hold_id")
        idem = self._validate_non_empty(idempotency_key, "idempotency_key")

        with self._transaction():
            hold_row = self._conn.execute(
                "SELECT * FROM holds WHERE hold_id = ?", (hid,)
            ).fetchone()
            if hold_row is None:
                raise HoldNotFoundError(f"Hold not found: {hid!r}")

            agency = hold_row["agency_id"]
            ccy = hold_row["currency"]
            remaining_minor = (
                hold_row["amount_minor"]
                - hold_row["captured_minor"]
                - hold_row["released_minor"]
            )
            fp = self._fingerprint(
                "RELEASE", agency, ccy, remaining_minor, hold_row["reference_id"], hid
            )
            replay = self._check_idempotency(idem, fp)
            if replay is not None:
                return replay

            if remaining_minor <= 0 or hold_row["status"] in ("CAPTURED", "RELEASED"):
                raise InvalidHoldStateError(
                    f"Hold {hid!r} has no remaining funds to release (status={hold_row['status']!r})"
                )

            wallet = self._require_wallet_row(agency, ccy)
            new_avail = wallet["available_minor"] + remaining_minor
            new_escrow = wallet["escrow_minor"] - remaining_minor
            new_released = hold_row["released_minor"] + remaining_minor
            now = _utc_now_iso()

            self._conn.execute(
                "UPDATE wallets SET available_minor = ?, escrow_minor = ?, updated_at = ? "
                "WHERE agency_id = ? AND currency = ?",
                (new_avail, new_escrow, now, agency, ccy),
            )
            self._conn.execute(
                "UPDATE holds SET released_minor = ?, status = 'RELEASED', updated_at = ? "
                "WHERE hold_id = ?",
                (new_released, now, hid),
            )
            return self._insert_entry(
                idempotency_key=idem,
                fingerprint=fp,
                agency_id=agency,
                currency=ccy,
                entry_type="RELEASE",
                amount_minor=remaining_minor,
                balance_after_minor=new_avail,
                escrow_after_minor=new_escrow,
                reference_id=hold_row["reference_id"],
                hold_id=hid,
                metadata=metadata,
            )

    def refund(
        self,
        agency_id: str,
        currency: str,
        amount: Decimal | int | float | str,
        idempotency_key: str,
        reference_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> LedgerEntry:
        """Refund captured booking funds back into the agency's available balance."""
        agency = self._validate_non_empty(agency_id, "agency_id")
        idem = self._validate_non_empty(idempotency_key, "idempotency_key")
        ccy = normalize_currency(currency)
        amount_minor = self._validate_positive_minor(amount, ccy)
        fp = self._fingerprint("REFUND", agency, ccy, amount_minor, reference_id, None)

        with self._transaction():
            replay = self._check_idempotency(idem, fp)
            if replay is not None:
                return replay
            wallet = self._require_wallet_row(agency, ccy)
            new_avail = wallet["available_minor"] + amount_minor
            escrow = wallet["escrow_minor"]
            self._conn.execute(
                "UPDATE wallets SET available_minor = ?, updated_at = ? WHERE agency_id = ? AND currency = ?",
                (new_avail, _utc_now_iso(), agency, ccy),
            )
            return self._insert_entry(
                idempotency_key=idem,
                fingerprint=fp,
                agency_id=agency,
                currency=ccy,
                entry_type="REFUND",
                amount_minor=amount_minor,
                balance_after_minor=new_avail,
                escrow_after_minor=escrow,
                reference_id=reference_id,
                hold_id=None,
                metadata=metadata,
            )

    def get_hold(self, hold_id: str) -> HoldRecord:
        """Fetch an escrow hold record by ID."""
        row = self._conn.execute(
            "SELECT * FROM holds WHERE hold_id = ?", (hold_id,)
        ).fetchone()
        if row is None:
            raise HoldNotFoundError(f"Hold not found: {hold_id!r}")
        return self._row_to_hold(row)

    def get_statement(
        self, agency_id: str, currency: str | None = None
    ) -> list[LedgerEntry]:
        """Return chronological ledger entries for an agency (optionally filtered by currency)."""
        agency = self._validate_non_empty(agency_id, "agency_id")
        if currency is not None:
            ccy = normalize_currency(currency)
            rows = self._conn.execute(
                "SELECT * FROM ledger_entries WHERE agency_id = ? AND currency = ? ORDER BY rowid ASC",
                (agency, ccy),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM ledger_entries WHERE agency_id = ? ORDER BY rowid ASC",
                (agency,),
            ).fetchall()
        return [self._row_to_entry(r) for r in rows]
