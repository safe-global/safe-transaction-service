# SPDX-License-Identifier: FSL-1.1-MIT
import json
import time
from unittest import mock
from uuid import uuid4

from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings

import gevent
from kombu import Connection, Exchange, Queue
from kombu.exceptions import LimitExceeded
from kombu.pools import get_limit

from ...utils.request_context import SAFE_REQ_ID_HEADER, safe_req_id_context
from ...utils.tests.constants import SAFE_REQ_ID
from ..services import queue_service as queue_service_module
from ..services.queue_service import (
    EVENTS_APP_ID,
    QueueService,
    close_queue_service,
    get_queue_service,
)

OTHER_SAFE_REQ_ID = "fedcba9876543210fedcba9876543210"
MESSAGE_TIMEOUT_SECONDS = 5


class TestQueueService(TestCase):
    def setUp(self):
        self.conn = Connection(settings.EVENTS_QUEUE_URL)
        self.addCleanup(self.conn.close)
        exchange = Exchange(
            settings.EVENTS_QUEUE_TOPIC_EXCHANGE_NAME, type="topic", durable=True
        )
        # exclusive=True: RabbitMQ 4.x deprecated non-durable non-exclusive queues
        # (transient_nonexcl_queues). Exclusive queues are still allowed, are
        # auto-deleted when the connection closes, and still receive messages
        # routed from the topic exchange by the broker.
        # Unique name: RabbitMQ can keep an exclusive queue locked for some time
        # after its connection is closed.
        self.test_queue = Queue(
            f"test_queue_{uuid4().hex}",
            exchange=exchange,
            routing_key="#",
            exclusive=True,
        )
        with self.conn.channel() as channel:
            self.test_queue(channel).declare()

    def _make_queue_service(self) -> QueueService:
        """
        Build a queue service that is closed at the end of the test.

        The broker confirms the close after it routes the published events, so
        they cannot reach the queue of the next test.
        """
        queue_service = QueueService()
        self.addCleanup(queue_service.close)
        return queue_service

    def _get_raw_message(self):
        """
        Get the next message of the test queue.

        Events are published on another connection without publisher confirms, so
        a message can reach the queue after ``send_event`` returns.

        :return: Message, ``None`` if there is none after ``MESSAGE_TIMEOUT_SECONDS``
        """
        deadline = time.monotonic() + MESSAGE_TIMEOUT_SECONDS
        with self.conn.channel() as channel:
            bound_queue = self.test_queue(channel)
            while not (message := bound_queue.get(no_ack=True)):
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.01)
            return message

    def _get_message(self):
        if msg := self._get_raw_message():
            return json.loads(msg.body)
        return None

    def test_send_event_to_queue(self):
        payload = {"event": "test_event", "type": "event type"}
        queue_service = self._make_queue_service()
        queue_service.send_event(payload)
        self.assertEqual(self._get_message(), payload)

    def test_send_event_sets_app_id(self):
        queue_service = self._make_queue_service()
        queue_service.send_event({"event": "test_event", "type": "event type"})
        msg = self._get_raw_message()
        self.assertIsNotNone(msg)
        self.assertEqual(EVENTS_APP_ID, "safe-transaction-service")
        self.assertEqual(msg.properties["app_id"], EVENTS_APP_ID)

    def test_buffered_event_keeps_its_timestamp(self):
        """A buffered event is published with its creation time, not the flush time."""
        buffered_at_seconds = 1_767_268_800
        flushed_at_seconds = buffered_at_seconds + 300
        queue_service = self._make_queue_service()
        queue_service.clear_unsent_events()
        with (
            mock.patch.object(
                queue_service_module, "time", time=lambda: buffered_at_seconds
            ),
            mock.patch.object(QueueService, "_try_publish", return_value=False),
        ):
            queue_service.send_event({"message": "buffered"})

        with mock.patch.object(
            queue_service_module, "time", time=lambda: flushed_at_seconds
        ):
            queue_service.send_event({"message": "recovered"})
        recovered = self._get_raw_message()
        self.assertEqual(json.loads(recovered.body), {"message": "recovered"})
        self.assertEqual(recovered.properties["timestamp"], flushed_at_seconds)
        buffered = self._get_raw_message()
        self.assertEqual(json.loads(buffered.body), {"message": "buffered"})
        self.assertEqual(buffered.properties["timestamp"], buffered_at_seconds)

    def test_send_unsent_messages(self):
        queue_service = self._make_queue_service()
        messages_to_send = 10
        queue_service.clear_unsent_events()

        with mock.patch.object(QueueService, "_try_publish", return_value=False):
            for i in range(messages_to_send):
                queue_service.send_event({"message": f"not sent {i}"})
            self.assertEqual(len(queue_service.unsent_events), messages_to_send)
            self.assertEqual(queue_service.send_unsent_events(), 0)

        # After reconnection: send event + flush previously buffered (10 + 1)
        self.assertEqual(
            queue_service.send_event({"message": "not sent 11"}), messages_to_send + 1
        )
        self.assertEqual(len(queue_service.unsent_events), 0)
        self.assertEqual(queue_service.send_unsent_events(), 0)

        # Main event published first, buffered events flushed in order after
        self.assertEqual(self._get_message(), {"message": "not sent 11"})
        for i in range(messages_to_send):
            self.assertEqual(self._get_message(), {"message": f"not sent {i}"})

    def test_publish_failure_buffers_event(self):
        queue_service = self._make_queue_service()
        payload = {"message": "publish failure test"}

        with mock.patch.object(QueueService, "_try_publish", return_value=False):
            result = queue_service.send_event(payload)
            self.assertEqual(result, 0)
            self.assertEqual(len(queue_service.unsent_events), 1)

        # Next successful send flushes the buffer too
        result = queue_service.send_event({"message": "recovered"})
        self.assertEqual(result, 2)
        self.assertEqual(len(queue_service.unsent_events), 0)

    def test_send_events_to_queue(self):
        payloads = [
            {"event": f"test_event {i}", "type": "event type"} for i in range(3)
        ]
        queue_service = self._make_queue_service()
        self.assertEqual(queue_service.send_events(payloads), 3)
        for payload in payloads:
            self.assertEqual(self._get_message(), payload)

    def test_send_events_empty_list(self):
        queue_service = self._make_queue_service()
        self.assertEqual(queue_service.send_events([]), 0)
        # The next event is the first one in the queue, so nothing was published
        queue_service.send_event({"message": "next"})
        self.assertEqual(self._get_message(), {"message": "next"})

    def test_send_events_buffers_remaining_on_failure(self):
        queue_service = self._make_queue_service()
        queue_service.clear_unsent_events()
        payloads = [{"message": f"event {i}"} for i in range(3)]

        # First event publishes, second fails: it and the remaining one must be
        # buffered, preserving order
        with mock.patch.object(QueueService, "_try_publish", side_effect=[True, False]):
            self.assertEqual(queue_service.send_events(payloads), 1)
        self.assertEqual(len(queue_service.unsent_events), 2)

        # Next successful batch flushes the buffer too
        self.assertEqual(queue_service.send_events([{"message": "recovered"}]), 3)
        self.assertEqual(len(queue_service.unsent_events), 0)
        self.assertEqual(self._get_message(), {"message": "recovered"})
        self.assertEqual(self._get_message(), {"message": "event 1"})
        self.assertEqual(self._get_message(), {"message": "event 2"})

    def test_send_events_buffers_on_pool_exhausted(self):
        # `acquire(block=False)` raises `LimitExceeded` (not `OperationalError`)
        # when the producer pool is exhausted; events must be buffered, not
        # raise and get lost
        queue_service = self._make_queue_service()
        queue_service.clear_unsent_events()

        with mock.patch.object(
            queue_service.producer_pool, "acquire", side_effect=LimitExceeded
        ):
            self.assertEqual(queue_service.send_events([{"message": "buffered"}]), 0)
        self.assertEqual(len(queue_service.unsent_events), 1)

        # Flushed by the next successful send
        self.assertEqual(queue_service.send_event({"message": "recovered"}), 2)
        self.assertEqual(self._get_message(), {"message": "recovered"})
        self.assertEqual(self._get_message(), {"message": "buffered"})

    def test_send_events_skips_unserializable_payload(self):
        # One bad payload must not prevent its siblings from being published
        queue_service = self._make_queue_service()
        good_payload = {"message": "good"}

        with self.assertLogs(level="ERROR"):
            self.assertEqual(
                queue_service.send_events([{"message": b"\xff"}, good_payload]), 1
            )
        self.assertEqual(self._get_message(), good_payload)
        self.assertEqual(len(queue_service.unsent_events), 0)

    def test_send_events_on_commit(self):
        payloads = [{"message": "sent on commit"}]
        queue_service = self._make_queue_service()
        with mock.patch.object(QueueService, "send_events") as send_events_mock:
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                queue_service.send_events_on_commit(payloads)
                # Nothing is published while the transaction is open
                send_events_mock.assert_not_called()
            self.assertEqual(len(callbacks), 1)
            send_events_mock.assert_called_once_with(payloads)

    def test_send_events_on_commit_empty_list(self):
        # No callback is registered when there is nothing to send
        queue_service = self._make_queue_service()
        with self.captureOnCommitCallbacks() as callbacks:
            queue_service.send_events_on_commit([])
        self.assertEqual(callbacks, [])

    def test_send_events_sets_safe_req_id(self):
        """Events published during a request carry its id as an AMQP header."""
        queue_service = self._make_queue_service()
        self.enterContext(safe_req_id_context(SAFE_REQ_ID))
        payloads = [{"message": f"event {i}"} for i in range(2)]
        self.assertEqual(queue_service.send_events(payloads), 2)
        for payload in payloads:
            msg = self._get_raw_message()
            self.assertEqual(json.loads(msg.body), payload)
            self.assertEqual(msg.headers, {SAFE_REQ_ID_HEADER: SAFE_REQ_ID})
            self.assertEqual(msg.properties["app_id"], EVENTS_APP_ID)

    def test_send_events_without_safe_req_id(self):
        """Events published outside a request (Celery tasks, indexers) have no header."""
        queue_service = self._make_queue_service()
        queue_service.send_events([{"message": "no request"}])
        self.assertNotIn(SAFE_REQ_ID_HEADER, self._get_raw_message().headers)

    def test_buffered_event_keeps_its_safe_req_id(self):
        """A buffered event keeps its own id when flushed during another request."""
        queue_service = self._make_queue_service()
        queue_service.clear_unsent_events()
        with (
            safe_req_id_context(SAFE_REQ_ID),
            mock.patch.object(QueueService, "_try_publish", return_value=False),
        ):
            queue_service.send_events([{"message": "buffered"}])
        self.assertEqual(len(queue_service.unsent_events), 1)

        # Flushed while serving another request
        with safe_req_id_context(OTHER_SAFE_REQ_ID):
            queue_service.send_events([{"message": "recovered"}])
        recovered = self._get_raw_message()
        self.assertEqual(json.loads(recovered.body), {"message": "recovered"})
        self.assertEqual(recovered.headers[SAFE_REQ_ID_HEADER], OTHER_SAFE_REQ_ID)
        buffered = self._get_raw_message()
        self.assertEqual(json.loads(buffered.body), {"message": "buffered"})
        self.assertEqual(buffered.headers[SAFE_REQ_ID_HEADER], SAFE_REQ_ID)

    def test_init_does_not_open_connections(self):
        self.assertEqual(self._make_queue_service()._open_connections(), [])

    def test_exchange_restored_after_broker_loses_it(self):
        """After a broker restart, the next publish declares the exchange again."""
        queue_service = self._make_queue_service()
        queue_service.send_event({"message": "before"})
        self.assertEqual(self._get_message(), {"message": "before"})

        # Broker restart: the exchange, its bindings and the sockets are lost,
        # but kombu still sees the connection as open with its declarations
        # cached
        exchange = Exchange(settings.EVENTS_QUEUE_TOPIC_EXCHANGE_NAME)
        with self.conn.channel() as channel:
            exchange(channel).delete()
        (conn,) = queue_service._open_connections()
        conn.connection.transport.sock.close()

        # Nothing else declares the exchange: `test_queue.declare()` would
        # create it too
        self.assertEqual(
            queue_service.send_events([{"message": "after 1"}, {"message": "after 2"}]),
            2,
        )
        with self.conn.channel() as channel:
            exchange(channel).declare(passive=True)
            self.test_queue(channel).declare()

        self.assertEqual(queue_service.send_event({"message": "after 3"}), 1)
        self.assertEqual(self._get_message(), {"message": "after 3"})

    def test_exchange_declared_once_per_connection(self):
        """The exchange is declared on the first publish of a connection only."""
        queue_service = self._make_queue_service()
        with mock.patch.object(
            Exchange, "declare", autospec=True, side_effect=Exchange.declare
        ) as declare_mock:
            queue_service.send_event({"message": "1"})
            queue_service.send_event({"message": "2"})
        declare_mock.assert_called_once()

    def test_publish_retry_is_logged(self):
        queue_service = self._make_queue_service()
        queue_service.send_event({"message": "before"})
        self.assertEqual(self._get_message(), {"message": "before"})

        (conn,) = queue_service._open_connections()
        conn.connection.transport.sock.close()
        with self.assertLogs(queue_service_module.logger, level="WARNING") as logs:
            self.assertEqual(queue_service.send_event({"message": "after"}), 1)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("Broker error, retrying", logs.output[0])
        self.assertEqual(self._get_message(), {"message": "after"})

    def test_publish_retry_with_unreachable_broker(self):
        queue_service = self._make_queue_service()
        queue_service.send_event({"message": "before"})
        self.assertEqual(self._get_message(), {"message": "before"})

        (conn,) = queue_service._open_connections()
        conn.port = 1  # Reconnect is refused
        conn.connection.transport.sock.close()
        with self.assertLogs(queue_service_module.logger, level="WARNING") as logs:
            self.assertEqual(queue_service.send_event({"message": "buffered"}), 0)
        # Publish error, failed reconnect attempt, then the publish gives up
        self.assertEqual(len(logs.output), 3)
        self.assertIn("Broker error, retrying", logs.output[0])
        self.assertIn("Broker error, retrying", logs.output[1])
        self.assertIn("ConnectionRefusedError", logs.output[1])
        self.assertIn("Failed to publish event", logs.output[2])
        self.assertEqual(len(queue_service.unsent_events), 1)

    def test_declare_failure_buffers_and_retries(self):
        """A failing exchange declaration buffers the event, and the next publish sends both events in order."""
        queue_service = self._make_queue_service()
        with mock.patch.object(Exchange, "declare", side_effect=OSError):
            self.assertEqual(queue_service.send_event({"message": "1"}), 0)
        self.assertEqual(len(queue_service.unsent_events), 1)

        self.assertEqual(queue_service.send_event({"message": "2"}), 2)
        self.assertEqual(self._get_message(), {"message": "2"})
        self.assertEqual(self._get_message(), {"message": "1"})

    @override_settings(EVENTS_QUEUE_POOL_CONNECTIONS_LIMIT=2)
    def test_pool_limit_applies_to_connections_and_producers(self):
        queue_service = self._make_queue_service()
        self.assertEqual(queue_service.connection_pool.limit, 2)
        self.assertEqual(queue_service.producer_pool.limit, 2)

        producer_1 = queue_service.producer_pool.acquire(block=False)
        producer_2 = queue_service.producer_pool.acquire(block=False)
        with self.assertRaises(LimitExceeded):
            queue_service.producer_pool.acquire(block=False)
        producer_1.release()
        producer_2.release()
        self.assertEqual(len(queue_service._open_connections()), 2)

    @override_settings(EVENTS_QUEUE_POOL_CONNECTIONS_LIMIT=0)
    def test_pool_limit_zero_uses_kombu_default(self):
        queue_service = self._make_queue_service()
        self.assertEqual(queue_service.connection_pool.limit, get_limit())
        self.assertEqual(queue_service.producer_pool.limit, get_limit())

    def test_connection_name(self):
        queue_service = self._make_queue_service()
        queue_service.send_event({"message": "named"})
        (conn,) = queue_service._open_connections()
        connection_name = conn.connection.client_properties["connection_name"]
        self.assertTrue(connection_name.startswith(f"{EVENTS_APP_ID}@"))

    def test_close(self):
        queue_service = self._make_queue_service()
        queue_service.send_event({"message": "sent"})
        with mock.patch.object(QueueService, "_try_publish", return_value=False):
            queue_service.send_event({"message": "buffered"})
        (conn,) = queue_service._open_connections()
        self.assertTrue(conn.connected)

        queue_service.close()
        self.assertFalse(conn.connected)
        self.assertEqual(queue_service.unsent_events, [])
        self.assertEqual(self._get_message(), {"message": "sent"})
        self.assertEqual(self._get_message(), {"message": "buffered"})

        queue_service.close()
        self.assertEqual(queue_service.send_event({"message": "after close"}), 1)
        self.assertEqual(self._get_message(), {"message": "after close"})
        queue_service.close()

    @mock.patch.object(queue_service_module, "CLOSE_TIMEOUT_SECONDS", 0.1)
    def test_close_timeout_keeps_unsent_events(self):
        queue_service = self._make_queue_service()
        with mock.patch.object(QueueService, "_try_publish", return_value=False):
            queue_service.send_event({"message": "buffered"})

        with (
            mock.patch.object(
                QueueService,
                "_publish_events",
                side_effect=lambda events: gevent.sleep(1),
            ),
            self.assertLogs(queue_service_module.logger, level="WARNING") as logs,
        ):
            queue_service.close()
        self.assertEqual(len(queue_service.unsent_events), 1)
        self.assertIn("Dropping 1 unsent events", logs.output[-1])


class TestCloseQueueService(SimpleTestCase):
    def setUp(self):
        get_queue_service.cache_clear()
        self.addCleanup(get_queue_service.cache_clear)

    def test_close_queue_service_does_not_build_one(self):
        with mock.patch.object(QueueService, "close") as close_mock:
            close_queue_service()
            self.assertEqual(get_queue_service.cache_info().currsize, 0)
            close_mock.assert_not_called()

            get_queue_service()
            close_queue_service()
            close_mock.assert_called_once_with()


class TestBuildRoutingKey(SimpleTestCase):
    """
    The routing key is the contract consumers bind their queues against, so its shape must stay stable.

    These tests pin the format.
    """

    def test_full_payload_renders_chainid_type_address(self):
        payload = {
            "chainId": "1",
            "type": "EXECUTED_MULTISIG_TRANSACTION",
            "address": "0x1234567890abcdef1234567890abcdef12345678",
        }
        self.assertEqual(
            QueueService._build_routing_key(payload),
            "1.EXECUTED_MULTISIG_TRANSACTION."
            "0x1234567890abcdef1234567890abcdef12345678",
        )

    def test_address_is_lowercased_for_case_insensitive_bindings(self):
        # Payloads can carry EIP-55 checksum-cased addresses, but consumers
        # bind with a fixed casing — lowercase the address segment so the
        # routing key is stable regardless of how the payload was built.
        key = QueueService._build_routing_key(
            {
                "chainId": "1",
                "type": "MODULE_TRANSACTION",
                "address": "0xABCDef0000000000000000000000000000000000",
            }
        )
        self.assertEqual(
            key,
            "1.MODULE_TRANSACTION.0xabcdef0000000000000000000000000000000000",
        )

    def test_missing_address_uses_placeholder_to_preserve_three_segments(self):
        # A topic-exchange `*` matches exactly one word. If we emitted
        # "1.REORG_DETECTED." (trailing empty segment), bindings like
        # "*.*.0x..." would no longer match anything. The "_" placeholder
        # keeps the segment count at 3 so wildcard bindings work uniformly.
        self.assertEqual(
            QueueService._build_routing_key({"chainId": "1", "type": "REORG_DETECTED"}),
            "1.REORG_DETECTED._",
        )

    def test_none_address_is_treated_as_missing(self):
        # SafeContractDelegate without a safe_contract_id produces a payload
        # with address=None; it must not blow up or end up as "none" in the
        # routing key.
        self.assertEqual(
            QueueService._build_routing_key(
                {"chainId": "1", "type": "NEW_DELEGATE", "address": None}
            ),
            "1.NEW_DELEGATE._",
        )

    def test_empty_payload_returns_all_placeholders(self):
        # Defensive: an unexpected/empty payload must still produce a valid
        # 3-segment routing key so the publish call does not crash.
        self.assertEqual(QueueService._build_routing_key({}), "_._._")
