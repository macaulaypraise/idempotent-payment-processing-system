"""The topics this system publishes to, created and sized on purpose.

Auto-creation gives `payments.v1` one partition, and a consumer group can
only spread one partition over one charger: captures were serial, about 20/s
on the bench machine, whatever the number of chargers (docs/benchmarks.md).
The relay ensures the topics before it publishes:

- a missing topic is created with its partition count;
- an existing topic with fewer partitions is grown (Kafka cannot shrink one);
- an existing topic with more is left alone.

Events are keyed by payment id (`key_for`), so every event of one payment
lands on one partition and keeps its order. Growing a topic remaps keys:
events already queued for a payment can be handled after a newer one on its
new partition. That is safe here, because every handler is idempotent and
checks state under the payment's row lock, but it is why growth is logged.

Clients see new partitions only when they refresh metadata (every 5 minutes
by default); restart the relays and chargers after growing a topic in place.
"""

from typing import Any, Protocol

import structlog
from aiokafka.admin import NewPartitions, NewTopic
from aiokafka.errors import TopicAlreadyExistsError

logger = structlog.get_logger()


def wanted_topics(payments_partitions: int) -> dict[str, int]:
    return {"payments.v1": payments_partitions, "ledger.v1": 1, "dlq.v1": 1}


class Admin(Protocol):
    async def list_topics(self) -> Any: ...
    async def describe_topics(self, topics: list[str] | None = None) -> Any: ...
    async def create_topics(self, new_topics: list[NewTopic]) -> Any: ...
    async def create_partitions(
        self, topic_partitions: dict[str, NewPartitions]
    ) -> Any: ...


async def ensure_topics(
    admin: Admin, wanted: dict[str, int], replication_factor: int = 1
) -> dict[str, str]:
    """Create or grow each topic; returns what was done, per topic."""
    done: dict[str, str] = {}
    existing = set(await admin.list_topics())
    missing = [name for name in wanted if name not in existing]
    for name in missing:
        try:
            await admin.create_topics(
                [NewTopic(name, wanted[name], replication_factor)]
            )
            done[name] = f"created with {wanted[name]} partitions"
        except TopicAlreadyExistsError:  # another relay won the race
            existing.add(name)
    present = [name for name in wanted if name in existing]
    if present:
        for topic in await admin.describe_topics(present):
            name = topic["topic"]
            have = len(topic["partitions"])
            if have < wanted[name]:
                await admin.create_partitions(
                    {name: NewPartitions(total_count=wanted[name])}
                )
                done[name] = f"grown from {have} to {wanted[name]} partitions"
                logger.warning(
                    "kafka_topic_grown",
                    topic=name,
                    partitions_before=have,
                    partitions=wanted[name],
                    note="restart relays and chargers to use the new partitions",
                )
            else:
                done[name] = f"has {have} partitions"
    return done
