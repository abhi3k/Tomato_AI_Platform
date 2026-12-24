import asyncio
import logging

from sqlalchemy import text

from .migrations import apply_gateway_migrations, ensure_team_constraint_schema
from .models import Base
from .session import create_database_engine

logger = logging.getLogger(__name__)


async def initialize_database(database_url: str | None = None) -> None:
    engine = create_database_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await connection.run_sync(Base.metadata.create_all)
        await ensure_team_constraint_schema(engine)
        await apply_gateway_migrations(engine)
        logger.info("Tomato gateway database schema is initialized")
    finally:
        await engine.dispose()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(initialize_database())


if __name__ == "__main__":
    main()
