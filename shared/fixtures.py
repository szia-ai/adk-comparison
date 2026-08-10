"""Fixture loading and store initialization.

``python -m shared.fixtures`` rebuilds the shared SQLite store from the
canonical fixtures in ``data/`` — run by ``make setup`` and before every UAT
run so sessions start from a clean slate.
"""

from pathlib import Path

from data.store import (
    ObjectionEntry,
    create_schema,
    get_engine,
    load_debtor_fixtures,
    load_objection_entries,
    reset_schema,
    seed_debtors,
)


def load_debtors() -> list[dict]:
    """Return the canonical debtor fixtures (parsed ``data/debtors.json``)."""
    return load_debtor_fixtures()


def load_objections() -> list[ObjectionEntry]:
    """Return the 10 canonical objection KB entries (unscored)."""
    return [
        ObjectionEntry(index=i, title=t, guidance=g, score=0.0)
        for i, t, g in load_objection_entries()
    ]


def init_store(db_path: Path | None = None, *, reset: bool = True) -> None:
    """(Re)build the shared store and seed the debtor fixtures.

    Args:
        db_path: Store database file; defaults to ``STORE_DB_PATH``.
        reset: Drop existing tables first, controlling whether agreements and
            deferral usage from earlier runs survive.
    """
    engine = get_engine(db_path)
    if reset:
        reset_schema(engine)
    else:
        create_schema(engine)
    seed_debtors(engine, load_debtors())


if __name__ == "__main__":
    init_store()
    debtors = load_debtors()
    objections = load_objections()
    print(f"Store initialized: {len(debtors)} debtors, {len(objections)} KB entries.")
