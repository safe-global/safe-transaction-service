# SPDX-License-Identifier: FSL-1.1-MIT
from abc import abstractmethod
from collections import OrderedDict
from collections.abc import Sequence
from functools import cached_property
from logging import getLogger
from typing import Any

from django.conf import settings

import gevent
from eth_abi.exceptions import DecodingError
from eth_typing import ChecksumAddress, HexStr
from eth_utils import event_abi_to_log_topic
from gevent import pool
from hexbytes import HexBytes
from safe_eth.util.util import to_0x_hex_str
from web3.contract.contract import ContractEvent
from web3.exceptions import LogTopicError, Web3RPCError
from web3.types import EventData, FilterParams, LogReceipt

from safe_transaction_service.utils.utils import chunks

from .ethereum_indexer import EthereumIndexer, FindRelevantElementsException

logger = getLogger(__name__)


class EventsIndexer(EthereumIndexer):
    """Indexes Ethereum events."""

    # If True, don't use addresses to filter logs
    # Be careful, some nodes have limitations
    # https://docs.nodereal.io/nodereal/meganode/api-docs/bnb-smart-chain-api/eth_getlogs-bsc
    # https://docs.infura.io/infura/networks/ethereum/json-rpc-methods/eth_getlogs#limitations
    IGNORE_ADDRESSES_ON_LOG_FILTER: bool = False

    def __init__(self, *args, **kwargs):
        kwargs.setdefault(
            "block_process_limit", settings.ETH_EVENTS_BLOCK_PROCESS_LIMIT
        )
        kwargs.setdefault(
            "block_process_limit_max", settings.ETH_EVENTS_BLOCK_PROCESS_LIMIT_MAX
        )
        kwargs.setdefault(
            "blocks_to_reindex_again", settings.ETH_EVENTS_BLOCKS_TO_REINDEX_AGAIN
        )  # Reindex last blocks every run of the indexer
        kwargs.setdefault(
            "query_chunk_size", settings.ETH_EVENTS_QUERY_CHUNK_SIZE
        )  # Number of elements to process together when calling `eth_getLogs`
        kwargs.setdefault(
            "updated_blocks_behind", settings.ETH_EVENTS_UPDATED_BLOCK_BEHIND
        )  # For last x blocks, consider them almost updated and process them first

        # Number of concurrent requests to `getLogs`
        self.get_logs_concurrency = settings.ETH_EVENTS_GET_LOGS_CONCURRENCY

        super().__init__(*args, **kwargs)

    @property
    @abstractmethod
    def contract_events(self) -> list[ContractEvent]:
        """
        Get the events to listen to.

        :return: List of Web3.py `ContractEvent` to listen to
        """

    @cached_property
    def events_to_listen(self) -> dict[HexStr, list[ContractEvent]]:
        """
        Build a dictionary with a `topic` and a list of ABIs to use for decoding.

        One single topic can have multiple ways of decoding as events with different `indexed` parameters
        must be decoded in a different way

        :return: Dictionary with `topic` as the key and a list of `ContractEvent`
        """
        events_to_listen = {}
        for event in self.contract_events:
            key = to_0x_hex_str(HexBytes(event_abi_to_log_topic(event.abi)))
            events_to_listen.setdefault(key, []).append(event)
        return events_to_listen

    def _do_node_query(
        self,
        addresses: set[ChecksumAddress],
        from_block_number: int,
        to_block_number: int,
    ) -> list[LogReceipt]:
        """
        Perform query to the node.

        :param addresses:
        :param from_block_number:
        :param to_block_number:
        :return:
        """
        filter_topics = list(self.events_to_listen.keys())
        parameters: FilterParams = {
            "fromBlock": from_block_number,
            "toBlock": to_block_number,
            "topics": [filter_topics],
        }

        if not self.IGNORE_ADDRESSES_ON_LOG_FILTER:
            # Search logs only for the provided addresses, otherwise all the events will be
            # retrieved and then filtering will happen here
            if self.query_chunk_size:
                addresses_chunks = chunks(list(addresses), self.query_chunk_size)
            else:
                addresses_chunks = [addresses]

            multiple_parameters = [
                {**parameters, "address": addresses_chunk}
                for addresses_chunk in addresses_chunks
            ]

            gevent_pool = pool.Pool(self.get_logs_concurrency)
            jobs = [
                gevent_pool.spawn(
                    self.ethereum_client.slow_w3.eth.get_logs, single_parameters
                )
                for single_parameters in multiple_parameters
            ]

            try:
                with self.auto_adjust_block_limit(from_block_number, to_block_number):
                    # Check how long all the jobs take
                    gevent.joinall(jobs, raise_error=True)
            finally:
                # `joinall` raises on the first failed job without stopping the others,
                # so kill any job still in flight
                gevent.killall(jobs)

            return [log_receipt for job in jobs for log_receipt in job.get()]
        else:
            with self.auto_adjust_block_limit(from_block_number, to_block_number):
                return self.ethereum_client.slow_w3.eth.get_logs(parameters)

    def _find_elements_using_topics(
        self,
        addresses: set[ChecksumAddress],
        from_block_number: int,
        to_block_number: int,
    ) -> list[LogReceipt]:
        """
        Get Safe events using all the Safe topics for filtering.

        :param addresses:
        :param from_block_number:
        :param to_block_number:
        :return: LogReceipt for matching events
        """
        try:
            return self._do_node_query(addresses, from_block_number, to_block_number)
        except (OSError, ValueError, Web3RPCError) as e:
            # For example, Polygon returns:
            #   ValueError({'code': -32005, 'message': 'eth_getLogs block range too large, range: 138001, max: 100000'})
            # BSC returns:
            #   ValueError({'code': -32000, 'message': 'exceed maximum block range: 5000'})
            logger.warning(
                "%s: Error retrieving events from-block=%d to-block=%d : %s",
                self.__class__.__name__,
                from_block_number,
                to_block_number,
                e,
            )
            raise FindRelevantElementsException(
                f"Request error retrieving events "
                f"from-block={from_block_number} to-block={to_block_number}"
            ) from e

    @abstractmethod
    def _process_decoded_element(self, decoded_element: EventData) -> Any:
        pass

    def find_relevant_elements(
        self,
        addresses: set[ChecksumAddress],
        from_block_number: int,
        to_block_number: int,
        current_block_number: int | None = None,
    ) -> list[LogReceipt]:
        """
        Search for log receipts for Safe events.

        :param addresses: Not used
        :param from_block_number: Starting block number
        :param to_block_number: Ending block number
        :param current_block_number: Current block number (for cache purposes)
        :return: LogReceipt for matching events
        """
        len_addresses = len(addresses)
        logger.debug(
            "%s: Filtering for events from block-number=%d to block-number=%d for %d addresses",
            self.__class__.__name__,
            from_block_number,
            to_block_number,
            len_addresses,
        )
        log_receipts = self._find_elements_using_topics(
            addresses, from_block_number, to_block_number
        )

        len_log_receipts = len(log_receipts)
        logger_fn = logger.info if len_log_receipts else logger.debug
        logger_fn(
            "%s: Found %d events from block-number=%d to block-number=%d for %d addresses",
            self.__class__.__name__,
            len_log_receipts,
            from_block_number,
            to_block_number,
            len_addresses,
        )
        return log_receipts

    def decode_element(self, log_receipt: LogReceipt) -> EventData | None:
        """
        Decode a log receipt.

        :param log_receipt:
        :return: Decode `log_receipt` using all the possible ABIs for the topic. Returns `EventData` if successful,
            or `None` if decoding was not possible
        """
        for event_to_listen in self.events_to_listen[
            to_0x_hex_str(log_receipt["topics"][0])
        ]:
            # Try to decode using all the existing ABIs
            # One topic can have multiple matching ABIs due to `indexed` elements changing how to decode it
            try:
                return event_to_listen.process_log(log_receipt)
            except LogTopicError, DecodingError:
                continue

        logger.error(
            "Unexpected log format for log-receipt %s",
            log_receipt,
        )
        return None

    def decode_elements(self, log_receipts: Sequence[LogReceipt]) -> list[EventData]:
        """
        Decode log receipts.

        :param log_receipts:
        :return: Decode `log_receipts` and return a list of `EventData`. If a `log_receipt` cannot be decoded
            `EventData` it will be skipped
        """
        decoded_elements = []
        for log_receipt in log_receipts:
            if decoded_element := self.decode_element(log_receipt):
                decoded_elements.append(decoded_element)
        return decoded_elements

    def _filter_not_processed_log_receipts(
        self, log_receipts: Sequence[LogReceipt]
    ) -> list[LogReceipt]:
        """Return only log receipts that haven't been processed yet."""
        return [
            log_receipt
            for log_receipt in log_receipts
            if not self._is_processed(
                log_receipt["transactionHash"],
                log_receipt["blockHash"],
                log_receipt["logIndex"],
            )
        ]

    def _mark_log_receipts_processed(self, log_receipts: Sequence[LogReceipt]) -> None:
        """Mark provided log receipts as processed."""
        for log_receipt in log_receipts:
            self._mark_processed(
                log_receipt["transactionHash"],
                log_receipt["blockHash"],
                log_receipt["logIndex"],
            )

    def _process_decoded_elements(self, decoded_elements: list[EventData]) -> list[Any]:
        processed_elements = []
        for decoded_element in decoded_elements:
            if processed_element := self._process_decoded_element(decoded_element):
                processed_elements.append(processed_element)
        return processed_elements

    def process_elements(self, log_receipts: Sequence[LogReceipt]) -> list[Any]:
        """
        Process all events found by `find_relevant_elements`.

        :param log_receipts: Events to store in database
        :return: List of events already stored in database
        """
        if not log_receipts:
            return []

        logger.debug("Excluding events processed recently")
        # Ignore already processed events
        not_processed_log_receipts = self._filter_not_processed_log_receipts(
            log_receipts
        )
        logger.debug("Decoding `log_receipts` of the events")
        decoded_elements: list[EventData] = self.decode_elements(
            not_processed_log_receipts
        )
        logger.debug("Decoded `log_receipts` of the events")
        tx_hashes = OrderedDict.fromkeys(
            [event["transactionHash"] for event in not_processed_log_receipts]
        ).keys()
        self._prefetch_ethereum_txs(tx_hashes)
        logger.debug("Processing %d decoded events", len(decoded_elements))
        processed_elements = self._process_decoded_elements(decoded_elements)
        logger.debug("End processing %d decoded events", len(decoded_elements))

        logger.debug("Marking events as processed")
        self._mark_log_receipts_processed(not_processed_log_receipts)
        logger.debug("Marked events as processed")

        return processed_elements
