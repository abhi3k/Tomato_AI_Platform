import asyncio
import logging
import os

from redis.asyncio import Redis

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("tomato-worker")


async def run() -> None:
    redis = Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    queue = os.getenv("REDIS_QUEUE", "tomato:jobs")
    try:
        logger.info("Waiting for jobs on Redis queue %s", queue)
        while True:
            job = await redis.blpop(queue)
            if job is not None:
                logger.info("Received job payload: %s", job[1].decode("utf-8", errors="replace"))
    finally:
        await redis.aclose()


if __name__ == "__main__":
    asyncio.run(run())
