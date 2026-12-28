# SPDX-License-Identifier: FSL-1.1-MIT
import datetime
import logging
from collections import OrderedDict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import transaction
from django.db.models import F, Min, QuerySet

import gevent
from eth_typing import ChecksumAddress, Hash32
from hexbytes import HexBytes
from safe_eth.eth import EthereumClient, get_auto_ethereum_client
from safe_eth.eth.utils import fast_to_checksum_address
from safe_eth.util.util import to_0x_hex_str

from ..cache import CacheSafeTxsView, remove_cache_view_for_addresses
from ..models import (
    EthereumBlock,
    EthereumTx,
    InternalTx,
    InternalTxDecoded,
    ModuleTransaction,
    MultisigConfirmation,
    MultisigTransaction,
    SafeLastStatus,
    SafeMasterCopy,
    SafeStatus,
)
from ..models import IndexingStatus as IndexingStatusDb

if TYPE_CHECKING:
    from ..indexers.ethereum_indexer import EthereumIndexer

logger = logging.getLogger(__name__)


def _raw_delete(queryset: QuerySet) -> int:
    """
    Delete the rows of the queryset without Django signals or cascades.

    :return: Number of deleted rows
    """
    # Django returns `None` when no query is run, e.g. for an empty `__in` filter
    return queryset._raw_delete(queryset.db) or 0


@dataclass
class AllIndexingStatus:
    current_block_number: int
    current_block_timestamp: int
    erc20_block_number: int
    erc20_block_timestamp: int
    erc20_synced: bool
    master_copies_block_number: int
    master_copies_block_timestamp: int
    master_copies_synced: bool
    synced: bool


@dataclass
class SpecificIndexingStatus:
    current_block_number: int
    block_number: int
    synced: bool


class IndexingException(Exception):
    pass


class TransactionNotFoundException(IndexingException):
    pass


class TransactionWithoutBlockException(IndexingException):
    pass


class BlockNotFoundException(IndexingException):
    pass


class IndexServiceProvider:
    def __new__(cls):
        if not hasattr(cls, "instance"):
            cls.instance = IndexService(
                get_auto_ethereum_client(),
                settings.ETH_REORG_BLOCKS,
                settings.ETH_L2_NETWORK,
                settings.ETH_INTERNAL_TX_DECODED_PROCESS_BATCH,
                settings.PROCESSING_ENABLE_OUT_OF_ORDER_CHECK,
                settings.ETH_REINDEX_MAX_RETRIES,
            )
        return cls.instance

    @classmethod
    def del_singleton(cls):
        if hasattr(cls, "instance"):
            del cls.instance


class IndexService:
    def __init__(
        self,
        ethereum_client: EthereumClient,
        eth_reorg_blocks: int,
        eth_l2_network: bool,
        eth_internal_tx_decoded_process_batch: int,
        processing_enable_out_of_order_check: bool,
        eth_reindex_max_retries: int,
    ):
        self.ethereum_client = ethereum_client
        self.eth_reorg_blocks = eth_reorg_blocks
        self.eth_l2_network = eth_l2_network
        self.eth_internal_tx_decoded_process_batch = (
            eth_internal_tx_decoded_process_batch
        )
        self.processing_enable_out_of_order_check = processing_enable_out_of_order_check
        self.eth_reindex_max_retries = eth_reindex_max_retries

        # Prevent circular import
        from ..indexers.tx_processor import SafeTxProcessor, SafeTxProcessorProvider  # noqa: PLC0415

        self.tx_processor: SafeTxProcessor = SafeTxProcessorProvider()

    def get_erc20_721_current_indexing_block_number(self) -> int:
        return IndexingStatusDb.objects.get_erc20_721_indexing_status().block_number

    def get_master_copies_current_indexing_block_number(self) -> int | None:
        return SafeMasterCopy.objects.relevant().aggregate(
            min_master_copies_block_number=Min("tx_block_number")
        )["min_master_copies_block_number"]

    def get_erc20_indexing_status(
        self, current_block_number: int
    ) -> SpecificIndexingStatus:
        erc20_block_number = min(
            max(self.get_erc20_721_current_indexing_block_number() - 1, 0),
            current_block_number,
        )
        erc20_synced = (
            current_block_number - erc20_block_number <= self.eth_reorg_blocks
        )
        return SpecificIndexingStatus(
            current_block_number, erc20_block_number, erc20_synced
        )

    def get_master_copies_indexing_status(
        self, current_block_number: int
    ) -> SpecificIndexingStatus:
        if (
            master_copies_current_indexing_block_number
            := self.get_master_copies_current_indexing_block_number()
        ) is None:
            master_copies_block_number = current_block_number
        else:
            master_copies_block_number = min(
                max(master_copies_current_indexing_block_number - 1, 0),
                current_block_number,
            )

        master_copies_synced = (
            current_block_number - master_copies_block_number <= self.eth_reorg_blocks
        )
        return SpecificIndexingStatus(
            current_block_number, master_copies_block_number, master_copies_synced
        )

    def get_indexing_status(self) -> AllIndexingStatus:
        current_block = self.ethereum_client.get_block("latest")
        current_block_number = current_block["number"]

        erc20_indexing_status = self.get_erc20_indexing_status(current_block_number)
        master_copies_indexing_status = self.get_master_copies_indexing_status(
            current_block_number
        )

        if (
            erc20_indexing_status.block_number
            == master_copies_indexing_status.block_number
            == current_block_number
        ):
            erc20_block, master_copies_block = [current_block, current_block]
        else:
            erc20_block, master_copies_block = self.ethereum_client.get_blocks(
                [
                    erc20_indexing_status.block_number,
                    master_copies_indexing_status.block_number,
                ]
            )
        current_block_timestamp = current_block["timestamp"]
        erc20_block_timestamp = erc20_block["timestamp"]
        master_copies_block_timestamp = master_copies_block["timestamp"]

        return AllIndexingStatus(
            current_block_number=current_block_number,
            current_block_timestamp=current_block_timestamp,
            erc20_block_number=erc20_indexing_status.block_number,
            erc20_block_timestamp=erc20_block_timestamp,
            erc20_synced=erc20_indexing_status.synced,
            master_copies_block_number=master_copies_indexing_status.block_number,
            master_copies_block_timestamp=master_copies_block_timestamp,
            master_copies_synced=master_copies_indexing_status.synced,
            synced=erc20_indexing_status.synced
            and master_copies_indexing_status.synced,
        )

    def is_service_synced(self) -> bool:
        """
        Check if the service is synced.

        :return: `True` if master copies and ERC20/721 are synced, `False` otherwise
        """
        try:
            current_block_number = self.ethereum_client.current_block_number
        except OSError, ValueError:
            # If there's an error connecting to the node or invalid response we consider the service as out of sync
            return False

        # Use number of reorg blocks to consider as not synced
        reference_block_number = current_block_number - self.eth_reorg_blocks
        synced: bool = True
        for safe_master_copy in SafeMasterCopy.objects.relevant().filter(
            tx_block_number__lt=reference_block_number
        ):
            logger.error("Master Copy %s is out of sync", safe_master_copy.address)
            synced = False

        if self.get_erc20_721_current_indexing_block_number() < reference_block_number:
            logger.error("Safe Contracts have ERC20/721 out of sync")
            synced = False

        return synced

    def txs_create_or_update_from_block_hashes(
        self, block_hashes: set[Hash32]
    ) -> tuple[int, dict[Hash32, EthereumBlock]]:
        block_hashes = list(block_hashes)  # Iterate in a defined order
        blocks = self.ethereum_client.get_blocks(block_hashes)

        # Validate blocks from RPC
        for block_hash, block in zip(block_hashes, blocks, strict=False):
            if not block:
                raise BlockNotFoundException(
                    f"Block with hash={block_hash} was not found"
                )
            assert block_hash == to_0x_hex_str(block["hash"]), (
                f"{block_hash} does not match retrieved block hash"
            )

        current_block_number = self.ethereum_client.current_block_number
        ethereum_blocks_to_insert = [
            EthereumBlock.objects.from_block_dict(
                block,
                confirmed=(current_block_number - block["number"])
                >= self.eth_reorg_blocks,
            )
            for block in blocks
        ]
        inserted = EthereumBlock.objects.bulk_create_from_generator(
            iter(ethereum_blocks_to_insert), ignore_conflicts=True
        )
        return inserted, {
            HexBytes(ethereum_block.block_hash): ethereum_block
            for ethereum_block in ethereum_blocks_to_insert
        }

    def txs_create_or_update_from_tx_hashes(
        self, tx_hashes: Collection[str | bytes]
    ) -> list[EthereumTx]:
        """
        Create or update the ethereum txs of the hashes.

        :param tx_hashes:
        :return: List of EthereumTx in the same order that `tx_hashes` were provided
        """
        logger.debug("Don't retrieve existing txs on DB. Find them first")
        # Search first in database
        ethereum_txs_dict = OrderedDict.fromkeys(
            [HexBytes(tx_hash) for tx_hash in tx_hashes]
        )
        db_ethereum_txs = EthereumTx.objects.filter(tx_hash__in=tx_hashes).exclude(
            block=None
        )
        for db_ethereum_tx in db_ethereum_txs:
            ethereum_txs_dict[HexBytes(db_ethereum_tx.tx_hash)] = db_ethereum_tx
        logger.debug("Found %d existing txs on DB", len(db_ethereum_txs))

        # Retrieve from the node the txs missing from database
        tx_hashes_not_in_db = [
            tx_hash
            for tx_hash, ethereum_tx in ethereum_txs_dict.items()
            if not ethereum_tx
        ]
        logger.debug("Retrieve from RPC %d missing txs on DB", len(tx_hashes_not_in_db))
        if not tx_hashes_not_in_db:
            return list(ethereum_txs_dict.values())

        # Fetch receipts and transactions concurrently - both are independent RPC batch calls
        logger.debug("Get tx receipts and transactions for hashes not on db")
        receipts_greenlet = gevent.spawn(
            self.ethereum_client.get_transaction_receipts, tx_hashes_not_in_db
        )
        txs_greenlet = gevent.spawn(
            self.ethereum_client.get_transactions, tx_hashes_not_in_db
        )
        gevent.joinall([receipts_greenlet, txs_greenlet], raise_error=True)

        logger.debug("Got tx receipts and transactions from RPC")
        block_hashes = set()
        block_hash_per_tx = []
        ethereum_txs_to_insert = []
        for tx_hash, fetched_tx_receipt, fetched_tx in zip(
            tx_hashes_not_in_db,
            receipts_greenlet.value,
            txs_greenlet.value,
            strict=False,
        ):
            tx_receipt = (
                fetched_tx_receipt
                or self.ethereum_client.get_transaction_receipt(tx_hash)
            )  # Retry fetching if failed
            if not tx_receipt:
                raise TransactionNotFoundException(
                    f"Cannot find tx-receipt with tx-hash={to_0x_hex_str(HexBytes(tx_hash))}"
                )
            if tx_receipt.get("blockHash") is None:
                raise TransactionWithoutBlockException(
                    f"Cannot find blockHash for tx-receipt with "
                    f"tx-hash={to_0x_hex_str(HexBytes(tx_hash))}"
                )

            tx = fetched_tx or self.ethereum_client.get_transaction(
                tx_hash
            )  # Retry fetching if failed
            if not tx:
                raise TransactionNotFoundException(
                    f"Cannot find tx with tx-hash={to_0x_hex_str(HexBytes(tx_hash))}"
                )
            if tx.get("blockHash") is None:
                raise TransactionWithoutBlockException(
                    f"Cannot find blockHash for tx with "
                    f"tx-hash={to_0x_hex_str(HexBytes(tx_hash))}"
                )
            assert tx["hash"] == tx_receipt["transactionHash"], (
                "Mismatched tx hash for requested tx_hash="
                f"{to_0x_hex_str(HexBytes(tx_hash))}: "
                f"tx.hash={to_0x_hex_str(tx['hash'])}, "
                f"receipt.transactionHash={to_0x_hex_str(tx_receipt['transactionHash'])}"
            )
            block_hashes.add(to_0x_hex_str(tx["blockHash"]))
            block_hash_per_tx.append(tx["blockHash"])
            ethereum_txs_to_insert.append(
                EthereumTx.objects.from_tx_dict(tx, tx_receipt)
            )

        logger.debug(
            "Got txs from RPC. Getting and inserting %d blocks", len(block_hashes)
        )
        number_inserted_blocks, blocks = self.txs_create_or_update_from_block_hashes(
            block_hashes
        )
        logger.debug("Inserted %d blocks", number_inserted_blocks)

        # Set block on each tx and register in the result dict before bulk insert
        for ethereum_tx, tx_block_hash in zip(
            ethereum_txs_to_insert, block_hash_per_tx, strict=True
        ):
            ethereum_tx.block = blocks[tx_block_hash]
            ethereum_txs_dict[HexBytes(ethereum_tx.tx_hash)] = ethereum_tx

        logger.debug("Inserting %d transactions", len(ethereum_txs_to_insert))
        number_inserted_txs = EthereumTx.objects.bulk_create_from_generator(
            iter(ethereum_txs_to_insert), ignore_conflicts=True
        )
        logger.debug("Inserted %d transactions", number_inserted_txs)

        logger.debug("Blocks, transactions and receipts were inserted")

        return list(ethereum_txs_dict.values())

    @transaction.atomic
    def _reprocess(self, addresses: list[str]):
        """
        Trigger processing of traces again.

        If addresses is empty, everything is reprocessed

        :param addresses:
        :return:
        """
        queryset = MultisigConfirmation.objects.filter(signature=None)
        if not addresses:
            logger.info("Remove onchain confirmations")
            queryset.delete()

        logger.info("Remove transactions automatically indexed")
        queryset = MultisigTransaction.objects.executed().transactions_via_indexer()
        if addresses:
            queryset = queryset.filter(safe__in=addresses)
        queryset.delete()

        logger.info("Remove module transactions")
        queryset = ModuleTransaction.objects.all()
        if addresses:
            queryset = queryset.filter(safe__in=addresses)
        queryset.delete()

        logger.info("Remove Safe statuses")
        queryset = SafeStatus.objects.all()
        if addresses:
            queryset = queryset.filter(address__in=addresses)
        queryset.delete()

        logger.info("Remove Safe Last statuses")
        queryset = SafeLastStatus.objects.all()
        if addresses:
            queryset = queryset.filter(address__in=addresses)
        queryset.delete()

        logger.info("Mark all internal txs decoded as not processed")
        queryset = InternalTxDecoded.objects.all()
        if addresses:
            queryset = queryset.filter(
                internal_tx__in=InternalTx.objects.filter(_from__in=addresses)
            )
        queryset.update(processed=False)

    @transaction.atomic
    def delete_executed_multisig_txs(
        self, safe_tx_hashes: Sequence[bytes | str]
    ) -> tuple[int, int]:
        """
        Delete executed multisig transactions created by the indexer and their
        confirmations, without Django signals, so no events are sent. `approveHash`
        confirmations are kept, as their transaction can be older than the deleted
        execution. They are linked again when the multisig tx is created

        :param safe_tx_hashes: Multisig transactions to delete
        :return: Number of multisig transactions and confirmations deleted
        """
        MultisigConfirmation.objects.filter(
            multisig_transaction_id__in=safe_tx_hashes
        ).exclude(ethereum_tx=None).update(multisig_transaction=None)
        deleted_confirmations = _raw_delete(
            MultisigConfirmation.objects.filter(
                multisig_transaction_id__in=safe_tx_hashes
            )
        )
        deleted_txs = _raw_delete(
            MultisigTransaction.objects.filter(pk__in=safe_tx_hashes)
        )
        return deleted_txs, deleted_confirmations

    @transaction.atomic
    def unlink_executed_multisig_txs(
        self, safe_tx_hashes: Sequence[bytes | str]
    ) -> tuple[int, int]:
        """
        Unlink executed multisig transactions proposed by users from their ethereum
        tx, without Django signals, so no events are sent. Processing links them
        again by `safe_tx_hash`. The confirmations built from the execution
        signatures are deleted: `SafeTxProcessor` stores them with the block
        timestamp as `created`, API confirmations use the time they were received

        :param safe_tx_hashes: Multisig transactions to unlink
        :return: Number of multisig transactions unlinked and confirmations deleted
        """
        deleted_confirmations = _raw_delete(
            MultisigConfirmation.objects.filter(
                multisig_transaction_id__in=safe_tx_hashes,
                ethereum_tx=None,
                created=F("multisig_transaction__ethereum_tx__block__timestamp"),
            )
        )
        unlinked_txs = MultisigTransaction.objects.filter(pk__in=safe_tx_hashes).update(
            ethereum_tx=None, failed=None, payment=None
        )
        return unlinked_txs, deleted_confirmations

    def _reset_executed_multisig_txs(
        self, address: ChecksumAddress, timestamp: datetime.datetime
    ) -> None:
        """
        Remove the execution data of the multisig transactions of a Safe.

        Only the transactions executed on or after `timestamp` are reset, so
        processing the Safe again builds them with the right nonce and `safe_tx_hash`.
        On chains indexed with traces the nonce of an execution comes from the Safe
        status, so it depends on the processing order. Processing uses
        `get_or_create`, so it never fixes rows built in a wrong order.

        Transactions created by the indexer are deleted. Transactions proposed by
        users are unlinked from their ethereum tx. Rows are changed without Django
        signals, so no events are sent. The view cache of the Safe is removed.

        :param address: Safe to reset
        :param timestamp: Only reset transactions executed on or after `timestamp`
        """
        multisig_txs = MultisigTransaction.objects.filter(
            safe=address, ethereum_tx__block__timestamp__gte=timestamp
        )
        deleted_txs, deleted_confirmations = self.delete_executed_multisig_txs(
            list(
                multisig_txs.transactions_via_indexer().values_list(
                    "safe_tx_hash", flat=True
                )
            )
        )
        logger.info(
            "[%s] Removed %d executed multisig txs created by the indexer and %d confirmations",
            address,
            deleted_txs,
            deleted_confirmations,
        )
        unlinked_txs, deleted_confirmations = self.unlink_executed_multisig_txs(
            list(
                multisig_txs.transactions_via_api().values_list(
                    "safe_tx_hash", flat=True
                )
            )
        )
        logger.info(
            "[%s] Unlinked %d executed multisig txs proposed by users and removed %d confirmations",
            address,
            unlinked_txs,
            deleted_confirmations,
        )
        # Rows were changed without Django signals, so the view cache must be
        # removed here
        remove_cache_view_for_addresses(
            CacheSafeTxsView.LIST_MULTISIGTRANSACTIONS_VIEW_CACHE_KEY, [address]
        )

    @transaction.atomic
    def fix_out_of_order(
        self, address: ChecksumAddress, internal_tx: InternalTx
    ) -> None:
        """
        Fix a Safe that has transactions out of order.

        Out of order means not processed transactions in between processed ones,
        usually due a reindex. They are marked as not processed from the
        `internal_tx` where the issue was detected. Statuses and executed multisig
        transactions from that point are reset, as they depend on the processing
        order.

        :param address: Safe to fix
        :param internal_tx: Only reprocess transactions from `internal_tx` and newer
        :return:
        """
        timestamp = internal_tx.timestamp
        tx_hash_hex = to_0x_hex_str(HexBytes(internal_tx.ethereum_tx_id))
        logger.info(
            "[%s] Fixing out of order from tx %s with timestamp %s",
            address,
            tx_hash_hex,
            timestamp,
        )
        # On L2 the nonce of an execution comes from the Safe events, so it does not
        # depend on the processing order
        if not self.eth_l2_network:
            self._reset_executed_multisig_txs(address, timestamp)
        logger.info(
            "[%s] Marking InternalTxDecoded newer than timestamp as not processed",
            address,
        )
        # The indexes on `safe_address` are partial, so the Safe is matched through
        # the `InternalTx` index on `_from` and `timestamp`
        InternalTxDecoded.objects.filter(
            internal_tx__in=InternalTx.objects.for_safe(address).filter(
                timestamp__gte=timestamp
            )
        ).update(processed=False)
        logger.info("[%s] Removing SafeStatus newer than timestamp", address)
        SafeStatus.objects.filter(
            address=address, internal_tx__timestamp__gte=timestamp
        ).delete()
        logger.info("[%s] Removing SafeLastStatus", address)
        SafeLastStatus.objects.filter(address=address).delete()
        logger.info("[%s] Ended fixing out of order", address)

    def process_all_decoded_txs(self) -> int:
        """
        Process all the pending `InternalTxDecoded` for every Safe.

        :return: Number of `InternalTxDecoded` processed
        """
        # Use chunks for memory issues
        total_processed_txs = 0

        # Don't check out of order multiple times for a Safe
        checked_out_of_order: set[ChecksumAddress] = set()

        while True:
            logger.debug("Getting pending transactions to process for all Safes")
            internal_txs_decoded = list(
                InternalTxDecoded.objects.pending_for_safes()[
                    : self.eth_internal_tx_decoded_process_batch
                ]
            )
            logger.debug(
                "Got %d pending transactions to process for all Safes",
                len(internal_txs_decoded),
            )
            if not internal_txs_decoded:
                break

            # Check if a new decoded tx appeared before other already processed (due to a reindex)
            if self.processing_enable_out_of_order_check:
                safe_addresses_to_check = {
                    internal_tx_decoded.internal_tx._from
                    for internal_tx_decoded in internal_txs_decoded
                    if internal_tx_decoded.internal_tx._from not in checked_out_of_order
                }
                logger.info(
                    "Checking out of order transactions for %d Safes",
                    len(safe_addresses_to_check),
                )
                for safe_address in safe_addresses_to_check:
                    if InternalTxDecoded.objects.out_of_order_for_safe(safe_address):
                        logger.error(
                            "[%s] Found out of order transactions", safe_address
                        )
                        self.fix_out_of_order(
                            safe_address,
                            InternalTxDecoded.objects.pending_for_safe(safe_address)[
                                0
                            ].internal_tx,
                        )
                    checked_out_of_order.add(safe_address)
                logger.info(
                    "Checked out of order transactions for %d Safes",
                    len(safe_addresses_to_check),
                )

            logger.info(
                "Processing batch of %d decoded transactions",
                len(internal_txs_decoded),
            )
            total_processed_txs += len(
                self.tx_processor.process_decoded_transactions(internal_txs_decoded)
            )
        return total_processed_txs

    def process_decoded_txs_for_safe(self, safe_address: ChecksumAddress) -> int:
        """
        Process all the pending `InternalTxDecoded` for a Safe.

        :param safe_address:
        :return: Number of `InternalTxDecoded` processed
        """
        # Check if a new decoded tx appeared before other already processed (due to a reindex)
        if self.processing_enable_out_of_order_check:
            logger.debug("[%s] Checking for out of order transactions", safe_address)
            if InternalTxDecoded.objects.out_of_order_for_safe(safe_address):
                logger.error("[%s] Found out of order transactions", safe_address)
                self.fix_out_of_order(
                    safe_address,
                    InternalTxDecoded.objects.pending_for_safe(safe_address)[
                        0
                    ].internal_tx,
                )
            logger.debug(
                "[%s] End checking for out of order transactions", safe_address
            )

        # Use chunks for memory issues
        total_processed_txs = 0
        while True:
            logger.debug("[%s] Fetching batch of transactions to process", safe_address)
            internal_txs_decoded = list(
                InternalTxDecoded.objects.pending_for_safe(safe_address)[
                    : self.eth_internal_tx_decoded_process_batch
                ]
            )
            logger.debug(
                "[%s] Fetched %d of transactions to process",
                safe_address,
                len(internal_txs_decoded),
            )
            if not internal_txs_decoded:
                break
            logger.debug("[%s] Processing batch of transactions", safe_address)
            number_processed_txs = len(
                self.tx_processor.process_decoded_transactions(internal_txs_decoded)
            )
            logger.debug(
                "[%s] Processed %d transactions", safe_address, number_processed_txs
            )
            total_processed_txs += number_processed_txs
        logger.debug(
            "[%s] Processed %d transactions in total", safe_address, total_processed_txs
        )
        return total_processed_txs

    def reprocess_addresses(self, addresses: list[ChecksumAddress]):
        """
        Reprocess the Safes.

        Given a list of safe addresses it will delete all `SafeStatus`, conflicting `MultisigTxs` and will mark
        every `InternalTxDecoded` not processed to be processed again

        :param addresses: List of checksummed addresses or queryset
        :return: Number of `SafeStatus` deleted
        """
        if not addresses:
            return None

        return self._reprocess(addresses)

    def reprocess_all(self):
        return self._reprocess([])

    def _reindex(
        self,
        indexer: EthereumIndexer,
        from_block_number: int,
        to_block_number: int | None = None,
        block_process_limit: int | None = None,
        addresses: Collection[ChecksumAddress] | None = None,
    ) -> int:
        """
        Reindex a block range with the indexer.

        :param indexer: A new instance must be provider, providing the singleton one can break indexing
        :param from_block_number:
        :param to_block_number:
        :param block_process_limit: Initial chunk size. If ``None``, the indexer's
            configured ``block_process_limit`` is used. The indexer's auto-adjust
            mechanism may grow or shrink the limit during the run.
        :param addresses:
        :return: Number of reindexed elements
        """
        from ..indexers import FindRelevantElementsException  # noqa: PLC0415

        assert (not to_block_number) or to_block_number > from_block_number

        if addresses:
            # Just process addresses provided
            # No issues on modifying the indexer as we should be provided with a new instance
            indexer.IGNORE_ADDRESSES_ON_LOG_FILTER = False
        else:
            addresses = indexer.get_monitored_addresses()

        if not addresses:
            logger.warning("No addresses to process")
            return 0

        if block_process_limit is not None:
            indexer.block_process_limit = block_process_limit

        # Don't log all the addresses; checksum any raw-bytes ones for readability
        addresses_len = len(addresses)
        addresses_str = (
            [
                fast_to_checksum_address(address)
                if isinstance(address, bytes)
                else address
                for address in addresses
            ]
            if addresses_len < 10
            else f"{addresses_len} addresses..."
        )
        logger.info("Start reindexing addresses %s", addresses_str)
        current_block_number = self.ethereum_client.current_block_number
        stop_block_number = (
            min(current_block_number, to_block_number)
            if to_block_number
            else current_block_number
        )

        element_number: int = 0
        block_number = from_block_number
        consecutive_failures = 0
        while block_number <= stop_block_number:
            chunk_to = min(
                block_number + indexer.block_process_limit - 1, stop_block_number
            )
            try:
                elements = indexer.find_relevant_elements(
                    addresses, block_number, chunk_to
                )
                indexer.process_elements(elements)
            except FindRelevantElementsException as exc:
                # Mirror `EthereumIndexer.process_addresses` recovery: drop the
                # window to the minimum and retry the same range. Auto-adjust
                # will grow it back as requests succeed. Abort if the same
                # single-block range keeps failing, so we surface bad blocks
                # / node bugs instead of looping forever.
                consecutive_failures += 1
                if (
                    indexer.block_process_limit == 1
                    and consecutive_failures >= self.eth_reindex_max_retries
                ):
                    logger.error(
                        "Block range [%d, %d] failed %d consecutive times at "
                        "block_process_limit=1, aborting reindex",
                        block_number,
                        chunk_to,
                        consecutive_failures,
                    )
                    raise
                logger.warning(
                    "Error reindexing block range [%d, %d]: %s. "
                    "Retrying with block_process_limit=1",
                    block_number,
                    chunk_to,
                    exc,
                )
                indexer.block_process_limit = 1
                continue

            consecutive_failures = 0
            logger.info(
                "Reindexed block range [%d, %d], found %d traces/events",
                block_number,
                chunk_to,
                len(elements),
            )
            element_number += len(elements)
            block_number = chunk_to + 1

        logger.info("End reindexing addresses %s", addresses_str)
        return element_number

    def reindex_master_copies(
        self,
        from_block_number: int,
        to_block_number: int | None = None,
        block_process_limit: int | None = None,
        addresses: Collection[ChecksumAddress] | None = None,
    ) -> int:
        """
        Reindex master copies in parallel with the current running indexer.

        This way service will have no missing txs while reindexing

        :param from_block_number: Block number to start indexing from
        :param to_block_number: Block number to stop indexing on
        :param block_process_limit: Initial number of blocks to process each time.
            If ``None``, the indexer's configured value is used and auto-adjust drives it from there.
        :param addresses: Master Copy or Safes(for L2 event processing) addresses. If not provided,
            all master copies will be used
        """
        # TODO Refactor EthereumIndexer to fix circular imports
        from ..indexers import InternalTxIndexerProvider, SafeEventsIndexerProvider  # noqa: PLC0415

        indexer = (
            SafeEventsIndexerProvider.get_new_instance()
            if self.eth_l2_network
            else InternalTxIndexerProvider.get_new_instance()
        )

        return self._reindex(
            indexer,
            from_block_number,
            to_block_number=to_block_number,
            block_process_limit=block_process_limit,
            addresses=addresses,
        )

    def reindex_erc20_events(
        self,
        from_block_number: int,
        to_block_number: int | None = None,
        block_process_limit: int | None = None,
        addresses: Collection[ChecksumAddress] | None = None,
    ) -> int:
        """
        Reindex erc20/721 events in parallel with the current running indexer.

        This way service will have no missing events while reindexing

        :param from_block_number: Block number to start indexing from
        :param to_block_number: Block number to stop indexing on
        :param block_process_limit: Initial number of blocks to process each time.
            If ``None``, the indexer's configured value is used and auto-adjust drives it from there.
        :param addresses: Safe addresses. If not provided, all Safe addresses will be used
        """
        assert (not to_block_number) or to_block_number > from_block_number

        from ..indexers import Erc20EventsIndexerProvider  # noqa: PLC0415

        indexer = Erc20EventsIndexerProvider.get_new_instance()
        return self._reindex(
            indexer,
            from_block_number,
            to_block_number=to_block_number,
            block_process_limit=block_process_limit,
            addresses=addresses,
        )
