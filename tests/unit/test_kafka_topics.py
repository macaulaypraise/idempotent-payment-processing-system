"""app.core.kafka_topics: topics are created, grown, never shrunk."""

from typing import Any

from aiokafka.admin import NewPartitions, NewTopic
from aiokafka.errors import TopicAlreadyExistsError

from app.core.kafka_topics import ensure_topics, wanted_topics
from app.services.outbox_poller import key_for


class FakeAdmin:
    def __init__(self, topics: dict[str, int], race: bool = False) -> None:
        self.topics = dict(topics)
        self.race = race  # another relay creates the topic first
        self.created: list[tuple[str, int, int]] = []
        self.grown: dict[str, int] = {}

    async def list_topics(self) -> list[str]:
        return list(self.topics)

    async def describe_topics(self, topics: list[str] | None = None) -> list[Any]:
        names = topics or list(self.topics)
        return [
            {
                "topic": n,
                "partitions": [{"partition": i} for i in range(self.topics[n])],
            }
            for n in names
        ]

    async def create_topics(self, new_topics: list[NewTopic]) -> None:
        for topic in new_topics:
            if self.race:
                self.topics[topic.name] = topic.num_partitions
                raise TopicAlreadyExistsError
            self.created.append(
                (topic.name, topic.num_partitions, topic.replication_factor)
            )
            self.topics[topic.name] = topic.num_partitions

    async def create_partitions(
        self, topic_partitions: dict[str, NewPartitions]
    ) -> None:
        for name, spec in topic_partitions.items():
            self.grown[name] = spec.total_count
            self.topics[name] = spec.total_count


async def test_missing_topics_are_created_with_their_partitions() -> None:
    admin = FakeAdmin({})
    done = await ensure_topics(admin, wanted_topics(6), replication_factor=3)
    assert ("payments.v1", 6, 3) in admin.created
    assert ("dlq.v1", 1, 3) in admin.created
    assert done["payments.v1"] == "created with 6 partitions"


async def test_an_auto_created_single_partition_topic_is_grown() -> None:
    """The state every stack before v2.1 is in."""
    admin = FakeAdmin({"payments.v1": 1, "ledger.v1": 1, "dlq.v1": 1})
    done = await ensure_topics(admin, wanted_topics(6))
    assert admin.grown == {"payments.v1": 6}
    assert done["payments.v1"] == "grown from 1 to 6 partitions"
    assert admin.created == []


async def test_a_bigger_topic_is_left_alone_and_a_rerun_does_nothing() -> None:
    admin = FakeAdmin({"payments.v1": 12, "ledger.v1": 1, "dlq.v1": 1})
    assert (await ensure_topics(admin, wanted_topics(6)))["payments.v1"] == (
        "has 12 partitions"
    )
    assert admin.grown == {}  # Kafka cannot shrink a topic, and we do not try


async def test_losing_the_creation_race_to_another_relay_is_fine() -> None:
    admin = FakeAdmin({}, race=True)
    done = await ensure_topics(admin, {"payments.v1": 6})
    assert done["payments.v1"] == "has 6 partitions"


def test_every_event_of_one_payment_has_one_key() -> None:
    """Same key, same partition: a payment's events keep their order."""

    class Event:
        def __init__(self, event_type: str, payload: dict[str, str]) -> None:
            self.id = "e"
            self.event_type = event_type
            self.payload = payload

    payment = "8f8c1f5e-0000-4000-8000-000000000001"
    keys = {
        key_for(Event(kind, {"payment_id": payment, "id": other}))
        for kind, other in (
            ("payment.initiated", payment),
            ("refund.created", "refund-1"),
            ("payment.captured", payment),
        )
    }
    assert keys == {payment.encode()}
