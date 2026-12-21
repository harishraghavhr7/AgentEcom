"""
CLI tool to replay dead-lettered RabbitMQ jobs back to their primary exchange.

Usage:
    python -m agentecom.ops.replay_dlq --queue catalog.index.dlq --max-messages 100
"""

import argparse
import asyncio
import logging

from agentecom.core.rabbitmq import ALL_DLQS, close_rabbitmq_connections, replay_dlq

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("agentecom.ops.replay_dlq")


async def _run(queue: str, max_messages: int) -> int:
    try:
        replayed = await replay_dlq(queue, max_messages=max_messages)
        logger.info("Replayed %s message(s) from DLQ '%s'.", replayed, queue)
        return replayed
    finally:
        await close_rabbitmq_connections()


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay dead-lettered RabbitMQ messages.")
    parser.add_argument("--queue", required=True, choices=list(ALL_DLQS), help="DLQ name to replay")
    parser.add_argument("--max-messages", type=int, default=100, help="Maximum messages to replay")
    args = parser.parse_args()
    asyncio.run(_run(args.queue, args.max_messages))


if __name__ == "__main__":
    main()
