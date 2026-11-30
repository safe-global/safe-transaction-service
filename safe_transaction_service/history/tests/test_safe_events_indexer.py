# SPDX-License-Identifier: FSL-1.1-MIT
from abc import ABC, abstractmethod
from unittest import mock
from unittest.mock import MagicMock

from django.test import TestCase
from django.utils import timezone

import eth_abi
from eth_account import Account
from eth_typing import ChecksumAddress
from hexbytes import HexBytes
from safe_eth.eth.constants import NULL_ADDRESS, SENTINEL_ADDRESS
from safe_eth.eth.contracts import (
    get_safe_V1_3_0_contract,
    get_safe_V1_4_1_contract,
    get_safe_V1_5_0_contract,
)
from safe_eth.eth.utils import fast_keccak_text
from safe_eth.safe import Safe
from safe_eth.safe.tests.safe_test_case import SafeTestCaseMixin
from safe_eth.util.util import to_0x_hex_str
from web3 import Web3
from web3.datastructures import AttributeDict
from web3.types import LogReceipt

from ...events.services.queue_service import QueueService
from ..indexers import SafeEventsIndexer, SafeEventsIndexerProvider
from ..indexers.tx_processor import SafeTxProcessor
from ..models import (
    EthereumTx,
    EthereumTxCallType,
    InternalTx,
    InternalTxDecoded,
    InternalTxType,
    MultisigConfirmation,
    MultisigTransaction,
    SafeContract,
    SafeLastStatus,
    SafeStatus,
    TransactionServiceEventType,
)
from ..services.index_service import TransactionNotFoundException
from .factories import (
    EthereumBlockFactory,
    EthereumTxFactory,
    MultisigTransactionFactory,
    SafeLastStatusFactory,
    SafeMasterCopyFactory,
)
from .mocks.mocks_safe_events_indexer import (
    proxy_creation_event_mock,
    safe_events_mock,
    setup_events_mock,
)
from .utils import get_sent_event_types


class SafeEventsIndexerBaseAbstractTestBase(SafeTestCaseMixin, TestCase, ABC):
    def setUp(self) -> None:
        self.safe_events_indexer = SafeEventsIndexer(
            self.ethereum_client, confirmations=0, blocks_to_reindex_again=0
        )
        self.safe_tx_processor = SafeTxProcessor(self.ethereum_client, None, None)

    def tearDown(self) -> None:
        SafeEventsIndexerProvider.del_singleton()

    @property
    @abstractmethod
    def safe_contract_version(self) -> str:
        pass

    @property
    @abstractmethod
    def safe_contract(self):
        pass

    @abstractmethod
    def get_safe_contract(self, w3: Web3, address: ChecksumAddress):
        pass

    def test_safe_events_indexer_provider(self):
        safe_events_indexer = SafeEventsIndexerProvider()
        self.assertEqual(safe_events_indexer.confirmations, 0)
        self.assertGreater(safe_events_indexer.blocks_to_reindex_again, 0)
        self.assertIsNotNone(SafeEventsIndexerProvider.instance)
        SafeEventsIndexerProvider.del_singleton()
        self.assertIsNone(getattr(SafeEventsIndexerProvider, "instance", None))

    def test_invalid_event(self):
        """
        Events with same name and types, but different indexed elements can break the indexer
        We will test the expected:

        event ExecutionSuccess(
            bytes32 txHash,
            uint256 payment
        );

        With the made out:
        event ExecutionSuccess(
            bytes32 indexed txHash,
            uint256 indexed payment
        );
        """

        valid_event: LogReceipt = AttributeDict(
            {
                "address": "0xE618d8147210d45ffCBd2E3b33DD44252a43fF76",
                "topics": [
                    HexBytes(
                        "0x442e715f626346e8c54381002da614f62bee8d27386535b2521ec8540898556e"
                    )
                ],
                "data": HexBytes(
                    "0x55e61223bfe56101c8243067945cf90da23f0e0a3409eac65dc6e8852833cf440000000000000000000000000000000000000000000000000000000000000000"
                ),
                "blockNumber": 9727973,
                "transactionHash": HexBytes(
                    "0x9afccb1cf5498ae564b5589bf4bbf0b29b486f52952d1270dd51702ed2e29ff9"
                ),
                "transactionIndex": 50,
                "blockHash": HexBytes(
                    "0x3b2a9816f9b4280dc0190f1aafb910c99efbbf836e1865ab068ecbf6c0402fa7"
                ),
                "logIndex": 129,
                "removed": False,
            }
        )

        dangling_event: LogReceipt = AttributeDict(
            {
                "address": "0xE618d8147210d45ffCBd2E3b33DD44252a43fF76",
                "topics": [
                    HexBytes(
                        "0x442e715f626346e8c54381002da614f62bee8d27386535b2521ec8540898556e"
                    ),
                    HexBytes(
                        "0x55e61223bfe56101c8243067945cf90da23f0e0a3409eac65dc6e8852833cf44"
                    ),
                    HexBytes(
                        "0x0000000000000000000000000000000000000000000000000000000000000000"
                    ),
                ],
                "data": HexBytes("0x"),
                "blockNumber": 9727973,
                "transactionHash": HexBytes(
                    "0x9afccb1cf5498ae564b5589bf4bbf0b29b486f52952d1270dd51702ed2e29ff9"
                ),
                "transactionIndex": 50,
                "blockHash": HexBytes(
                    "0x3b2a9816f9b4280dc0190f1aafb910c99efbbf836e1865ab068ecbf6c0402fa7"
                ),
                "logIndex": 129,
                "removed": False,
            }
        )

        # Dangling event topic is "supported"
        self.assertIn(
            to_0x_hex_str(dangling_event["topics"][0]),
            self.safe_events_indexer.events_to_listen,
        )

        # Dangling event cannot be decoded
        self.assertEqual(self.safe_events_indexer.decode_elements([dangling_event]), [])

        # Valid event is supported
        self.assertIn(
            to_0x_hex_str(valid_event["topics"][0]),
            self.safe_events_indexer.events_to_listen,
        )

        # Dangling event cannot be decoded, but valid event is
        expected_event = AttributeDict(
            {
                "args": AttributeDict(
                    {
                        "txHash": b"U\xe6\x12#\xbf\xe5a\x01\xc8$0g\x94\\\xf9\r\xa2?\x0e\n4\t\xea\xc6]\xc6\xe8\x85(3\xcfD",
                        "payment": 0,
                    }
                ),
                "event": "ExecutionSuccess",
                "logIndex": 129,
                "transactionIndex": 50,
                "transactionHash": HexBytes(
                    "0x9afccb1cf5498ae564b5589bf4bbf0b29b486f52952d1270dd51702ed2e29ff9"
                ),
                "address": "0xE618d8147210d45ffCBd2E3b33DD44252a43fF76",
                "blockHash": HexBytes(
                    "0x3b2a9816f9b4280dc0190f1aafb910c99efbbf836e1865ab068ecbf6c0402fa7"
                ),
                "blockNumber": 9727973,
            }
        )
        self.assertEqual(
            self.safe_events_indexer.decode_elements([valid_event]), [expected_event]
        )

    def test_safe_events_indexer(self):
        owner_account_1 = self.ethereum_test_account
        owners = [owner_account_1.address]
        threshold = 1
        to = NULL_ADDRESS
        data = b""
        fallback_handler = NULL_ADDRESS
        payment_token = NULL_ADDRESS
        payment = 0
        payment_receiver = NULL_ADDRESS
        initializer = HexBytes(
            self.safe_contract.functions.setup(
                owners,
                threshold,
                to,
                data,
                fallback_handler,
                payment_token,
                payment,
                payment_receiver,
            ).build_transaction({"gas": 1, "gasPrice": 1})["data"]
        )
        initial_block_number = self.ethereum_client.current_block_number + 1
        safe_l2_master_copy = SafeMasterCopyFactory(
            address=self.safe_contract.address,
            initial_block_number=initial_block_number,
            tx_block_number=initial_block_number,
            version=self.safe_contract_version,
            l2=True,
        )
        ethereum_tx_sent = self.proxy_factory.deploy_proxy_contract_with_nonce(
            self.ethereum_test_account,
            self.safe_contract.address,
            initializer=initializer,
        )
        self.wait_for_receipt(ethereum_tx_sent.tx_hash)
        safe_address = ethereum_tx_sent.contract_address
        safe = Safe(safe_address, self.ethereum_client)
        safe_contract = self.get_safe_contract(self.w3, safe_address)
        self.assertEqual(
            safe_contract.functions.VERSION().call(), self.safe_contract_version
        )

        self.assertEqual(InternalTx.objects.count(), 0)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)
        self.assertEqual(self.safe_events_indexer.start(), (2, 1))
        self.assertEqual(InternalTxDecoded.objects.count(), 1)  # Just setup is decoded
        self.assertEqual(InternalTx.objects.count(), 2)  # Proxy factory and setup
        create_internal_tx = InternalTx.objects.filter(
            contract_address=safe_address
        ).get()
        setup_internal_tx = InternalTx.objects.filter(contract_address=None).get()

        self.assertEqual(create_internal_tx.trace_address, "1")
        self.assertEqual(create_internal_tx.tx_type, InternalTxType.CREATE.value)
        self.assertIsNone(create_internal_tx.call_type)
        self.assertTrue(create_internal_tx.is_relevant)

        self.assertEqual(setup_internal_tx.trace_address, "1,0")

        txs_decoded_queryset = InternalTxDecoded.objects.pending_for_safes()
        self.assertEqual(SafeStatus.objects.count(), 0)
        self.safe_tx_processor.process_decoded_transactions(
            list(txs_decoded_queryset.all())
        )
        self.assertEqual(SafeStatus.objects.count(), 1)
        safe_status = SafeStatus.objects.get()
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.master_copy, self.safe_contract.address)
        self.assertEqual(safe_status.owners, owners)
        self.assertEqual(safe_status.threshold, threshold)
        self.assertEqual(safe_status.nonce, 0)
        self.assertEqual(safe_status.enabled_modules, [])
        self.assertIsNone(safe_status.guard)
        self.assertEqual(MultisigTransaction.objects.count(), 0)
        self.assertEqual(MultisigConfirmation.objects.count(), 0)

        # Add an owner but don't update the threshold (nonce: 0) --------------------------------------------------
        owner_account_2 = Account.create()
        data = HexBytes(
            self.safe_contract.functions.addOwnerWithThreshold(
                owner_account_2.address, 1
            ).build_transaction({"gas": 1, "gasPrice": 1})["data"]
        )

        multisig_tx = safe.build_multisig_tx(safe_address, 0, data)
        multisig_tx.sign(owner_account_1.key)
        tx_hash, _ = multisig_tx.execute(self.ethereum_test_account.key)
        self.wait_for_receipt(tx_hash)
        # Process events: SafeMultiSigTransaction, AddedOwner, ExecutionSuccess
        self.assertEqual(self.safe_events_indexer.start(), (3, 1))
        self.assertEqual(InternalTx.objects.count(), 5)
        self.safe_tx_processor.process_decoded_transactions(
            list(txs_decoded_queryset.all())
        )
        # Add one SafeStatus increasing the nonce and another one adding the owner
        self.assertEqual(SafeStatus.objects.count(), 3)
        safe_status = SafeStatus.objects.last_for_address(
            safe_address
        )  # Processed execTransaction and addOwner
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(
            safe_status.owners, [owner_account_2.address, owner_account_1.address]
        )
        self.assertEqual(safe_status.nonce, 1)

        safe_status = SafeStatus.objects.sorted_by_mined()[
            1
        ]  # Just processed execTransaction
        self.assertEqual(safe_status.owners, [owner_account_1.address])
        self.assertEqual(safe_status.nonce, 1)

        self.assertEqual(MultisigTransaction.objects.count(), 1)
        self.assertEqual(
            MultisigTransaction.objects.get().safe_tx_hash,
            to_0x_hex_str(multisig_tx.safe_tx_hash),
        )
        self.assertEqual(MultisigConfirmation.objects.count(), 1)

        # Change threshold (nonce: 1) ------------------------------------------------------------------------------
        data = HexBytes(
            self.safe_contract.functions.changeThreshold(2).build_transaction(
                {"gas": 1, "gasPrice": 1}
            )["data"]
        )

        multisig_tx = safe.build_multisig_tx(safe_address, 0, data)
        multisig_tx.sign(owner_account_1.key)
        tx_hash, _ = multisig_tx.execute(self.ethereum_test_account.key)
        self.wait_for_receipt(tx_hash)
        # Process events: SafeMultiSigTransaction, ChangedThreshold, ExecutionSuccess
        self.assertEqual(self.safe_events_indexer.start(), (3, 1))
        self.safe_tx_processor.process_decoded_transactions(
            list(txs_decoded_queryset.all())
        )
        # Add one SafeStatus increasing the nonce and another one changing the threshold
        self.assertEqual(SafeStatus.objects.count(), 5)
        safe_status = SafeStatus.objects.last_for_address(
            safe_address
        )  # Processed execTransaction and changeThreshold
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.nonce, 2)
        self.assertEqual(safe_status.threshold, 2)

        safe_status = SafeStatus.objects.sorted_by_mined()[
            1
        ]  # Just processed execTransaction
        self.assertEqual(safe_status.nonce, 2)
        self.assertEqual(safe_status.threshold, 1)

        self.assertEqual(MultisigTransaction.objects.count(), 2)
        self.assertEqual(
            MultisigTransaction.objects.order_by("-nonce")[0].safe_tx_hash,
            to_0x_hex_str(multisig_tx.safe_tx_hash),
        )
        self.assertEqual(MultisigConfirmation.objects.count(), 2)

        # Remove an owner and change threshold back to 1 (nonce: 2) --------------------------------------------------
        data = HexBytes(
            self.safe_contract.functions.removeOwner(
                SENTINEL_ADDRESS, owner_account_2.address, 1
            ).build_transaction({"gas": 1, "gasPrice": 1})["data"]
        )

        multisig_tx = safe.build_multisig_tx(safe_address, 0, data)
        multisig_tx.sign(owner_account_1.key)
        multisig_tx.sign(owner_account_2.key)
        tx_hash, _ = multisig_tx.execute(self.ethereum_test_account.key)
        self.wait_for_receipt(tx_hash)
        # Process events: SafeMultiSigTransaction, RemovedOwner, ChangedThreshold, ExecutionSuccess
        self.assertEqual(self.safe_events_indexer.start(), (4, 1))
        self.safe_tx_processor.process_decoded_transactions(
            list(txs_decoded_queryset.all())
        )
        # Add one SafeStatus increasing the nonce and another one removing the owner
        self.assertEqual(SafeStatus.objects.count(), 8)
        safe_status = SafeStatus.objects.last_for_address(
            safe_address
        )  # Processed execTransaction, removeOwner and changeThreshold
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.nonce, 3)
        self.assertEqual(safe_status.threshold, 1)
        self.assertEqual(safe_status.owners, [owner_account_1.address])

        safe_status = SafeStatus.objects.sorted_by_mined()[
            1
        ]  # Processed execTransaction and removeOwner
        self.assertEqual(safe_status.nonce, 3)
        self.assertEqual(safe_status.threshold, 2)
        self.assertEqual(safe_status.owners, [owner_account_1.address])

        safe_status = SafeStatus.objects.sorted_by_mined()[
            2
        ]  # Just processed execTransaction
        self.assertEqual(safe_status.nonce, 3)
        self.assertEqual(safe_status.threshold, 2)
        self.assertCountEqual(
            safe_status.owners, [owner_account_1.address, owner_account_2.address]
        )

        self.assertEqual(MultisigTransaction.objects.count(), 3)
        self.assertEqual(
            MultisigTransaction.objects.order_by("-nonce")[0].safe_tx_hash,
            to_0x_hex_str(multisig_tx.safe_tx_hash),
        )
        self.assertEqual(MultisigConfirmation.objects.count(), 4)

        # Enable module (nonce: 3) ---------------------------------------------------------------------
        module_address = Account.create().address
        data = HexBytes(
            self.safe_contract.functions.enableModule(module_address).build_transaction(
                {"gas": 1, "gasPrice": 1}
            )["data"]
        )

        multisig_tx = safe.build_multisig_tx(safe_address, 0, data)
        multisig_tx.sign(owner_account_1.key)
        tx_hash, _ = multisig_tx.execute(self.ethereum_test_account.key)
        self.wait_for_receipt(tx_hash)
        # Process events: SafeMultiSigTransaction, EnabledModule, ExecutionSuccess
        self.assertEqual(self.safe_events_indexer.start(), (3, 1))
        self.safe_tx_processor.process_decoded_transactions(
            list(txs_decoded_queryset.all())
        )
        # Add one SafeStatus increasing the nonce and another one enabling the module
        self.assertEqual(SafeStatus.objects.count(), 10)
        safe_status = SafeStatus.objects.last_for_address(
            safe_address
        )  # Processed execTransaction and enableModule
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.enabled_modules, [module_address])
        self.assertEqual(safe_status.nonce, 4)

        safe_status = SafeStatus.objects.sorted_by_mined()[
            1
        ]  # Just processed execTransaction
        self.assertEqual(safe_status.enabled_modules, [])
        self.assertEqual(safe_status.nonce, 4)

        self.assertEqual(MultisigTransaction.objects.count(), 4)
        self.assertEqual(
            MultisigTransaction.objects.order_by("-nonce")[0].safe_tx_hash,
            to_0x_hex_str(multisig_tx.safe_tx_hash),
        )
        self.assertEqual(MultisigConfirmation.objects.count(), 5)

        # Check SafeReceived (ether received) on Safe -----------------------------------------------------------------
        value = 1256
        self.ethereum_client.get_transaction_receipt(
            self.send_ether(safe_address, value)
        )
        # Process events: SafeReceived
        self.assertEqual(self.safe_events_indexer.start(), (1, 1))
        self.safe_tx_processor.process_decoded_transactions(
            list(txs_decoded_queryset.all())
        )
        # Check there's an ether transaction
        internal_tx_queryset = InternalTx.objects.filter(
            value=value,
            tx_type=InternalTxType.CALL.value,
            call_type=EthereumTxCallType.CALL.value,
        )
        self.assertTrue(internal_tx_queryset.exists())
        self.assertTrue(internal_tx_queryset.get().is_ether_transfer)

        # Set fallback handler (nonce: 4) --------------------------------------------------------------------------
        new_fallback_handler = Account.create().address
        data = HexBytes(
            self.safe_contract.functions.setFallbackHandler(
                new_fallback_handler
            ).build_transaction({"gas": 1, "gasPrice": 1})["data"]
        )

        multisig_tx = safe.build_multisig_tx(safe_address, 0, data)
        multisig_tx.sign(owner_account_1.key)
        tx_hash, _ = multisig_tx.execute(self.ethereum_test_account.key)
        self.wait_for_receipt(tx_hash)
        # Process events: SafeMultiSigTransaction, ChangedFallbackHandler, ExecutionSuccess
        self.assertEqual(self.safe_events_indexer.start(), (3, 1))
        self.safe_tx_processor.process_decoded_transactions(
            list(txs_decoded_queryset.all())
        )
        # Add one SafeStatus increasing the nonce and another one changing the fallback handler
        self.assertEqual(SafeStatus.objects.count(), 12)
        safe_status = SafeStatus.objects.last_for_address(
            safe_address
        )  # Processed execTransaction and setFallbackHandler
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.fallback_handler, new_fallback_handler)
        self.assertEqual(safe_status.enabled_modules, [module_address])
        self.assertEqual(safe_status.nonce, 5)

        safe_status = SafeStatus.objects.sorted_by_mined()[
            1
        ]  # Just processed execTransaction
        self.assertEqual(safe_status.fallback_handler, fallback_handler)
        self.assertEqual(safe_status.enabled_modules, [module_address])
        self.assertEqual(safe_status.nonce, 5)

        self.assertEqual(MultisigTransaction.objects.count(), 5)
        self.assertEqual(
            MultisigTransaction.objects.order_by("-nonce")[0].safe_tx_hash,
            to_0x_hex_str(multisig_tx.safe_tx_hash),
        )
        self.assertEqual(MultisigConfirmation.objects.count(), 6)

        # Disable Module (nonce: 5) ----------------------------------------------------------------------------------
        data = HexBytes(
            self.safe_contract.functions.disableModule(
                SENTINEL_ADDRESS, module_address
            ).build_transaction({"gas": 1, "gasPrice": 1})["data"]
        )

        multisig_tx = safe.build_multisig_tx(safe_address, 0, data)
        multisig_tx.sign(owner_account_1.key)
        tx_hash, _ = multisig_tx.execute(self.ethereum_test_account.key)
        self.wait_for_receipt(tx_hash)
        # Process events: SafeMultiSigTransaction, DisabledModule, ExecutionSuccess
        self.assertEqual(self.safe_events_indexer.start(), (3, 1))
        self.safe_tx_processor.process_decoded_transactions(
            list(txs_decoded_queryset.all())
        )
        # Add one SafeStatus increasing the nonce and another one disabling the module
        self.assertEqual(SafeStatus.objects.count(), 14)
        safe_status = SafeStatus.objects.last_for_address(
            safe_address
        )  # Processed execTransaction and disableModule
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.nonce, 6)
        self.assertEqual(safe_status.enabled_modules, [])

        safe_status = SafeStatus.objects.sorted_by_mined()[
            1
        ]  # Just processed execTransaction
        self.assertEqual(safe_status.nonce, 6)
        self.assertEqual(safe_status.enabled_modules, [module_address])

        self.assertEqual(MultisigTransaction.objects.count(), 6)
        self.assertEqual(
            MultisigTransaction.objects.order_by("-nonce")[0].safe_tx_hash,
            to_0x_hex_str(multisig_tx.safe_tx_hash),
        )
        self.assertEqual(MultisigConfirmation.objects.count(), 7)

        # ApproveHash (no nonce) ------------------------------------------------------------------------------------
        random_hash = self.w3.keccak(text="Get schwifty")
        tx = safe.contract.functions.approveHash(random_hash).build_transaction(
            {
                "from": owner_account_1.address,
                "nonce": self.ethereum_client.get_nonce_for_account(
                    owner_account_1.address
                ),
            }
        )
        self.send_tx(tx, owner_account_1)
        # Process events: ApproveHash
        self.assertEqual(self.safe_events_indexer.start(), (1, 1))
        self.safe_tx_processor.process_decoded_transactions(
            list(txs_decoded_queryset.all())
        )
        # No SafeStatus was added
        self.assertEqual(SafeStatus.objects.count(), 14)
        # Check a MultisigConfirmation was created
        self.assertTrue(
            MultisigConfirmation.objects.filter(
                multisig_transaction_hash=to_0x_hex_str(random_hash)
            ).exists()
        )
        self.assertEqual(
            MultisigTransaction.objects.count(), 6
        )  # No MultisigTransaction was created
        self.assertEqual(
            MultisigConfirmation.objects.count(), 8
        )  # A MultisigConfirmation was created

        # Send ether (nonce: 6) ----------------------------------------------------------------------------------
        data = b""
        value = 122
        to = Account.create().address
        multisig_tx = safe.build_multisig_tx(to, value, data)
        multisig_tx.sign(owner_account_1.key)
        tx_hash, _ = multisig_tx.execute(self.ethereum_test_account.key)
        self.wait_for_receipt(tx_hash)
        # Process events: SafeMultiSigTransaction, ExecutionSuccess
        self.assertEqual(self.safe_events_indexer.start(), (3, 1))
        self.safe_tx_processor.process_decoded_transactions(
            list(txs_decoded_queryset.all())
        )
        # Add one SafeStatus increasing the nonce
        self.assertEqual(SafeStatus.objects.count(), 15)
        safe_status = SafeStatus.objects.last_for_address(
            safe_address
        )  # Processed execTransaction
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.nonce, 7)
        self.assertTrue(
            InternalTx.objects.filter(value=value, to=to).get().is_ether_transfer
        )

        self.assertEqual(MultisigTransaction.objects.count(), 7)
        self.assertEqual(
            MultisigTransaction.objects.order_by("-nonce")[0].safe_tx_hash,
            to_0x_hex_str(multisig_tx.safe_tx_hash),
        )
        self.assertEqual(MultisigConfirmation.objects.count(), 9)

        # Set transaction guard (nonce: 7) ---------------------------------
        guard_address = self.deploy_example_transaction_guard()
        data = HexBytes(
            self.safe_contract.functions.setGuard(guard_address).build_transaction(
                {"gas": 1, "gasPrice": 1}
            )["data"]
        )

        multisig_tx = safe.build_multisig_tx(safe_address, 0, data)
        multisig_tx.sign(owner_account_1.key)
        tx_hash, _ = multisig_tx.execute(self.ethereum_test_account.key)
        self.wait_for_receipt(tx_hash)
        # Process events: SafeMultiSigTransaction, ChangedGuard, ExecutionSuccess
        # 2 blocks will be processed due to the guard deployment
        self.assertEqual(self.safe_events_indexer.start(), (3, 2))
        self.safe_tx_processor.process_decoded_transactions(
            list(txs_decoded_queryset.all())
        )
        # Add one SafeStatus increasing the nonce and another one changing the guard
        self.assertEqual(SafeStatus.objects.count(), 17)
        safe_status = SafeStatus.objects.last_for_address(
            safe_address
        )  # Processed execTransaction and setGuard
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.nonce, 8)
        self.assertEqual(safe_status.guard, guard_address)

        safe_status = SafeStatus.objects.sorted_by_mined()[
            1
        ]  # Just processed execTransaction
        self.assertEqual(safe_status.nonce, 8)
        self.assertIsNone(safe_status.guard)

        # Check master copy did not change during the execution
        self.assertEqual(
            SafeStatus.objects.last_for_address(safe_address).master_copy,
            self.safe_contract.address,
        )

        self.assertEqual(
            MultisigTransaction.objects.order_by("-nonce")[0].safe_tx_hash,
            to_0x_hex_str(multisig_tx.safe_tx_hash),
        )
        expected_multisig_transactions = 8
        expected_multisig_confirmations = 10
        expected_safe_statuses = 17
        expected_internal_txs = 29
        expected_internal_txs_decoded = 18
        self.assertEqual(
            MultisigTransaction.objects.count(), expected_multisig_transactions
        )
        self.assertEqual(
            MultisigConfirmation.objects.count(), expected_multisig_confirmations
        )
        self.assertEqual(SafeStatus.objects.count(), expected_safe_statuses)
        self.assertEqual(InternalTx.objects.count(), expected_internal_txs)
        self.assertEqual(
            InternalTxDecoded.objects.count(), expected_internal_txs_decoded
        )

        # Event processing should be idempotent, so no changes must be done if everything is processed again
        safe_l2_master_copy.tx_block_number = initial_block_number
        safe_l2_master_copy.save(update_fields=["tx_block_number"])
        blocks_processed = (
            self.safe_events_indexer.ethereum_client.current_block_number
            - initial_block_number
            + 1
        )
        self.assertEqual(
            self.safe_events_indexer.start(), (0, blocks_processed)
        )  # No new events are processed when reindexing
        InternalTxDecoded.objects.update(processed=False)
        SafeStatus.objects.all().delete()
        self.assertEqual(
            len(
                self.safe_tx_processor.process_decoded_transactions(
                    list(txs_decoded_queryset.all())
                )
            ),
            expected_internal_txs_decoded,
        )
        self.assertEqual(
            MultisigTransaction.objects.count(), expected_multisig_transactions
        )
        self.assertEqual(
            MultisigConfirmation.objects.count(), expected_multisig_confirmations
        )
        self.assertEqual(SafeStatus.objects.count(), expected_safe_statuses)
        self.assertEqual(InternalTx.objects.count(), expected_internal_txs)
        self.assertEqual(
            InternalTxDecoded.objects.count(), expected_internal_txs_decoded
        )

    def test_safe_events_indexer_zksync(self):
        owner_account_1 = self.ethereum_test_account
        owners = [owner_account_1.address]
        threshold = 1
        to = NULL_ADDRESS
        data = b""
        fallback_handler = NULL_ADDRESS
        payment_token = NULL_ADDRESS
        payment = 0
        payment_receiver = NULL_ADDRESS
        initializer = HexBytes(
            self.safe_contract.functions.setup(
                owners,
                threshold,
                to,
                data,
                fallback_handler,
                payment_token,
                payment,
                payment_receiver,
            ).build_transaction({"gas": 1, "gasPrice": 1})["data"]
        )
        initial_block_number = self.ethereum_client.current_block_number + 1
        SafeMasterCopyFactory(
            address=self.safe_contract.address,
            initial_block_number=initial_block_number,
            tx_block_number=initial_block_number,
            version=self.safe_contract_version,
            l2=True,
        )
        ethereum_tx_sent = self.proxy_factory.deploy_proxy_contract_with_nonce(
            self.ethereum_test_account,
            self.safe_contract.address,
            initializer=initializer,
        )
        self.wait_for_receipt(ethereum_tx_sent.tx_hash)
        safe_address = ethereum_tx_sent.contract_address
        safe_contract = self.get_safe_contract(self.w3, safe_address)
        self.assertEqual(
            safe_contract.functions.VERSION().call(), self.safe_contract_version
        )
        self.assertEqual(self.safe_events_indexer.start(), (2, 1))

        # Check SafeReceived (ether received) on Safe -----------------------------------------------------------------
        value = 1256
        self.ethereum_client.get_transaction_receipt(
            self.send_ether(safe_address, value)
        )
        # Process events: SafeReceived
        with self.settings(ETH_ZKSYNC_COMPATIBLE_NETWORK=True):
            self.safe_events_indexer = SafeEventsIndexer(
                self.ethereum_client, confirmations=0, blocks_to_reindex_again=0
            )
        # No events are processed
        self.assertEqual(self.safe_events_indexer.start(), (0, 1))

    def test_element_already_processed_checker(self):
        # SafeEventsIndexer does not use bulk saving into database,
        # so mark_as_processed is just a optimization but not critical

        # Create transaction in db so not fetching of transaction is needed
        for safe_event in safe_events_mock:
            tx_hash = safe_event["transactionHash"]
            block_hash = safe_event["blockHash"]
            if not EthereumTx.objects.filter(tx_hash=tx_hash).exists():
                EthereumTxFactory(tx_hash=tx_hash, block__block_hash=block_hash)

        # After the first processing transactions will be cached to prevent reprocessing
        processed_element_cache = self.safe_events_indexer.element_already_processed_checker._processed_element_cache
        self.assertEqual(len(processed_element_cache), 0)
        self.assertEqual(
            len(self.safe_events_indexer.process_elements(safe_events_mock)), 29
        )
        self.assertEqual(
            len(processed_element_cache), 28
        )  # Child internal txs (Ether transfers) don't count

        # Transactions are cached and will not be reprocessed
        self.assertEqual(
            len(self.safe_events_indexer.process_elements(safe_events_mock)), 0
        )
        self.assertEqual(
            len(self.safe_events_indexer.process_elements(safe_events_mock)), 0
        )

        # Even if we empty the cache, events will not be reprocessed again
        self.safe_events_indexer.element_already_processed_checker.clear()
        self.assertEqual(
            len(self.safe_events_indexer.process_elements(safe_events_mock)), 0
        )

    def test_auto_adjust_block_limit(self):
        self.safe_events_indexer.block_process_limit = 1
        self.safe_events_indexer.block_process_limit_max = 5
        with self.safe_events_indexer.auto_adjust_block_limit(100, 100):
            pass

        self.assertEqual(self.safe_events_indexer.block_process_limit, 2)

        with self.safe_events_indexer.auto_adjust_block_limit(100, 101):
            pass
        self.assertEqual(self.safe_events_indexer.block_process_limit, 4)

        # Check it cannot go further than `block_process_limit_max`
        with self.safe_events_indexer.auto_adjust_block_limit(100, 103):
            pass
        self.assertEqual(self.safe_events_indexer.block_process_limit, 5)

        with self.safe_events_indexer.auto_adjust_block_limit(100, 104):
            pass
        self.assertEqual(self.safe_events_indexer.block_process_limit, 5)

    def test_auto_adjust_block_limit_at_max_does_not_log(self):
        logger_name = "safe_transaction_service.history.indexers.ethereum_indexer"
        self.safe_events_indexer.block_process_limit = 3
        self.safe_events_indexer.block_process_limit_max = 5

        # Doubling 3 goes over the max, so it is capped and logged once
        with self.assertLogs(logger_name, level="INFO") as cm:
            with self.safe_events_indexer.auto_adjust_block_limit(100, 102):
                pass
        self.assertEqual(self.safe_events_indexer.block_process_limit, 5)
        self.assertEqual(len(cm.records), 1)
        self.assertIn("to 5", cm.output[0])

        # Already at the max: nothing changes and nothing is logged
        for _ in range(3):
            with self.assertNoLogs(logger_name, level="INFO"):
                with self.safe_events_indexer.auto_adjust_block_limit(100, 104):
                    pass
            self.assertEqual(self.safe_events_indexer.block_process_limit, 5)

        # Same for the `+20` increase branch
        with mock.patch(
            "safe_transaction_service.history.indexers.ethereum_indexer.time.monotonic",
            side_effect=[0, 3],
        ):
            with self.assertNoLogs(logger_name, level="INFO"):
                with self.safe_events_indexer.auto_adjust_block_limit(100, 104):
                    pass
        self.assertEqual(self.safe_events_indexer.block_process_limit, 5)

    def test_get_safe_creation_events(self):
        decoded_elements = self.safe_events_indexer.decode_elements(safe_events_mock)
        self.assertEqual(len(decoded_elements), 28)
        safe_creation_events = self.safe_events_indexer._get_safe_creation_events(
            decoded_elements
        )
        self.assertEqual(len(safe_creation_events), 1)
        safe_address = "0x0059c65c3d2325D77E9288E022D24d3972b1799D"  # Safe address created in safe_events_mock
        self.assertEqual(len(safe_creation_events[safe_address]), 2)
        self.assertEqual(safe_creation_events[safe_address][0]["event"], "SafeSetup")
        self.assertEqual(
            safe_creation_events[safe_address][1]["event"], "ProxyCreation"
        )

        # Add a ProxyCreation and SafeSetup event for different safe address
        modified_safe_events_mock = safe_events_mock.copy()  # Avoid race conditions
        modified_safe_events_mock.append(proxy_creation_event_mock[0])
        modified_safe_events_mock.append(setup_events_mock[0])
        decoded_elements = self.safe_events_indexer.decode_elements(
            modified_safe_events_mock
        )
        safe_creation_events = self.safe_events_indexer._get_safe_creation_events(
            decoded_elements
        )
        self.assertEqual(len(safe_creation_events), 3)
        new_setup_event = "0x33310eeBb69B19963dA4a16Aeafac78AB6901fbB"
        self.assertEqual(len(safe_creation_events[new_setup_event]), 1)
        self.assertEqual(safe_creation_events[new_setup_event][0]["event"], "SafeSetup")
        new_proxy_event = "0x999E362288fA8313c56b59e7AB0ead4afA92441e"
        self.assertEqual(len(safe_creation_events[new_proxy_event]), 1)
        self.assertEqual(
            safe_creation_events[new_proxy_event][0]["event"], "ProxyCreation"
        )
        # Previous events should remains equal
        self.assertEqual(len(safe_creation_events[safe_address]), 2)
        self.assertEqual(safe_creation_events[safe_address][0]["event"], "SafeSetup")
        self.assertEqual(
            safe_creation_events[safe_address][1]["event"], "ProxyCreation"
        )

    def test_proxy_creation_event_without_initializer(self):
        initial_block_number = self.ethereum_client.current_block_number + 1
        SafeMasterCopyFactory(
            address=self.safe_contract.address,
            initial_block_number=initial_block_number,
            tx_block_number=initial_block_number,
            version=self.safe_contract_version,
            l2=True,
        )
        ethereum_tx_sent = self.proxy_factory.deploy_proxy_contract_with_nonce(
            self.ethereum_test_account,
            self.safe_contract.address,
            initializer=b"",
        )
        self.wait_for_receipt(ethereum_tx_sent.tx_hash)
        safe_address = ethereum_tx_sent.contract_address
        self.assertEqual(InternalTx.objects.count(), 0)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)
        self.assertEqual(self.safe_events_indexer.start(), (1, 1))
        self.assertEqual(
            InternalTxDecoded.objects.count(), 0
        )  # Just created without setup
        self.assertEqual(InternalTx.objects.count(), 1)  # Proxy factory
        # Proxy creation InternalTx must contain the Safe address
        self.assertEqual(
            InternalTx.objects.filter(contract_address=safe_address).count(), 1
        )
        # Call setup
        owner_account_1 = self.ethereum_test_account
        owners = [owner_account_1.address]
        threshold = 1
        to = NULL_ADDRESS
        data = b""
        fallback_handler = NULL_ADDRESS
        payment_token = NULL_ADDRESS
        payment = 0
        payment_receiver = NULL_ADDRESS
        deployed_safe_contract = self.get_safe_contract(self.w3, safe_address)
        setup_call = deployed_safe_contract.functions.setup(
            owners,
            threshold,
            to,
            data,
            fallback_handler,
            payment_token,
            payment,
            payment_receiver,
        ).build_transaction(
            {"nonce": self.w3.eth.get_transaction_count(owner_account_1.address)}
        )
        self.send_tx(setup_call, owner_account_1)
        self.assertEqual(self.safe_events_indexer.start(), (1, 1))
        # We remove the proxyCreation internaltx
        self.assertEqual(InternalTx.objects.count(), 1)
        self.assertEqual(InternalTxDecoded.objects.count(), 1)
        # TODO get singleton address when setup and creation are not indexed together
        # self.assertEqual(InternalTx.objects.filter(contract_address=None, to=self.safe_contract.address).count(), 1)
        # ProxyCreation first and SafeSetup later indexed together
        ethereum_tx_sent = self.proxy_factory.deploy_proxy_contract_with_nonce(
            self.ethereum_test_account,
            self.safe_contract.address,
            initializer=b"",
        )
        self.wait_for_receipt(ethereum_tx_sent.tx_hash)
        safe_address = ethereum_tx_sent.contract_address
        deployed_safe_contract = self.get_safe_contract(self.w3, safe_address)
        setup_call = deployed_safe_contract.functions.setup(
            owners,
            threshold,
            to,
            data,
            fallback_handler,
            payment_token,
            payment,
            payment_receiver,
        ).build_transaction(
            {"nonce": self.w3.eth.get_transaction_count(owner_account_1.address)}
        )
        self.send_tx(setup_call, owner_account_1)
        self.assertEqual(self.safe_events_indexer.start(), (2, 2))
        # Proxy creation InternalTx must contain the Safe address
        self.assertEqual(
            InternalTx.objects.filter(contract_address=safe_address).count(), 1
        )
        self.assertEqual(
            InternalTx.objects.filter(
                contract_address=None, to=self.safe_contract.address
            ).count(),
            1,
        )

    def test_process_safe_creation_events_forcing_duplicate_events(self):
        # Insert a lonely ProxyCreation event
        proxy_creation_events = self.safe_events_indexer.decode_elements(
            proxy_creation_event_mock[:1]
        )
        block = EthereumBlockFactory(block_hash=proxy_creation_events[0]["blockHash"])
        EthereumTxFactory(
            tx_hash=proxy_creation_events[0]["transactionHash"], block=block
        )
        self.assertEqual(len(proxy_creation_events), 1)
        safe_creation_events = self.safe_events_indexer._get_safe_creation_events(
            proxy_creation_events
        )
        self.assertEqual(len(safe_creation_events), 1)
        internal_txs = self.safe_events_indexer._process_safe_creation_events(
            safe_creation_events,
        )
        self.assertEqual(len(internal_txs), 1)
        self.assertEqual(InternalTx.objects.count(), 1)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)

        # Insert the same previous proxy creation event shouldn't be possible
        internal_txs = self.safe_events_indexer._process_safe_creation_events(
            safe_creation_events,
        )
        self.assertEqual(len(internal_txs), 0)
        self.assertEqual(InternalTx.objects.count(), 1)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)

        # Add new proxyCreation to the events list
        proxy_creation_events = self.safe_events_indexer.decode_elements(
            proxy_creation_event_mock[:2]
        )
        proxy_block = EthereumBlockFactory(
            block_hash=proxy_creation_events[1]["blockHash"]
        )
        EthereumTxFactory(
            tx_hash=proxy_creation_events[1]["transactionHash"], block=proxy_block
        )
        self.assertEqual(len(proxy_creation_events), 2)
        safe_creation_events = self.safe_events_indexer._get_safe_creation_events(
            proxy_creation_events
        )
        self.assertEqual(len(safe_creation_events), 2)
        internal_txs = self.safe_events_indexer._process_safe_creation_events(
            safe_creation_events,
        )
        self.assertEqual(len(internal_txs), 1)
        self.assertEqual(InternalTx.objects.count(), 2)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)

        # Try to insert the same events shouldn't insert anything
        internal_txs = self.safe_events_indexer._process_safe_creation_events(
            safe_creation_events,
        )
        self.assertEqual(len(internal_txs), 0)
        self.assertEqual(InternalTx.objects.count(), 2)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)

        # Add setup event to the last proxyCreation event
        creation_events_mock = proxy_creation_event_mock
        creation_events_mock.append(setup_events_mock[1])
        creation_events = self.safe_events_indexer.decode_elements(creation_events_mock)
        setup_block = EthereumBlockFactory(block_hash=creation_events[2]["blockHash"])
        EthereumTxFactory(
            tx_hash=creation_events[2]["transactionHash"], block=setup_block
        )
        safe_creation_events = self.safe_events_indexer._get_safe_creation_events(
            creation_events
        )
        internal_txs = self.safe_events_indexer._process_safe_creation_events(
            safe_creation_events,
        )
        self.assertEqual(len(internal_txs), 1)
        self.assertEqual(InternalTx.objects.count(), 3)
        self.assertEqual(InternalTxDecoded.objects.count(), 1)

        # Process the same events shouldn't insert anything
        internal_txs = self.safe_events_indexer._process_safe_creation_events(
            safe_creation_events,
        )
        self.assertEqual(len(internal_txs), 0)
        self.assertEqual(InternalTx.objects.count(), 3)
        self.assertEqual(InternalTxDecoded.objects.count(), 1)

    def test_conditional_indexing_disabled(self):
        """
        Test that when conditional indexing is disabled (default), all events are processed
        regardless of the initiator.
        """
        # Create ethereum txs for the mocks (the _from doesn't matter when disabled)
        for safe_event in safe_events_mock:
            tx_hash = safe_event["transactionHash"]
            block_hash = safe_event["blockHash"]
            if not EthereumTx.objects.filter(tx_hash=tx_hash).exists():
                EthereumTxFactory(tx_hash=tx_hash, block__block_hash=block_hash)

        self.assertEqual(InternalTx.objects.count(), 0)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)

        # Process events without conditional indexing (ignored_initiators=set())
        safe_events_indexer = SafeEventsIndexer(
            self.ethereum_client,
            confirmations=0,
            blocks_to_reindex_again=0,
            ignored_initiators=set(),
        )
        safe_events_indexer.process_elements(safe_events_mock)

        # Safe should be processed normally
        safe_address = "0x0059c65c3d2325D77E9288E022D24d3972b1799D"
        # InternalTxDecoded should be created for the Safe setup
        self.assertTrue(
            InternalTxDecoded.objects.filter(
                safe_address=safe_address, function_name="setup"
            ).exists()
        )

    def test_conditional_indexing_allowed_initiator(self):
        """
        Test that when conditional indexing is enabled, events from transactions
        with non-blocklisted _from addresses are processed.
        """
        # The initiator (ethereum_tx._from) for the Safe creation transaction
        tx_sender = "0xA21E2615ED32CE9DdFc53A1B0ccFE689e9152f25"
        # Use a different address in blocklist, so tx_sender is allowed
        different_address = Account.create().address

        # Create ethereum txs for the mocks with the tx_sender as _from
        for safe_event in safe_events_mock:
            tx_hash = safe_event["transactionHash"]
            block_hash = safe_event["blockHash"]
            if not EthereumTx.objects.filter(tx_hash=tx_hash).exists():
                EthereumTxFactory(
                    tx_hash=tx_hash, block__block_hash=block_hash, _from=tx_sender
                )

        self.assertEqual(InternalTx.objects.count(), 0)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)

        # Process events with conditional indexing enabled but initiator not in blocklist
        safe_events_indexer = SafeEventsIndexer(
            self.ethereum_client,
            confirmations=0,
            blocks_to_reindex_again=0,
            ignored_initiators={different_address},
        )
        safe_events_indexer.process_elements(safe_events_mock)

        # The Safe address from the mock is 0x0059c65c3d2325D77E9288E022D24d3972b1799D
        safe_address = "0x0059c65c3d2325D77E9288E022D24d3972b1799D"

        # InternalTxDecoded should be created for the Safe setup (events were processed)
        self.assertTrue(
            InternalTxDecoded.objects.filter(
                safe_address=safe_address, function_name="setup"
            ).exists()
        )

    def test_conditional_indexing_blocklisted_initiator(self):
        """
        Test that when conditional indexing is enabled, events from transactions
        with blocklisted _from addresses are NOT processed.
        """
        # The initiator (ethereum_tx._from) for the Safe creation transaction
        blocklisted_initiator = "0xA21E2615ED32CE9DdFc53A1B0ccFE689e9152f25"

        # Create ethereum txs for the mocks with blocklisted_initiator as _from
        for safe_event in safe_events_mock:
            tx_hash = safe_event["transactionHash"]
            block_hash = safe_event["blockHash"]
            if not EthereumTx.objects.filter(tx_hash=tx_hash).exists():
                EthereumTxFactory(
                    tx_hash=tx_hash,
                    block__block_hash=block_hash,
                    _from=blocklisted_initiator,
                )

        self.assertEqual(InternalTx.objects.count(), 0)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)

        # Process events with blocklisted initiator and conditional indexing enabled
        safe_events_indexer = SafeEventsIndexer(
            self.ethereum_client,
            confirmations=0,
            blocks_to_reindex_again=0,
            ignored_initiators={blocklisted_initiator},
        )
        safe_events_indexer.process_elements(safe_events_mock)

        # The Safe address from the mock is 0x0059c65c3d2325D77E9288E022D24d3972b1799D
        safe_address = "0x0059c65c3d2325D77E9288E022D24d3972b1799D"

        # No InternalTxDecoded should be created for the Safe setup (events were filtered)
        self.assertEqual(
            InternalTxDecoded.objects.filter(safe_address=safe_address).count(), 0
        )

    def test_conditional_indexing_mixed_initiators(self):
        """
        Test that when conditional indexing is enabled, only events from transactions
        with non-blocklisted _from addresses are processed.

        This tests the scenario where some transactions are from allowed initiators
        and some are from blocklisted initiators.
        """
        allowed_initiator = "0xA21E2615ED32CE9DdFc53A1B0ccFE689e9152f25"
        blocklisted_initiator = Account.create().address

        # Create ethereum txs with different initiators
        # First tx (creation) from allowed initiator, second tx from blocklisted
        tx_hashes_seen = set()
        for safe_event in safe_events_mock:
            tx_hash = safe_event["transactionHash"]
            block_hash = safe_event["blockHash"]
            if (
                tx_hash not in tx_hashes_seen
                and not EthereumTx.objects.filter(tx_hash=tx_hash).exists()
            ):
                tx_hashes_seen.add(tx_hash)
                # First unique tx gets allowed initiator
                initiator = (
                    allowed_initiator
                    if len(tx_hashes_seen) == 1
                    else blocklisted_initiator
                )
                EthereumTxFactory(
                    tx_hash=tx_hash, block__block_hash=block_hash, _from=initiator
                )

        self.assertEqual(InternalTx.objects.count(), 0)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)

        # Process events with conditional indexing enabled
        safe_events_indexer = SafeEventsIndexer(
            self.ethereum_client,
            confirmations=0,
            blocks_to_reindex_again=0,
            ignored_initiators={blocklisted_initiator},
        )
        safe_events_indexer.process_elements(safe_events_mock)

        safe_address = "0x0059c65c3d2325D77E9288E022D24d3972b1799D"

        # Only events from the first (allowed) transaction should be processed
        # The SafeSetup and ProxyCreation events are in the first tx, so setup should exist
        self.assertTrue(
            InternalTxDecoded.objects.filter(
                safe_address=safe_address, function_name="setup"
            ).exists()
        )
        # But events from the second (blocklisted) transaction should not be processed
        # The number of InternalTx should be limited to just the creation events
        self.assertEqual(
            InternalTx.objects.count(), 2
        )  # Only ProxyCreation and SafeSetup

    def test_conditional_indexing_creation_and_non_creation_same_batch(self):
        """
        Test that when conditional indexing is enabled and creation events + non-creation
        events for the same Safe are processed in the same batch, both are indexed correctly.

        This tests the race condition fix: SafeContract must be created during creation
        event processing so that non-creation events aren't filtered out when checking
        SafeContract.objects.get_existing_addresses().
        """
        # Use an allowed initiator (not in blocklist)
        allowed_initiator = "0xA21E2615ED32CE9DdFc53A1B0ccFE689e9152f25"
        # Use a different address in blocklist
        blocklisted_address = Account.create().address

        # Create ethereum txs for the mocks with allowed_initiator as _from
        for safe_event in safe_events_mock:
            tx_hash = safe_event["transactionHash"]
            block_hash = safe_event["blockHash"]
            if not EthereumTx.objects.filter(tx_hash=tx_hash).exists():
                EthereumTxFactory(
                    tx_hash=tx_hash,
                    block__block_hash=block_hash,
                    _from=allowed_initiator,
                )

        self.assertEqual(InternalTx.objects.count(), 0)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)
        self.assertEqual(SafeContract.objects.count(), 0)

        # Process ALL events in a single batch with conditional indexing enabled
        safe_events_indexer = SafeEventsIndexer(
            self.ethereum_client,
            confirmations=0,
            blocks_to_reindex_again=0,
            ignored_initiators={blocklisted_address},
        )
        safe_events_indexer.process_elements(safe_events_mock)

        safe_address = "0x0059c65c3d2325D77E9288E022D24d3972b1799D"

        # SafeContract should be created during indexing (not by SafeTxProcessor)
        self.assertTrue(
            SafeContract.objects.filter(address=safe_address).exists(),
            "SafeContract should be created during creation event processing",
        )

        # SafeSetup should be processed (creation event)
        self.assertTrue(
            InternalTxDecoded.objects.filter(
                safe_address=safe_address, function_name="setup"
            ).exists(),
            "SafeSetup event should be processed",
        )

        # Non-creation events should also be processed (AddedOwner, etc.)
        # The mock has multiple SafeMultiSigTransaction events in blocks 77-86.
        # If SafeContract wasn't created during creation processing, these would be filtered.
        self.assertTrue(
            InternalTxDecoded.objects.filter(
                safe_address=safe_address, function_name="execTransaction"
            ).exists(),
            "Non-creation events should be processed because SafeContract "
            "was created during creation event processing",
        )

    def test_conditional_indexing_blocklisted_to(self):
        """
        Test that when conditional indexing is enabled, events from transactions
        with blocklisted 'to' addresses are NOT processed.
        """
        # The 'to' address for the Safe creation transaction
        blocklisted_to_address = "0x4e1DCf7AD4e460CfD30791CCC4F9c8a4f820ec67"

        # Create ethereum txs for the mocks with blocklisted_to_address as 'to'
        for safe_event in safe_events_mock:
            tx_hash = safe_event["transactionHash"]
            block_hash = safe_event["blockHash"]
            if not EthereumTx.objects.filter(tx_hash=tx_hash).exists():
                EthereumTxFactory(
                    tx_hash=tx_hash,
                    block__block_hash=block_hash,
                    to=blocklisted_to_address,
                )

        self.assertEqual(InternalTx.objects.count(), 0)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)

        # Process events with blocklisted 'to' and conditional indexing enabled
        safe_events_indexer = SafeEventsIndexer(
            self.ethereum_client,
            confirmations=0,
            blocks_to_reindex_again=0,
            ignored_to={blocklisted_to_address},
        )
        safe_events_indexer.process_elements(safe_events_mock)

        # The Safe address from the mock is 0x0059c65c3d2325D77E9288E022D24d3972b1799D
        safe_address = "0x0059c65c3d2325D77E9288E022D24d3972b1799D"

        # No InternalTxDecoded should be created for the Safe setup (events were filtered)
        self.assertEqual(
            InternalTxDecoded.objects.filter(safe_address=safe_address).count(), 0
        )

    def test_conditional_indexing_allowed_to(self):
        """
        Test that when conditional indexing is enabled, events from transactions
        with non-blocklisted 'to' addresses are processed.
        """
        tx_to_address = "0x4e1DCf7AD4e460CfD30791CCC4F9c8a4f820ec67"
        # Use a different address in blocklist, so tx_to_address is allowed
        different_address = Account.create().address

        # Create ethereum txs for the mocks with the tx_to_address as 'to'
        for safe_event in safe_events_mock:
            tx_hash = safe_event["transactionHash"]
            block_hash = safe_event["blockHash"]
            if not EthereumTx.objects.filter(tx_hash=tx_hash).exists():
                EthereumTxFactory(
                    tx_hash=tx_hash,
                    block__block_hash=block_hash,
                    to=tx_to_address,
                )

        self.assertEqual(InternalTx.objects.count(), 0)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)

        # Process events with conditional indexing enabled but 'to' not in blocklist
        safe_events_indexer = SafeEventsIndexer(
            self.ethereum_client,
            confirmations=0,
            blocks_to_reindex_again=0,
            ignored_to={different_address},
        )
        safe_events_indexer.process_elements(safe_events_mock)

        # The Safe address from the mock is 0x0059c65c3d2325D77E9288E022D24d3972b1799D
        safe_address = "0x0059c65c3d2325D77E9288E022D24d3972b1799D"

        # InternalTxDecoded should be created for the Safe setup (events were processed)
        self.assertTrue(
            InternalTxDecoded.objects.filter(
                safe_address=safe_address, function_name="setup"
            ).exists()
        )

    def test_conditional_indexing_mixed_from_and_to(self):
        """
        Test that when conditional indexing is enabled, transactions are filtered
        when either _from OR to is blocklisted.

        This tests the scenario where some transactions are blocklisted by _from
        and some by to.
        """
        allowed_initiator = "0xA21E2615ED32CE9DdFc53A1B0ccFE689e9152f25"
        blocklisted_initiator = Account.create().address
        allowed_to = "0x4e1DCf7AD4e460CfD30791CCC4F9c8a4f820ec67"
        blocklisted_to = Account.create().address

        # Create ethereum txs with different initiators and to addresses
        # First tx (creation) is allowed, second tx has blocklisted 'to'
        tx_hashes_seen = set()
        for safe_event in safe_events_mock:
            tx_hash = safe_event["transactionHash"]
            block_hash = safe_event["blockHash"]
            if (
                tx_hash not in tx_hashes_seen
                and not EthereumTx.objects.filter(tx_hash=tx_hash).exists()
            ):
                tx_hashes_seen.add(tx_hash)
                # First unique tx is allowed, second tx has blocklisted 'to'
                if len(tx_hashes_seen) == 1:
                    EthereumTxFactory(
                        tx_hash=tx_hash,
                        block__block_hash=block_hash,
                        _from=allowed_initiator,
                        to=allowed_to,
                    )
                else:
                    EthereumTxFactory(
                        tx_hash=tx_hash,
                        block__block_hash=block_hash,
                        _from=allowed_initiator,  # From is allowed
                        to=blocklisted_to,  # But 'to' is blocklisted
                    )

        self.assertEqual(InternalTx.objects.count(), 0)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)

        # Process events with both blocklists configured
        safe_events_indexer = SafeEventsIndexer(
            self.ethereum_client,
            confirmations=0,
            blocks_to_reindex_again=0,
            ignored_initiators={blocklisted_initiator},
            ignored_to={blocklisted_to},
        )
        safe_events_indexer.process_elements(safe_events_mock)

        safe_address = "0x0059c65c3d2325D77E9288E022D24d3972b1799D"

        # Only events from the first (allowed) transaction should be processed
        # The SafeSetup and ProxyCreation events are in the first tx, so setup should exist
        self.assertTrue(
            InternalTxDecoded.objects.filter(
                safe_address=safe_address, function_name="setup"
            ).exists()
        )
        # But events from the second transaction should not be processed
        # (even though _from is allowed, 'to' is blocklisted)
        # The number of InternalTx should be limited to just the creation events
        self.assertEqual(
            InternalTx.objects.count(), 2
        )  # Only ProxyCreation and SafeSetup

    def test_conditional_indexing_receipt_fetch_failure(self):
        """
        When conditional indexing is enabled and a tx receipt cannot be fetched,
        `process_elements` must raise `TransactionNotFoundException` so the block
        range is retried on a later run. No events must be processed (no InternalTx
        pointing at a missing EthereumTx) and no log receipt must be marked
        processed, since advancing past them would drop their events.
        """
        allowed_initiator = "0xA21E2615ED32CE9DdFc53A1B0ccFE689e9152f25"
        blocklisted_address = Account.create().address

        # Do NOT create EthereumTx rows: txs are missing and must be fetched from RPC
        self.assertEqual(EthereumTx.objects.count(), 0)

        # Build fake TxData (without receipt) for each unique tx hash in the mock
        block_hash_by_tx_hash: dict[HexBytes, HexBytes] = {}
        for safe_event in safe_events_mock:
            block_hash_by_tx_hash.setdefault(
                HexBytes(safe_event["transactionHash"]),
                HexBytes(safe_event["blockHash"]),
            )
        fake_txs = {
            tx_hash: AttributeDict(
                {
                    "hash": tx_hash,
                    "from": allowed_initiator,
                    "to": allowed_initiator,
                    "blockHash": block_hash,
                }
            )
            for tx_hash, block_hash in block_hash_by_tx_hash.items()
        }

        def get_transactions_mock(tx_hashes):
            return [fake_txs[HexBytes(tx_hash)] for tx_hash in tx_hashes]

        safe_events_indexer = SafeEventsIndexer(
            self.ethereum_client,
            confirmations=0,
            blocks_to_reindex_again=0,
            ignored_initiators={blocklisted_address},
        )

        with (
            mock.patch.object(
                self.ethereum_client,
                "get_transactions",
                side_effect=get_transactions_mock,
            ),
            mock.patch.object(
                self.ethereum_client,
                "get_transaction_receipts",
                side_effect=lambda tx_hashes: [None] * len(tx_hashes),
            ),
            mock.patch.object(
                self.ethereum_client, "get_transaction_receipt", return_value=None
            ),
        ):
            with self.assertRaises(TransactionNotFoundException):
                safe_events_indexer.process_elements(safe_events_mock)

        # Receipt fetch failed: no InternalTx/InternalTxDecoded created
        self.assertEqual(InternalTx.objects.count(), 0)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)

        # Log receipts must remain unprocessed so they are retried on a later run
        for safe_event in safe_events_mock:
            self.assertFalse(
                safe_events_indexer._is_processed(
                    safe_event["transactionHash"],
                    safe_event["blockHash"],
                    safe_event["logIndex"],
                )
            )

    def test_conditional_indexing_tx_fetch_failure(self):
        """
        When conditional indexing is enabled and a tx cannot be fetched, `process_elements`
        must raise `TransactionNotFoundException` so the block range is retried on a later
        run. No events must be processed and no log receipt must be marked processed, since
        advancing past them would drop their events.
        """
        blocklisted_address = Account.create().address

        # Do NOT create EthereumTx rows: txs are missing and must be fetched from RPC
        self.assertEqual(EthereumTx.objects.count(), 0)

        safe_events_indexer = SafeEventsIndexer(
            self.ethereum_client,
            confirmations=0,
            blocks_to_reindex_again=0,
            ignored_initiators={blocklisted_address},
        )

        with (
            mock.patch.object(
                self.ethereum_client,
                "get_transactions",
                side_effect=lambda tx_hashes: [None] * len(tx_hashes),
            ),
            mock.patch.object(
                self.ethereum_client, "get_transaction", return_value=None
            ),
        ):
            with self.assertRaises(TransactionNotFoundException):
                safe_events_indexer.process_elements(safe_events_mock)

        # Tx fetch failed: no InternalTx/InternalTxDecoded created
        self.assertEqual(InternalTx.objects.count(), 0)
        self.assertEqual(InternalTxDecoded.objects.count(), 0)

        # Log receipts must remain unprocessed so they are retried on a later run
        for safe_event in safe_events_mock:
            self.assertFalse(
                safe_events_indexer._is_processed(
                    safe_event["transactionHash"],
                    safe_event["blockHash"],
                    safe_event["logIndex"],
                )
            )


class TestSafeEventsIndexerV1_5_0(SafeEventsIndexerBaseAbstractTestBase):
    @property
    def safe_contract_version(self) -> str:
        return "1.5.0"

    @property
    def safe_contract(self):
        """
        :return: Last Safe Contract available
        """
        return self.safe_contract_V1_5_0

    def get_safe_contract(self, w3: Web3, address: ChecksumAddress):
        """
        :return: Last Safe Contract available
        """
        return get_safe_V1_5_0_contract(w3, address=address)

    def test_safe_module_guard_events(self):
        owner_account_1 = self.ethereum_test_account
        owners = [owner_account_1.address]
        threshold = 1
        to = NULL_ADDRESS
        data = b""
        fallback_handler = NULL_ADDRESS
        payment_token = NULL_ADDRESS
        payment = 0
        payment_receiver = NULL_ADDRESS
        initializer = HexBytes(
            self.safe_contract.functions.setup(
                owners,
                threshold,
                to,
                data,
                fallback_handler,
                payment_token,
                payment,
                payment_receiver,
            ).build_transaction({"gas": 1, "gasPrice": 1})["data"]
        )
        initial_block_number = self.ethereum_client.current_block_number + 1
        safe_l2_master_copy = SafeMasterCopyFactory(
            address=self.safe_contract.address,
            initial_block_number=initial_block_number,
            tx_block_number=initial_block_number,
            version=self.safe_contract_version,
            l2=True,
        )
        ethereum_tx_sent = self.proxy_factory.deploy_proxy_contract_with_nonce(
            self.ethereum_test_account,
            self.safe_contract.address,
            initializer=initializer,
        )
        self.wait_for_receipt(ethereum_tx_sent.tx_hash)
        safe_address = ethereum_tx_sent.contract_address
        safe = Safe(safe_address, self.ethereum_client)
        self.assertEqual(self.safe_events_indexer.start(), (2, 1))

        # Set transaction guard (nonce: 0) ---------------------------------
        module_guard_address = self.deploy_example_module_guard()
        data = HexBytes(
            self.safe_contract.functions.setModuleGuard(
                module_guard_address
            ).build_transaction({"gas": 1, "gasPrice": 1})["data"]
        )

        multisig_tx = safe.build_multisig_tx(safe_address, 0, data)
        multisig_tx.sign(owner_account_1.key)
        tx_hash, _ = multisig_tx.execute(self.ethereum_test_account.key)
        self.wait_for_receipt(tx_hash)
        # Process events: SafeMultiSigTransaction, ChangedModuleGuard, ExecutionSuccess
        # 2 blocks will be processed due to the module guard deployment
        self.assertEqual(self.safe_events_indexer.start(), (3, 2))
        txs_decoded_queryset = InternalTxDecoded.objects.pending_for_safes()
        self.safe_tx_processor.process_decoded_transactions(
            list(txs_decoded_queryset.all())
        )
        # Add one SafeStatus from setup, one increasing the nonce, and one changing the module guard
        self.assertEqual(SafeStatus.objects.count(), 3)
        safe_status = SafeStatus.objects.last_for_address(
            safe_address
        )  # Processed execTransaction and setModuleGuard
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.nonce, 1)
        self.assertEqual(safe_status.module_guard, module_guard_address)

        safe_status = SafeStatus.objects.sorted_by_mined()[
            1
        ]  # Just processed execTransaction
        self.assertEqual(safe_status.nonce, 1)
        self.assertIsNone(safe_status.module_guard)

        # Check master copy did not change during the execution
        self.assertEqual(
            SafeStatus.objects.last_for_address(safe_address).master_copy,
            self.safe_contract.address,
        )

        self.assertEqual(
            MultisigTransaction.objects.order_by("-nonce")[0].safe_tx_hash,
            to_0x_hex_str(multisig_tx.safe_tx_hash),
        )
        expected_multisig_transactions = 1
        expected_multisig_confirmations = 1
        expected_internal_txs = 5
        expected_internal_txs_decoded = 3
        expected_safe_statuses = 3
        self.assertEqual(
            MultisigTransaction.objects.count(), expected_multisig_transactions
        )
        self.assertEqual(
            MultisigConfirmation.objects.count(), expected_multisig_confirmations
        )
        self.assertEqual(InternalTx.objects.count(), expected_internal_txs)
        self.assertEqual(
            InternalTxDecoded.objects.count(), expected_internal_txs_decoded
        )

        # Event processing should be idempotent, so no changes must be done if everything is processed again
        safe_l2_master_copy.tx_block_number = initial_block_number
        safe_l2_master_copy.save(update_fields=["tx_block_number"])
        blocks_processed = (
            self.safe_events_indexer.ethereum_client.current_block_number
            - initial_block_number
            + 1
        )
        self.assertEqual(
            self.safe_events_indexer.start(), (0, blocks_processed)
        )  # No new events are processed when reindexing
        InternalTxDecoded.objects.update(processed=False)
        SafeStatus.objects.all().delete()
        self.assertEqual(
            len(
                self.safe_tx_processor.process_decoded_transactions(
                    list(txs_decoded_queryset.all())
                )
            ),
            expected_internal_txs_decoded,
        )
        self.assertEqual(
            MultisigTransaction.objects.count(), expected_multisig_transactions
        )
        self.assertEqual(
            MultisigConfirmation.objects.count(), expected_multisig_confirmations
        )
        self.assertEqual(SafeStatus.objects.count(), expected_safe_statuses)
        self.assertEqual(InternalTx.objects.count(), expected_internal_txs)
        self.assertEqual(
            InternalTxDecoded.objects.count(), expected_internal_txs_decoded
        )


class TestSafeEventsIndexerV1_4_1(SafeEventsIndexerBaseAbstractTestBase):
    @property
    def safe_contract_version(self) -> str:
        return "1.4.1"

    @property
    def safe_contract(self):
        """
        :return: Last Safe Contract available
        """
        return self.safe_contract_V1_4_1

    def get_safe_contract(self, w3: Web3, address: ChecksumAddress):
        """
        :return: Last Safe Contract available
        """
        return get_safe_V1_4_1_contract(w3, address=address)


class TestSafeEventsIndexerV1_3_0(SafeEventsIndexerBaseAbstractTestBase):
    @property
    def safe_contract_version(self) -> str:
        return "1.3.0"

    @property
    def safe_contract(self):
        """
        :return: Last Safe Contract available
        """
        return self.safe_contract_V1_3_0

    def get_safe_contract(self, w3: Web3, address: ChecksumAddress):
        """
        :return: Last Safe Contract available
        """
        return get_safe_V1_3_0_contract(w3, address=address)


class TestSafeEventsIndexerSafeMembership(SafeTestCaseMixin, TestCase):
    def test_process_decoded_element_annotates_safe_membership(self):
        # On L2 the Safe is always the event emitter (`address`), so an incoming
        # `SafeReceived` must be annotated as incoming-only (to=safe, _from=sender).
        indexer = SafeEventsIndexer(
            self.ethereum_client, confirmations=0, blocks_to_reindex_again=0
        )
        safe_address = Account.create().address
        sender = Account.create().address
        block_hash = HexBytes("0x" + "ab" * 32)
        indexer.block_hashes_with_timestamp = {block_hash: timezone.now()}

        element = AttributeDict(
            {
                "event": "SafeReceived",
                "address": safe_address,
                "blockNumber": 1,
                "transactionHash": HexBytes("0x" + "cd" * 32),
                "logIndex": 0,
                "blockHash": block_hash,
                "args": AttributeDict({"sender": sender, "value": 1000}),
            }
        )

        internal_tx = indexer._process_decoded_element(element)[0]
        self.assertTrue(internal_tx.is_ether_transfer)
        self.assertTrue(internal_tx._to_is_a_safe)
        self.assertFalse(internal_tx._from_is_a_safe)


class TestSafeEventsIndexerApproveHashFromFakeSafe(SafeTestCaseMixin, TestCase):
    @staticmethod
    def _build_emit_log_code(topics: list[bytes], data: bytes) -> bytes:
        """
        :return: EVM code that emits one log with ``topics`` and ``data``
        """
        push32 = b"\x7f"
        mstore = b"\x52"
        padded_data = data + b"\x00" * (-len(data) % 32)
        code = b""
        for offset in range(0, len(padded_data), 32):
            code += push32 + padded_data[offset : offset + 32]
            code += push32 + offset.to_bytes(32, "big") + mstore
        for topic in reversed(topics):
            code += push32 + topic.rjust(32, b"\x00")
        code += push32 + len(data).to_bytes(32, "big")
        code += push32 + (0).to_bytes(32, "big")
        log_opcode = bytes([0xA0 + len(topics)])
        return code + log_opcode

    @mock.patch.object(QueueService, "send_events")
    def test_approve_hash_event_from_fake_safe_does_not_trust_transaction(
        self, send_events_mock: MagicMock
    ):
        """
        A contract that is not a Safe emits ``SafeSetup`` and then ``ApproveHash``
        with the hash of a proposal for a real Safe and one of its owners. The
        indexer stores the approval for the fake Safe, and the proposal stays
        untrusted
        """
        victim_owner = Account.create().address
        victim_safe_status = SafeLastStatusFactory(owners=[victim_owner])
        safe_tx_hash = to_0x_hex_str(fast_keccak_text(victim_owner))
        MultisigTransactionFactory(
            safe_tx_hash=safe_tx_hash,
            safe=victim_safe_status.address,
            trusted=False,
            ethereum_tx=None,
        )

        safe_events_indexer = SafeEventsIndexer(
            self.ethereum_client, confirmations=0, blocks_to_reindex_again=0
        )
        safe_events_indexer.start()
        attacker = self.ethereum_test_account
        safe_setup_data = eth_abi.encode(
            ["address[]", "uint256", "address", "address"],
            [[attacker.address], 1, NULL_ADDRESS, NULL_ADDRESS],
        )
        fake_safe_constructor = (
            self._build_emit_log_code(
                [
                    fast_keccak_text(
                        "SafeSetup(address,address[],uint256,address,address)"
                    ),
                    HexBytes(attacker.address),
                ],
                safe_setup_data,
            )
            + self._build_emit_log_code(
                [
                    fast_keccak_text("ApproveHash(bytes32,address)"),
                    HexBytes(safe_tx_hash),
                    HexBytes(victim_owner),
                ],
                b"",
            )
            + b"\x00"  # STOP
        )
        tx_hash = self.send_tx({"data": fake_safe_constructor}, attacker)
        tx_receipt = self.wait_for_receipt(tx_hash)
        fake_safe_address = tx_receipt["contractAddress"]

        block_number = tx_receipt["blockNumber"]
        safe_events_indexer.process_elements(
            safe_events_indexer.find_relevant_elements(
                set(), block_number, block_number
            )
        )
        with self.captureOnCommitCallbacks(execute=True):
            SafeTxProcessor(
                self.ethereum_client, None, None
            ).process_decoded_transactions(
                list(InternalTxDecoded.objects.pending_for_safes())
            )

        approve_hash_confirmation = MultisigConfirmation.objects.get(
            multisig_transaction_hash=safe_tx_hash
        )
        self.assertEqual(approve_hash_confirmation.owner, victim_owner)
        self.assertEqual(approve_hash_confirmation.safe_address, fake_safe_address)
        self.assertIsNone(approve_hash_confirmation.multisig_transaction_id)
        self.assertFalse(
            MultisigTransaction.objects.get(safe_tx_hash=safe_tx_hash).trusted
        )
        sent_event_types = get_sent_event_types(send_events_mock)
        self.assertNotIn(
            TransactionServiceEventType.PENDING_MULTISIG_TRANSACTION.name,
            sent_event_types,
        )
