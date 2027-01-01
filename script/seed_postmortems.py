import asyncio
import json
from pathlib import Path
from typing import NotRequired, TypedDict

from dotenv import load_dotenv
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database.database import get_engine, get_session_factory
from app.models.postmortem import Postmortem
from app.service.embedding_service import get_embedding_service

load_dotenv()

DATA_FILE = Path(__file__).resolve().parents[1] / "postmortems.json"


class CuratedPostmortem(TypedDict):
    service_name: str
    error_type: str
    summary: str
    verified_resolution: NotRequired[str]


def load_postmortems() -> list[CuratedPostmortem]:
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


async def seed_postmortems(sessions: async_sessionmaker[AsyncSession]) -> int:
    postmortems = load_postmortems()
    inserted = 0
    async with sessions.begin() as db:
        # Serialize seed writers while keeping the corpus readable by retrieval.
        await db.execute(text("LOCK TABLE postmortems IN SHARE ROW EXCLUSIVE MODE"))
        stored = (await db.scalars(select(Postmortem).order_by(Postmortem.id))).all()
        by_content = {}
        for record in stored:
            by_content.setdefault(
                (record.service_name, record.error_type, record.summary), record
            )

        for pm in postmortems:
            key = (pm["service_name"], pm["error_type"], pm["summary"])
            record = by_content.get(key)
            if record is None:
                record = Postmortem(
                    service_name=pm["service_name"],
                    error_type=pm["error_type"],
                    summary=pm["summary"],
                    embedding=get_embedding_service().embed_text(pm["summary"]),
                )
                db.add(record)
                by_content[key] = record
                inserted += 1
            if record.verified_resolution is None:
                record.verified_resolution = pm.get("verified_resolution")
    return inserted


async def seed() -> None:
    try:
        inserted = await seed_postmortems(get_session_factory())
        print(f"Inserted {inserted} new curated postmortems.")
    finally:
        await get_engine().dispose()


if __name__ == "__main__":
    asyncio.run(seed())
