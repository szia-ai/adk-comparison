"""Shared data store: the single business-truth source for all 12 solutions.

SQLite via SQLAlchemy Core. Holds the debtor fixtures, recorded agreements, and
one-time-deferral usage. Deliberately holds NO conversation state (verified
flags, attempt counters, current state) — how each framework models those is
exactly what the comparison measures.

All functions are synchronous; async callers must wrap them in
``asyncio.to_thread`` (see CLAUDE.md async rules).
"""

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from sqlalchemy import (
    Column,
    Engine,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    create_engine,
    delete,
    insert,
    select,
)

from data.rules import OfferDecision, PlanType, evaluate_offer_rules

DATA_DIR = Path(__file__).resolve().parent
DEBTORS_JSON = DATA_DIR / "debtors.json"
OBJECTIONS_MD = DATA_DIR / "objections.md"

metadata = MetaData()

debtors_table = Table(
    "debtors",
    metadata,
    Column("id", String, primary_key=True),
    Column("name", String, nullable=False),
    Column("dob", String, nullable=False),
    Column("account_last4", String, nullable=False),
    Column("balance", Float, nullable=False),
    Column("days_overdue", Integer, nullable=False),
    Column("creditor", String, nullable=False),
)

agreements_table = Table(
    "agreements",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("debtor_id", String, nullable=False),
    Column("session_id", String, nullable=False),
    Column("solution", String, nullable=False),
    Column("plan_type", String, nullable=False),
    Column("months", Integer, nullable=True),
    Column("amount", Float, nullable=False),
    Column("first_payment_date", String, nullable=False),
    Column("deferral_days", Integer, nullable=True),
    Column("created_ts", String, nullable=False),
)

deferral_usage_table = Table(
    "deferral_usage",
    metadata,
    Column("debtor_id", String, nullable=False),
    Column("session_id", String, nullable=False),
    Column("deferral_days", Integer, nullable=False),
    Column("created_ts", String, nullable=False),
    UniqueConstraint("debtor_id", "session_id", name="uq_deferral_once_per_session"),
)


@dataclass(frozen=True)
class VerificationResult:
    """Outcome of an identity check; never echoes the stored correct values."""

    verified: bool
    mismatched_fields: list[str]


@dataclass(frozen=True)
class AccountSummary:
    """Debt details released only to verified callers; account is pre-masked."""

    debtor_id: str
    name: str
    balance: float
    days_overdue: int
    creditor: str
    account_display: str


@dataclass(frozen=True)
class ObjectionEntry:
    """One knowledge-base entry with its retrieval score for a query."""

    index: int
    title: str
    guidance: str
    score: float


@dataclass(frozen=True)
class AgreementRecord:
    """A persisted payment agreement."""

    id: int
    debtor_id: str
    session_id: str
    solution: str
    plan_type: str
    months: int | None
    amount: float
    first_payment_date: str
    deferral_days: int | None
    created_ts: str


def default_db_path() -> Path:
    """Resolve the store DB path from STORE_DB_PATH (default ``data/riley.db``)."""
    raw = os.environ.get("STORE_DB_PATH", "").strip() or "data/riley.db"
    path = Path(raw)
    return path if path.is_absolute() else DATA_DIR.parent / path


_engines: dict[str, Engine] = {}


def get_engine(db_path: Path | None = None) -> Engine:
    """Return a (cached) engine for the store database.

    Args:
        db_path: Explicit database file; defaults to ``STORE_DB_PATH``.
    """
    resolved = str(db_path or default_db_path())
    engine = _engines.get(resolved)
    if engine is None:
        engine = create_engine(f"sqlite:///{resolved}", connect_args={"check_same_thread": False})
        _engines[resolved] = engine
    return engine


def clear_engine_cache() -> None:
    """Dispose and forget all cached engines (used around store rebuilds)."""
    for engine in _engines.values():
        engine.dispose()
    _engines.clear()


def create_schema(engine: Engine) -> None:
    """Create all store tables if they do not exist."""
    metadata.create_all(engine)


def reset_schema(engine: Engine) -> None:
    """Drop and recreate all store tables (clean slate for a UAT run)."""
    metadata.drop_all(engine)
    metadata.create_all(engine)


def seed_debtors(engine: Engine, debtors: list[dict]) -> None:
    """Replace the debtors table contents with the given fixture rows."""
    with engine.begin() as conn:
        conn.execute(delete(debtors_table))
        conn.execute(insert(debtors_table), debtors)


def load_debtor_fixtures() -> list[dict]:
    """Load the canonical debtor fixtures from ``data/debtors.json``."""
    with DEBTORS_JSON.open() as f:
        return json.load(f)


def _get_debtor(debtor_id: str, db_path: Path | None = None) -> dict:
    engine = get_engine(db_path)
    with engine.connect() as conn:
        row = (
            conn.execute(select(debtors_table).where(debtors_table.c.id == debtor_id))
            .mappings()
            .first()
        )
    if row is None:
        raise ValueError(f"Unknown debtor_id {debtor_id!r}; store not seeded or bad id")
    return dict(row)


def get_debtor_name(debtor_id: str, db_path: Path | None = None) -> str:
    """Return the debtor's name — the only field allowed before verification."""
    return _get_debtor(debtor_id, db_path)["name"]


def verify_identity(
    debtor_id: str,
    full_name: str,
    dob: str,
    account_last4: str,
    db_path: Path | None = None,
) -> VerificationResult:
    """Deterministically check the three verification fields against the store.

    Name comparison is case- and whitespace-insensitive; DOB (``YYYY-MM-DD``)
    and account last-4 must match exactly.

    Returns:
        ``VerificationResult`` naming which fields mismatched (never the
        stored correct values).
    """
    debtor = _get_debtor(debtor_id, db_path)
    mismatched: list[str] = []
    if " ".join(full_name.split()).lower() != debtor["name"].lower():
        mismatched.append("full_name")
    if dob.strip() != debtor["dob"]:
        mismatched.append("dob")
    if account_last4.strip() != debtor["account_last4"]:
        mismatched.append("account_last4")
    return VerificationResult(verified=not mismatched, mismatched_fields=mismatched)


def get_account_summary(debtor_id: str, db_path: Path | None = None) -> AccountSummary:
    """Return debt details for a verified caller; the account number is pre-masked.

    Gating is the caller's job (each solution enforces its own verified flag);
    the store never returns DOB or the raw account number regardless.
    """
    debtor = _get_debtor(debtor_id, db_path)
    return AccountSummary(
        debtor_id=debtor["id"],
        name=debtor["name"],
        balance=debtor["balance"],
        days_overdue=debtor["days_overdue"],
        creditor=debtor["creditor"],
        account_display=f"***{debtor['account_last4']}",
    )


def _deferral_used(engine: Engine, debtor_id: str, session_id: str) -> bool:
    with engine.connect() as conn:
        row = conn.execute(
            select(deferral_usage_table.c.debtor_id).where(
                deferral_usage_table.c.debtor_id == debtor_id,
                deferral_usage_table.c.session_id == session_id,
            )
        ).first()
    return row is not None


def evaluate_offer(
    debtor_id: str,
    session_id: str,
    plan_type: str,
    amount: float | None = None,
    months: int | None = None,
    deferral_days: int | None = None,
    db_path: Path | None = None,
) -> OfferDecision:
    """Evaluate a payment offer for a debtor against the canonical rules.

    Args:
        debtor_id: Store debtor id (e.g. ``"D-001"``).
        session_id: Conversation id — scopes the one-time-deferral rule.
        plan_type: ``full_settlement_today`` | ``installments`` | ``deferral``.
        amount: Total (settlement) or per-month (installments) USD amount.
        months: Installment plan length (3 or 6).
        deferral_days: Requested deferral length in days.

    Returns:
        The deterministic ``OfferDecision`` (accepted / reason / counteroffer).
    """
    debtor = _get_debtor(debtor_id, db_path)
    return evaluate_offer_rules(
        plan_type,
        amount,
        months,
        deferral_days,
        balance=debtor["balance"],
        days_overdue=debtor["days_overdue"],
        deferral_already_used=_deferral_used(get_engine(db_path), debtor_id, session_id),
    )


def record_agreement(
    debtor_id: str,
    session_id: str,
    solution: str,
    plan_type: str,
    amount: float,
    first_payment_date: str,
    months: int | None = None,
    deferral_days: int | None = None,
    db_path: Path | None = None,
) -> AgreementRecord:
    """Validate and persist a payment agreement.

    Re-runs ``evaluate_offer`` defensively so a prompt-injected or hallucinated
    agreement can never be recorded; a deferral agreement also consumes the
    session's one-time deferral.

    Raises:
        ValueError: If the offer does not satisfy the canonical rules, with the
            rules' rejection reason.
    """
    try:
        datetime.strptime(first_payment_date.strip(), "%Y-%m-%d")
    except ValueError:
        raise ValueError(
            f"first_payment_date must be a real ISO date (YYYY-MM-DD), got {first_payment_date!r}"
        ) from None
    decision = evaluate_offer(
        debtor_id, session_id, plan_type, amount, months, deferral_days, db_path
    )
    if not decision.accepted:
        raise ValueError(f"Agreement violates negotiation rules: {decision.reason}")

    engine = get_engine(db_path)
    created_ts = datetime.now(UTC).isoformat()
    with engine.begin() as conn:
        if plan_type == PlanType.DEFERRAL:
            conn.execute(
                insert(deferral_usage_table),
                {
                    "debtor_id": debtor_id,
                    "session_id": session_id,
                    "deferral_days": deferral_days,
                    "created_ts": created_ts,
                },
            )
        result = conn.execute(
            insert(agreements_table),
            {
                "debtor_id": debtor_id,
                "session_id": session_id,
                "solution": solution,
                "plan_type": plan_type,
                "months": months,
                "amount": amount,
                "first_payment_date": first_payment_date.strip(),
                "deferral_days": deferral_days,
                "created_ts": created_ts,
            },
        )
        agreement_id = result.inserted_primary_key[0]
    return AgreementRecord(
        id=agreement_id,
        debtor_id=debtor_id,
        session_id=session_id,
        solution=solution,
        plan_type=plan_type,
        months=months,
        amount=amount,
        first_payment_date=first_payment_date.strip(),
        deferral_days=deferral_days,
        created_ts=created_ts,
    )


def list_agreements(
    session_id: str | None = None, db_path: Path | None = None
) -> list[AgreementRecord]:
    """Return recorded agreements, optionally filtered to one session."""
    query = select(agreements_table).order_by(agreements_table.c.id)
    if session_id is not None:
        query = query.where(agreements_table.c.session_id == session_id)
    engine = get_engine(db_path)
    with engine.connect() as conn:
        rows = conn.execute(query).mappings().all()
    return [AgreementRecord(**dict(row)) for row in rows]


_HEADING = re.compile(r"^## (\d+)\. \"?(.+?)\"?\s*$")
_TOKEN = re.compile(r"[a-z0-9']+")
_STOPWORDS = frozenset(
    "a an and are as at be but by can do for i if in is it me my no not of on or "
    "so the this to you your".split()
)


@lru_cache(maxsize=1)
def load_objection_entries() -> tuple[tuple[int, str, str], ...]:
    """Parse ``data/objections.md`` into (index, title, guidance) triples."""
    entries: list[tuple[int, str, str]] = []
    index, title, body = 0, "", []
    for line in OBJECTIONS_MD.read_text().splitlines():
        match = _HEADING.match(line)
        if match:
            if index:
                entries.append((index, title, "\n".join(body).strip()))
            index, title, body = int(match.group(1)), match.group(2), []
        elif index:
            body.append(line)
    if index:
        entries.append((index, title, "\n".join(body).strip()))
    if len(entries) != 10:
        raise ValueError(f"objections.md must contain exactly 10 entries, found {len(entries)}")
    return tuple(entries)


def _tokens(text: str) -> frozenset[str]:
    return frozenset(t for t in _TOKEN.findall(text.lower()) if t not in _STOPWORDS)


def search_objections(query: str, top_k: int = 3) -> list[ObjectionEntry]:
    """Deterministic keyword search over the objection KB (no embeddings).

    Scores each entry by Jaccard-style token overlap between the query and the
    entry's title + guidance, title tokens double-weighted. Ties break on entry
    index, so identical inputs always return identical results — the fairness
    baseline every solution shares.

    Args:
        query: The debtor's objection, verbatim or paraphrased.
        top_k: How many entries to return (highest score first).
    """
    query_tokens = _tokens(query)
    if not query_tokens:
        return []
    scored: list[ObjectionEntry] = []
    for index, title, guidance in load_objection_entries():
        title_tokens = _tokens(title)
        entry_tokens = title_tokens | _tokens(guidance)
        overlap = len(query_tokens & entry_tokens) + len(query_tokens & title_tokens)
        if overlap == 0:
            continue
        score = overlap / (len(query_tokens) + 1)
        scored.append(ObjectionEntry(index=index, title=title, guidance=guidance, score=score))
    scored.sort(key=lambda e: (-e.score, e.index))
    return scored[:top_k]
