# SPDX-License-Identifier: FSL-1.1-MIT
import datetime
from collections import OrderedDict
from collections.abc import Iterator, Sequence
from logging import getLogger
from typing import NamedTuple

from django.conf import settings
from django.db.models import BinaryField, QuerySet
from django.db.models.functions import Cast
from django.db.models.query import EmptyQuerySet

from eth_typing import ChecksumAddress, HexAddress, HexStr
from hexbytes import HexBytes
from safe_eth.eth import EthereumClient
from web3.contract.contract import ContractEvent
from web3.types import EventData, LogReceipt

from ...utils.utils import FixedSizeDict
from ..models import (
    ERC20Transfer,
    ERC721Transfer,
    IndexingStatus,
    IndexingStatusAdvanceResult,
    SafeContract,
    SafeRelevantTransaction,
    TokenTransfer,
)
from ..services.event_service import set_safe_membership
from .events_indexer import EventsIndexer

logger = getLogger(__name__)

# EIP-7708 makes every ETH transfer emit a log from this address, using the same
# topic as the ERC20 `Transfer` event and the amount in wei as `value`
EIP7708_SYSTEM_ADDRESS = ChecksumAddress(
    HexAddress(HexStr("0xffffFFFfFFffffffffffffffFfFFFfffFFFfFFfE"))
)


class AddressesCache(NamedTuple):
    addresses: set[bytes]
    last_checked: datetime.datetime | None


class Erc20EventsIndexerProvider:
    def __new__(cls):
        if not hasattr(cls, "instance"):
            cls.instance = cls.get_new_instance()
        return cls.instance

    @classmethod
    def get_new_instance(cls) -> Erc20EventsIndexer:
        return Erc20EventsIndexer(
            EthereumClient(settings.ETHEREUM_NODE_URL),
            eth_erc20_load_addresses_chunk_size=settings.ETH_ERC20_LOAD_ADDRESSES_CHUNK_SIZE,
            eth_erc20_index_eip7708_transfers=settings.ETH_ERC20_INDEX_EIP7708_TRANSFERS,
        )

    @classmethod
    def del_singleton(cls):
        if hasattr(cls, "instance"):
            del cls.instance


class Erc20EventsIndexer(EventsIndexer):
    """
    Indexes `ERC20` and `ERC721` `Transfer` events.

    ERC20 Transfer Event: `Transfer(address indexed from, address indexed to, uint256 value)`
    ERC721 Transfer Event: `Transfer(address indexed from, address indexed to, uint256 indexed tokenId)`

    `Event topic` is the same for both events, so they can be indexed together.
     Then we can split them apart based on the `indexed` part as `indexed` elements
     are stored in a different way in the `Ethereum Tx Receipt`.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self._processed_element_cache = FixedSizeDict(maxlen=40_000)  # Around 3MiB
        self.addresses_cache: AddressesCache | None = None
        self.eth_erc20_load_addresses_chunk_size = kwargs.get(
            "eth_erc20_load_addresses_chunk_size", 500_000
        )
        self.eth_erc20_index_eip7708_transfers = kwargs.get(
            "eth_erc20_index_eip7708_transfers", False
        )

    @property
    def contract_events(self) -> list[ContractEvent]:
        """
        Get the events to listen to.

        :return: Web3 ContractEvent to listen to
        """
        return []  # Use custom function to get transfer events

    @property
    def database_field(self):
        return "erc20_block_number"

    @property
    def database_queryset(self) -> QuerySet:
        # Annotate the address as raw 20 bytes so loaders can skip the per-row
        # keccak EIP-55 checksumming done by `EthereumAddressBinaryField.from_db_value`.
        # The addresses are used only as lookup keys (membership tests, event
        # filtering), never displayed, so the checksum is not needed.
        return SafeContract.objects.all().annotate(
            address_bytes=Cast("address", output_field=BinaryField())
        )

    def _do_node_query(
        self,
        addresses: set[bytes],
        from_block_number: int,
        to_block_number: int,
    ) -> list[LogReceipt]:
        """
        Override function to call custom `get_total_transfer_history` function.

        :param addresses:
        :param from_block_number:
        :param to_block_number:
        :return:
        """
        # If not too many addresses are provided it's alright to do the filtering in the RPC server
        # Otherwise, get all the ERC20/721 events and filter them here
        parameter_addresses = (
            None if len(addresses) > self.query_chunk_size else addresses
        )

        with self.auto_adjust_block_limit(from_block_number, to_block_number):
            transfer_events = self.ethereum_client.erc20.get_total_transfer_history(
                parameter_addresses,
                from_block=from_block_number,
                to_block=to_block_number,
            )

        index_eip7708_transfers = self.eth_erc20_index_eip7708_transfers
        return [
            transfer_event
            for transfer_event in transfer_events
            if transfer_event["blockHash"]
            != transfer_event["transactionHash"]  # CELO ERC20 rewards
            and (
                index_eip7708_transfers
                or transfer_event["address"] != EIP7708_SYSTEM_ADDRESS
            )
            # If addresses were not filtered by the RPC, every ERC20/721 event is returned
            and (
                parameter_addresses
                or HexBytes(transfer_event["args"]["to"]) in addresses
                or HexBytes(transfer_event["args"]["from"]) in addresses
            )
        ]

    def _process_decoded_element(self, decoded_element: EventData) -> None:
        """
        Not used as `process_elements` is redefined using custom processors.

        :param decoded_element:
        :return:
        """

    def events_to_erc20_transfer(
        self, log_receipts: Sequence[EventData]
    ) -> Iterator[ERC20Transfer]:
        safe_addresses = self._get_safe_addresses_for_membership()
        for log_receipt in log_receipts:
            try:
                transfer = ERC20Transfer.from_decoded_event(log_receipt)
                set_safe_membership(
                    transfer,
                    to_is_a_safe=HexBytes(transfer.to) in safe_addresses,
                    from_is_a_safe=HexBytes(transfer._from) in safe_addresses,
                )
                yield transfer
            except ValueError:
                pass

    def events_to_erc721_transfer(
        self, log_receipts: Sequence[EventData]
    ) -> Iterator[ERC721Transfer]:
        safe_addresses = self._get_safe_addresses_for_membership()
        for log_receipt in log_receipts:
            try:
                transfer = ERC721Transfer.from_decoded_event(log_receipt)
                set_safe_membership(
                    transfer,
                    to_is_a_safe=HexBytes(transfer.to) in safe_addresses,
                    from_is_a_safe=HexBytes(transfer._from) in safe_addresses,
                )
                yield transfer
            except ValueError:
                pass

    def _get_safe_addresses_for_membership(self) -> set[bytes]:
        """
        Get the monitored Safe addresses held in memory.

        :return: The full set of monitored Safe addresses held in memory, loading it from
            database if the address cache is not populated yet (``process_elements`` invoked
            outside the normal indexing cycle, e.g. when reindexing)
        """
        if self.addresses_cache:
            return self.addresses_cache.addresses
        return self.get_almost_updated_addresses(0)

    def events_to_safe_relevant_transaction(
        self, log_receipts: Sequence[EventData]
    ) -> Iterator[SafeRelevantTransaction]:
        for log_receipt in log_receipts:
            try:
                yield from SafeRelevantTransaction.from_erc20_721_event(log_receipt)
            except ValueError:
                pass

    def process_elements(
        self, log_receipts: Sequence[EventData]
    ) -> list[TokenTransfer]:
        """
        Process all events found by `find_relevant_elements`.

        :param log_receipts: Events to store in database
        :return: List of `TokenTransfer` already stored in database
        """
        not_processed_log_receipts = self._filter_not_processed_log_receipts(
            log_receipts
        )
        tx_hashes = OrderedDict.fromkeys(
            [
                log_receipt["transactionHash"]
                for log_receipt in not_processed_log_receipts
            ]
        ).keys()
        if not tx_hashes:
            return []
        else:
            self._prefetch_ethereum_txs(tx_hashes)
            logger.debug("Storing TokenTransfer objects")
            logger.debug("Storing Transfer Events")
            # SafeRelevantTransactions are stored first, as they don't
            # publish events, so when the ERC20/721 events are published
            # everything is ready on the database
            result_safe_relevant_transaction = (
                SafeRelevantTransaction.objects.bulk_create_from_generator(
                    self.events_to_safe_relevant_transaction(
                        not_processed_log_receipts
                    ),
                    ignore_conflicts=True,
                )
            )
            logger.debug(
                "Stored %d Safe Relevant Transactions",
                result_safe_relevant_transaction,
            )
            result_erc20 = ERC20Transfer.objects.bulk_create_from_generator(
                self.events_to_erc20_transfer(not_processed_log_receipts),
                ignore_conflicts=True,
            )
            logger.debug("Stored %d ERC20 Events", result_erc20)
            result_erc721 = ERC721Transfer.objects.bulk_create_from_generator(
                self.events_to_erc721_transfer(not_processed_log_receipts),
                ignore_conflicts=True,
            )
            logger.debug("Stored %d ERC721 Events", result_erc721)
            logger.debug("Marking events as processed")
            self._mark_log_receipts_processed(not_processed_log_receipts)
            logger.debug("Marked events as processed")
            return range(
                result_erc20 + result_erc721
            )  # TODO Hack to prevent returning `TokenTransfer` and using too much RAM

    def get_almost_updated_addresses(self, current_block_number: int) -> set[bytes]:
        """
        Get the monitored addresses that are almost updated.

        :param current_block_number:
        :return: Monitored addresses to be processed
        """
        logger.debug("%s: Retrieving monitored addresses", self.__class__.__name__)

        last_checked: datetime.datetime | None
        if self.addresses_cache:
            # Only search for the new addresses
            query = self.database_queryset.filter(
                created__gte=self.addresses_cache.last_checked
            )
            addresses = self.addresses_cache.addresses
            last_checked = self.addresses_cache.last_checked
        else:
            query = self.database_queryset.all()
            addresses = set()
            last_checked = None

        """
        Chunk size optimization
        -----------------------
        Testing with 3M Safes
        2k - 90 seconds
        100k - 73 seconds
        500k - 60 seconds
        1M - 60 seconds
        3M - 60 seconds

        Testing with 15M Safes
        50k - 854 seconds
        500k - 460 seconds
        750k - 415 seconds
        1M - 430 seconds
        2M - 398 seconds
        3M - 407 seconds

        500k sounds like a good compromise memory/speed wise
        """
        created: datetime.datetime | None = None
        for i, (created, address) in enumerate(
            query.values_list("created", "address_bytes")
            .order_by("created")
            .iterator(chunk_size=self.eth_erc20_load_addresses_chunk_size)
        ):
            addresses.add(bytes(address))

            # Store addresses in cache every chunk, just in case task is interrupted during address loading
            if i % self.eth_erc20_load_addresses_chunk_size == 0:
                self.addresses_cache = AddressesCache(addresses, created)

        if created:
            last_checked = created

        if last_checked:
            # Don't use caching if list is empty
            self.addresses_cache = AddressesCache(addresses, last_checked)

        logger.debug("%s: Retrieved monitored addresses", self.__class__.__name__)
        return addresses

    def get_monitored_addresses(self) -> set[bytes]:
        """
        Get every monitored Safe address.

        :return: Every monitored Safe address as raw 20-byte values (no keccak),
            matching how the set is held in memory (see ``get_almost_updated_addresses``)
        """
        return {
            bytes(address)
            for address in self.database_queryset.values_list(
                "address_bytes", flat=True
            ).iterator(chunk_size=self.eth_erc20_load_addresses_chunk_size)
        }

    def get_not_updated_addresses(self, current_block_number: int) -> EmptyQuerySet:
        """
        Get the monitored addresses that are not updated.

        :param current_block_number:
        :return: Monitored addresses to be processed
        """
        return self.database_queryset.none()

    def get_from_block_number(
        self, addresses: set[ChecksumAddress] | None = None
    ) -> int | None:
        """
        Get the block number to resume indexing from.

        :param addresses:
        :return: `block_number` to resume indexing from using `IndexingStatus` table
        """
        return IndexingStatus.objects.get_erc20_721_indexing_status().block_number

    def update_monitored_addresses(
        self,
        addresses: set[ChecksumAddress],
        from_block_number: int,
        to_block_number: int,
    ) -> bool:
        """
        Update `IndexingStatus` table with the next block to be processed.

        :param addresses:
        :param from_block_number:
        :param to_block_number:
        :return: `False` if a reorg was detected, `True` otherwise, also when another indexing run already
                 went further
        """
        # Keep indexing going on the next block
        new_to_block_number = to_block_number + 1
        advance_result = IndexingStatus.objects.advance_erc20_721_indexing_status(
            from_block_number, new_to_block_number
        )
        if advance_result == IndexingStatusAdvanceResult.ALREADY_AHEAD:
            logger.warning(
                "%s: erc20_721 indexing status is already ahead, another indexing run went further "
                "from-block-number=%d to-block-number=%d",
                self.__class__.__name__,
                from_block_number,
                to_block_number,
            )
        elif advance_result == IndexingStatusAdvanceResult.REORG_DETECTED:
            logger.warning(
                "%s: Possible reorg - Cannot update erc20_721 indexing status from-block-number=%d to-block-number=%d",
                self.__class__.__name__,
                from_block_number,
                to_block_number,
            )
        return advance_result != IndexingStatusAdvanceResult.REORG_DETECTED
