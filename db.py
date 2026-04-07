"""Database models and setup for the soccer arbitrage monitor.

Run `python -m app.db init` to create tables.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from typing import Optional

from dotenv import load_dotenv
from sqlalchemy import (
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import DeclarativeBase, Session, relationship, sessionmaker

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./soccer_arb.db")

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


class Market(Base):
    """A normalized market from either venue."""

    __tablename__ = "markets"

    id = Column(Integer, primary_key=True)
    venue = Column(String(16), nullable=False)  # 'polymarket' | 'kalshi'
    venue_market_id = Column(String(128), nullable=False)
    question = Column(Text, nullable=False)
    description = Column(Text, default="")
    kickoff_time = Column(DateTime, nullable=True)
    home_team = Column(String(128), nullable=True)
    away_team = Column(String(128), nullable=True)
    league = Column(String(64), nullable=True)

    yes_bid = Column(Float, nullable=True)
    yes_ask = Column(Float, nullable=True)
    no_bid = Column(Float, nullable=True)
    no_ask = Column(Float, nullable=True)

    # JSON-encoded order book: {"yes": [[price, size], ...], "no": [[price, size], ...]}
    order_book_json = Column(Text, default="{}")

    raw_json = Column(Text, default="{}")
    last_updated = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("venue", "venue_market_id", name="uq_market_venue_id"),
        Index("ix_markets_kickoff", "kickoff_time"),
    )

    def order_book(self) -> dict:
        try:
            return json.loads(self.order_book_json or "{}")
        except json.JSONDecodeError:
            return {}


class MarketMatch(Base):
    """A confirmed economic equivalence between a Polymarket and a Kalshi market."""

    __tablename__ = "market_matches"

    id = Column(Integer, primary_key=True)
    polymarket_id = Column(Integer, ForeignKey("markets.id"), nullable=False)
    kalshi_id = Column(Integer, ForeignKey("markets.id"), nullable=False)

    confidence = Column(Float, nullable=False)
    equivalent = Column(Integer, nullable=False)  # 0 or 1
    reasoning = Column(Text, default="")
    model_version = Column(String(64), default="")

    created_at = Column(DateTime, default=datetime.utcnow)

    polymarket = relationship("Market", foreign_keys=[polymarket_id])
    kalshi = relationship("Market", foreign_keys=[kalshi_id])

    __table_args__ = (
        UniqueConstraint("polymarket_id", "kalshi_id", name="uq_match_pair"),
    )


class ArbitrageOpportunity(Base):
    """A snapshot of an evaluated arbitrage edge for a matched pair."""

    __tablename__ = "arbitrage_opportunities"

    id = Column(Integer, primary_key=True)
    match_id = Column(Integer, ForeignKey("market_matches.id"), nullable=False)

    direction = Column(String(32), nullable=False)  # 'poly_yes_kalshi_no' | 'poly_no_kalshi_yes'
    gross_edge = Column(Float, nullable=False)
    net_edge = Column(Float, nullable=False)
    max_size = Column(Integer, nullable=False)

    poly_price = Column(Float, nullable=False)
    kalshi_price = Column(Float, nullable=False)

    snapshot_json = Column(Text, default="{}")
    evaluated_at = Column(DateTime, default=datetime.utcnow)

    match = relationship("MarketMatch")


def get_session() -> Session:
    return SessionLocal()


def init_db() -> None:
    Base.metadata.create_all(bind=engine)
    print(f"Initialized database at {DATABASE_URL}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "init":
        init_db()
    else:
        print("Usage: python -m app.db init")
        sys.exit(1)
