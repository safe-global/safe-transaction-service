# SPDX-License-Identifier: FSL-1.1-MIT
import copy
import itertools
import logging
from datetime import timedelta
from unittest import mock
from unittest.mock import MagicMock

from django.test import TestCase
from django.utils import timezone

from eth_account import Account
from eth_utils import keccak
from hexbytes import HexBytes
from safe_eth.eth import EthereumNetwork
from safe_eth.eth.constants import NULL_ADDRESS
from safe_eth.eth.ethereum_client import TracingManager
from safe_eth.eth.utils import fast_keccak_text, fast_to_checksum_address
from safe_eth.safe import SafeTx
from safe_eth.safe.safe_signature import SafeSignatureType
from safe_eth.safe.tests.safe_test_case import SafeTestCaseMixin
from safe_eth.util.util import to_0x_hex_str

from safe_transaction_service.events.services.queue_service import QueueService
from safe_transaction_service.safe_messages.models import SafeMessageConfirmation
from safe_transaction_service.safe_messages.tests.factories import (
    SafeMessageConfirmationFactory,
    SafeMessageFactory,
)

from ..indexers.tx_processor import (
    CannotFindPreviousTrace,
    ModuleCannotBeDisabled,
    OwnerCannotBeRemoved,
    SafeTxProcessor,
    SafeTxProcessorProvider,
)
from ..models import (
    InternalTxDecoded,
    ModuleTransaction,
    MultisigConfirmation,
    MultisigTransaction,
    SafeContract,
    SafeContractDelegate,
    SafeLastStatus,
    SafeRelevantTransaction,
    SafeStatus,
    TransactionServiceEventType,
)
from ..services.event_service import build_event_payload
from .factories import (
    EthereumTxFactory,
    InternalTxDecodedFactory,
    MultisigConfirmationFactory,
    MultisigTransactionFactory,
    SafeContractDelegateFactory,
    SafeContractFactory,
    SafeLastStatusFactory,
    SafeMasterCopyFactory,
)
from .mocks.traces import call_trace, module_traces, testnet_traces
from .utils import get_sent_event_types

logger = logging.getLogger(__name__)


class TestSafeTxProcessor(SafeTestCaseMixin, TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tx_processor: SafeTxProcessor = SafeTxProcessorProvider()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        SafeTxProcessorProvider.del_singleton()

    def test_tx_processor_with_factory(self):
        tx_processor = self.tx_processor
        owner = Account.create().address
        safe_address = Account.create().address
        fallback_handler = Account.create().address
        master_copy = Account.create().address
        threshold = 1
        self.assertEqual(SafeRelevantTransaction.objects.count(), 0)
        tx_processor.process_decoded_transactions(
            [
                InternalTxDecodedFactory(
                    function_name="setup",
                    owner=owner,
                    threshold=threshold,
                    fallback_handler=fallback_handler,
                    internal_tx__to=master_copy,
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                )
            ]
        )
        self.assertEqual(SafeRelevantTransaction.objects.count(), 0)
        self.assertTrue(SafeContract.objects.get(address=safe_address))
        safe_status = SafeStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status.enabled_modules, [])
        self.assertEqual(safe_status.fallback_handler, fallback_handler)
        self.assertEqual(safe_status.master_copy, master_copy)
        self.assertEqual(safe_status.owners, [owner])
        self.assertEqual(safe_status.threshold, threshold)

        # execTransaction should be calling addOwnerWithThreshold, so we process it together
        threshold = 2
        new_owner = Account.create().address
        tx_processor.process_decoded_transactions(
            [
                InternalTxDecodedFactory(
                    function_name="execTransaction",
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
                InternalTxDecodedFactory(
                    function_name="addOwnerWithThreshold",
                    owner=new_owner,
                    threshold=threshold,
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
            ]
        )
        self.assertEqual(SafeRelevantTransaction.objects.count(), 1)

        self.assertEqual(SafeStatus.objects.count(), 3)
        safe_status = SafeStatus.objects.last_for_address(safe_address)
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.owners, [new_owner, owner])
        self.assertEqual(safe_status.nonce, 1)
        self.assertEqual(safe_status.threshold, threshold)

        safe_contract_delegate = SafeContractDelegateFactory(
            delegator=owner, safe_contract_id=safe_address
        )
        self.assertEqual(
            SafeContractDelegate.objects.get_delegates_for_safe_and_owners(
                safe_address, [owner]
            ),
            {safe_contract_delegate.delegate},
        )

        another_owner = Account.create().address
        tx_processor.process_decoded_transactions(
            [
                InternalTxDecodedFactory(
                    function_name="execTransaction",
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
                InternalTxDecodedFactory(
                    function_name="swapOwner",
                    old_owner=owner,
                    owner=another_owner,
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
            ]
        )
        self.assertEqual(SafeRelevantTransaction.objects.count(), 2)
        self.assertEqual(SafeStatus.objects.count(), 5)
        safe_status = SafeStatus.objects.last_for_address(safe_address)
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.owners, [new_owner, another_owner])
        self.assertEqual(
            SafeContractDelegate.objects.get_delegates_for_safe_and_owners(
                safe_address, [owner]
            ),
            set(),
        )
        self.assertEqual(safe_status.nonce, 2)
        self.assertEqual(safe_status.threshold, threshold)

        threshold = 1
        # Check deleting the owner did delete this pending confirmation for both signature and transaction
        # It will insert a transaction we will remove after we check the confirmation was deleted
        unused_multisig_confirmation = MultisigConfirmationFactory(
            owner=another_owner,
            multisig_transaction__ethereum_tx=None,
            multisig_transaction__nonce=safe_status.nonce + 1,
            multisig_transaction__safe=safe_address,
        )
        # This won't be deleted: message belongs to a different Safe, deletion is scoped to safe_address
        safe_message = SafeMessageFactory(safe=self.deploy_test_safe().address)
        unused_message_confirmation = SafeMessageConfirmationFactory(
            owner=another_owner, safe_message=safe_message
        )
        # This won't be deleted either
        unused_message_confirmation_2 = SafeMessageConfirmationFactory(
            safe_message=unused_message_confirmation.safe_message
        )
        self.assertEqual(SafeMessageConfirmation.objects.count(), 2)
        number_confirmations = MultisigConfirmation.objects.count()
        safe_contract_delegate_another_owner = SafeContractDelegateFactory(
            delegator=another_owner, safe_contract_id=safe_address
        )
        self.assertEqual(
            SafeContractDelegate.objects.get_delegates_for_safe_and_owners(
                safe_address, [another_owner]
            ),
            {safe_contract_delegate_another_owner.delegate},
        )
        tx_processor.process_decoded_transactions(
            [
                InternalTxDecodedFactory(
                    function_name="execTransaction",
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
                InternalTxDecodedFactory(
                    function_name="removeOwner",
                    old_owner=another_owner,
                    threshold=threshold,
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
            ]
        )
        self.assertEqual(SafeRelevantTransaction.objects.count(), 3)
        # At least 1 confirmation is always added by `execTransaction` and 1 should be removed
        self.assertEqual(
            MultisigConfirmation.objects.count(), number_confirmations + 1 - 1
        )
        unused_multisig_confirmation.multisig_transaction.delete()  # Remove this transaction inserted manually
        # Both confirmations remain: deletion is scoped to safe_address, but this message belongs to a different Safe
        self.assertEqual(SafeMessageConfirmation.objects.count(), 2)
        self.assertTrue(
            SafeMessageConfirmation.objects.filter(
                owner=unused_message_confirmation_2.owner
            ).exists()
        )
        self.assertEqual(SafeStatus.objects.count(), 7)
        safe_status = SafeStatus.objects.last_for_address(safe_address)
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.owners, [new_owner])
        self.assertEqual(
            SafeContractDelegate.objects.get_delegates_for_safe_and_owners(
                safe_address, [another_owner]
            ),
            set(),
        )
        self.assertEqual(safe_status.nonce, 3)
        self.assertEqual(safe_status.threshold, threshold)

        fallback_handler = Account.create().address
        tx_processor.process_decoded_transactions(
            [
                InternalTxDecodedFactory(
                    function_name="execTransaction",
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
                InternalTxDecodedFactory(
                    function_name="setFallbackHandler",
                    fallback_handler=fallback_handler,
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
            ]
        )
        self.assertEqual(SafeRelevantTransaction.objects.count(), 4)
        self.assertEqual(SafeStatus.objects.count(), 9)
        safe_status = SafeStatus.objects.last_for_address(safe_address)
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.fallback_handler, fallback_handler)
        self.assertEqual(safe_status.nonce, 4)

        master_copy = Account.create().address
        tx_processor.process_decoded_transactions(
            [
                InternalTxDecodedFactory(
                    function_name="execTransaction",
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
                InternalTxDecodedFactory(
                    function_name="changeMasterCopy",
                    master_copy=master_copy,
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
            ]
        )
        self.assertEqual(SafeRelevantTransaction.objects.count(), 5)
        safe_status = SafeStatus.objects.last_for_address(safe_address)
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.master_copy, master_copy)
        self.assertEqual(safe_status.nonce, 5)
        self.assertEqual(safe_status.enabled_modules, [])

        module = Account.create().address
        tx_processor.process_decoded_transactions(
            [
                InternalTxDecodedFactory(
                    function_name="execTransaction",
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
                InternalTxDecodedFactory(
                    function_name="enableModule",
                    module=module,
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
            ]
        )
        self.assertEqual(SafeRelevantTransaction.objects.count(), 6)
        safe_status = SafeStatus.objects.last_for_address(safe_address)
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.enabled_modules, [module])
        self.assertEqual(safe_status.nonce, 6)

        tx_processor.process_decoded_transactions(
            [
                InternalTxDecodedFactory(
                    function_name="execTransaction",
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
                InternalTxDecodedFactory(
                    function_name="disableModule",
                    module=module,
                    internal_tx___from=safe_address,
                    internal_tx__value=0,
                ),
            ]
        )
        self.assertEqual(SafeRelevantTransaction.objects.count(), 7)
        safe_status = SafeStatus.objects.last_for_address(safe_address)
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.enabled_modules, [])
        self.assertEqual(safe_status.nonce, 7)

        with mock.patch.object(
            TracingManager,
            "trace_transaction",
            autospec=True,
            return_value=testnet_traces,
        ):
            # call_trace has [] as a trace address and module txs need to get the grandfather tx, so [0,0] must
            # be used
            tx_processor.process_decoded_transactions(
                [
                    InternalTxDecodedFactory(
                        function_name="execTransactionFromModule",
                        internal_tx___from=safe_address,
                        internal_tx__trace_address="0,0",
                        internal_tx__value=0,
                    )
                ]
            )
        self.assertEqual(SafeRelevantTransaction.objects.count(), 8)
        safe_status = SafeStatus.objects.last_for_address(safe_address)
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.nonce, 7)  # Nonce not incrementing
        self.assertEqual(ModuleTransaction.objects.count(), 1)

        self.assertEqual(MultisigTransaction.objects.count(), 7)
        self.assertEqual(
            MultisigTransaction.objects.count(),
            InternalTxDecoded.objects.filter(function_name="execTransaction").count(),
        )
        for multisig_transaction in MultisigTransaction.objects.all():
            self.assertTrue(multisig_transaction.trusted)

        # Test ApproveHash. For that we need the `previous_trace` to get the owner
        hash_to_approve = to_0x_hex_str(keccak(text="HariSeldon"))
        owner_approving = Account.create().address
        approve_hash_decoded_tx = InternalTxDecodedFactory(
            function_name="approveHash",
            hash_to_approve=hash_to_approve,
            internal_tx___from=safe_address,
            internal_tx__trace_address="0,1,0",
            internal_tx__value=0,
        )
        approve_hash_previous_call_trace = dict(call_trace)
        approve_hash_previous_call_trace["action"]["from"] = owner_approving
        approve_hash_previous_call_trace["traceAddress"] = [0, 1]
        # Not needed
        # approve_hash_call_trace['transactionHash'] = approve_hash_decoded_tx.internal_tx.ethereum_tx_id
        with mock.patch.object(
            TracingManager,
            "trace_transaction",
            autospec=True,
            return_value=[approve_hash_previous_call_trace],
        ):
            tx_processor.process_decoded_transactions(
                [
                    InternalTxDecodedFactory(
                        function_name="execTransaction",
                        internal_tx___from=safe_address,
                        internal_tx__value=0,
                    ),
                    approve_hash_decoded_tx,
                ]
            )
        self.assertEqual(SafeRelevantTransaction.objects.count(), 9)
        safe_status = SafeStatus.objects.last_for_address(safe_address)
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_status, SafeStatus.from_status_instance(safe_last_status))
        self.assertEqual(safe_status.nonce, 8)
        multisig_confirmation = MultisigConfirmation.objects.get(
            multisig_transaction_hash=hash_to_approve
        )
        self.assertEqual(
            multisig_confirmation.signature_type,
            SafeSignatureType.APPROVED_HASH.value,
        )

    def test_process_decoded_txs_failed_remove_owner_does_not_corrupt_batch_cache(self):
        tx_processor = self.tx_processor
        owner = Account.create().address
        not_an_owner = Account.create().address
        new_owner = Account.create().address
        safe_last_status = SafeLastStatusFactory(owners=[owner], threshold=1, nonce=0)
        safe_address = safe_last_status.address

        # This tx succeeds and puts the Safe status in the batch cache.
        change_threshold_tx = InternalTxDecodedFactory(
            function_name="changeThreshold",
            threshold=1,
            internal_tx___from=safe_address,
            internal_tx__value=0,
        )
        # `not_an_owner` is not an owner, so this fails with `OwnerCannotBeRemoved`
        # and its threshold must not reach the cached Safe status.
        failing_remove_owner_tx = InternalTxDecodedFactory(
            function_name="removeOwner",
            old_owner=not_an_owner,
            threshold=99,
            internal_tx___from=safe_address,
            internal_tx__value=0,
        )
        # `threshold=0` means the event has no threshold, so it falls back to the
        # cached Safe status threshold.
        add_owner_tx = InternalTxDecodedFactory(
            function_name="addOwnerWithThreshold",
            owner=new_owner,
            threshold=0,
            internal_tx___from=safe_address,
            internal_tx__value=0,
        )

        with self.assertLogs(
            "safe_transaction_service.history.indexers.tx_processor", level="ERROR"
        ) as cm:
            results = tx_processor.process_decoded_transactions(
                [change_threshold_tx, failing_remove_owner_tx, add_owner_tx]
            )
            self.assertTrue(
                any(OwnerCannotBeRemoved.__name__ in line for line in cm.output)
            )
        self.assertEqual(results, [True, False, True])

        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_last_status.threshold, 1)
        self.assertEqual(safe_last_status.owners, [new_owner, owner])

    @mock.patch.object(QueueService, "send_events")
    def test_tx_processor_approve_hash_sends_event(self, send_events_mock: MagicMock):
        tx_processor = self.tx_processor
        safe_address = Account.create().address
        owner = Account.create().address
        hash_to_approve = to_0x_hex_str(fast_keccak_text("hash-to-approve"))
        SafeLastStatusFactory(address=safe_address)

        with self.captureOnCommitCallbacks(execute=True):
            tx_processor.process_decoded_transactions(
                [
                    InternalTxDecodedFactory(
                        function_name="approveHash",
                        arguments={
                            "hashToApprove": hash_to_approve,
                            "owner": owner,
                        },
                        internal_tx___from=safe_address,
                        internal_tx__value=0,
                    )
                ]
            )

        multisig_confirmation = MultisigConfirmation.objects.get(
            multisig_transaction_hash=hash_to_approve, owner=owner
        )
        # The transaction is not in this service, so the Safe comes from the indexed contract
        self.assertIsNone(multisig_confirmation.multisig_transaction_id)
        send_events_mock.assert_called_once_with(
            [
                {
                    "timestamp": int(multisig_confirmation.created.timestamp()),
                    "address": safe_address,
                    "type": TransactionServiceEventType.NEW_CONFIRMATION.name,
                    "owner": owner,
                    "safeTxHash": hash_to_approve,
                    "signatureType": SafeSignatureType.APPROVED_HASH.name,
                    "chainId": str(EthereumNetwork.GANACHE.value),
                }
            ]
        )
        self.assertEqual(multisig_confirmation.safe_address, safe_address)

    def _process_approve_hash(
        self,
        safe_address: str,
        owner: str,
        hash_to_approve: str,
        is_indexed_from_traces: bool,
    ) -> None:
        """
        Process an ``approveHash`` called by ``owner`` on ``safe_address``.

        It is built like the L1 trace indexer (owner taken from the previous trace) or
        like the L2 event indexer (owner in the event arguments)
        """
        if is_indexed_from_traces:
            approve_hash_decoded_tx = InternalTxDecodedFactory(
                function_name="approveHash",
                hash_to_approve=hash_to_approve,
                internal_tx___from=safe_address,
                internal_tx__trace_address="0,1,0",
                internal_tx__value=0,
            )
            previous_call_trace = copy.deepcopy(call_trace)
            previous_call_trace["action"]["from"] = owner
            previous_call_trace["traceAddress"] = [0, 1]
            with mock.patch.object(
                TracingManager,
                "trace_transaction",
                autospec=True,
                return_value=[previous_call_trace],
            ):
                self.tx_processor.process_decoded_transactions(
                    [approve_hash_decoded_tx]
                )
        else:
            self.tx_processor.process_decoded_transactions(
                [
                    InternalTxDecodedFactory(
                        function_name="approveHash",
                        arguments={"hashToApprove": hash_to_approve, "owner": owner},
                        internal_tx___from=safe_address,
                        internal_tx__value=0,
                    )
                ]
            )

    def _propose_and_approve_hash(
        self,
        tx_safe_address: str,
        approving_safe_address: str,
        owner: str,
        is_indexed_from_traces: bool,
        is_proposed_first: bool,
    ) -> MultisigTransaction:
        """
        Store an untrusted proposal and process an ``approveHash`` of its hash.

        The proposal is for ``tx_safe_address``, and the ``approveHash`` is called by
        ``owner`` on ``approving_safe_address``. Both are done in the given order

        :return: The proposal, read again from the database
        """
        safe_tx_hash = to_0x_hex_str(fast_keccak_text(approving_safe_address + owner))

        def propose():
            MultisigTransactionFactory(
                safe_tx_hash=safe_tx_hash,
                safe=tx_safe_address,
                trusted=False,
                ethereum_tx=None,
            )

        def approve_hash():
            self._process_approve_hash(
                approving_safe_address, owner, safe_tx_hash, is_indexed_from_traces
            )

        steps = (
            [propose, approve_hash] if is_proposed_first else [approve_hash, propose]
        )
        with self.captureOnCommitCallbacks(execute=True):
            for step in steps:
                step()
        return MultisigTransaction.objects.get(safe_tx_hash=safe_tx_hash)

    @mock.patch.object(QueueService, "send_events")
    def test_approve_hash_on_another_safe_does_not_trust_transaction(
        self, send_events_mock: MagicMock
    ):
        """
        ``approveHash`` called on Safe A for a proposal of Safe B is not bound to it.

        This holds whatever arrives first and even if the approving owner is an owner
        of B. The proposal stays untrusted and no PENDING_MULTISIG_TRANSACTION is sent
        """
        for is_indexed_from_traces, is_proposed_first in itertools.product(
            (True, False), repeat=2
        ):
            with self.subTest(
                is_indexed_from_traces=is_indexed_from_traces,
                is_proposed_first=is_proposed_first,
            ):
                send_events_mock.reset_mock()
                # An L2 event can carry any owner, so use an owner of the victim Safe
                victim_owner = Account.create().address
                victim_safe_status = SafeLastStatusFactory(owners=[victim_owner])
                attacker_safe_status = SafeLastStatusFactory(owners=[victim_owner])

                multisig_tx = self._propose_and_approve_hash(
                    victim_safe_status.address,
                    attacker_safe_status.address,
                    victim_owner,
                    is_indexed_from_traces,
                    is_proposed_first,
                )

                self.assertFalse(multisig_tx.trusted)
                self.assertFalse(multisig_tx.confirmations.exists())
                attacker_confirmation = MultisigConfirmation.objects.get(
                    multisig_transaction_hash=multisig_tx.safe_tx_hash
                )
                self.assertIsNone(attacker_confirmation.multisig_transaction_id)
                self.assertEqual(
                    attacker_confirmation.safe_address, attacker_safe_status.address
                )
                sent_event_types = get_sent_event_types(send_events_mock)
                self.assertNotIn(
                    TransactionServiceEventType.PENDING_MULTISIG_TRANSACTION.name,
                    sent_event_types,
                )

    @mock.patch.object(QueueService, "send_events")
    def test_approve_hash_on_transaction_safe_trusts_transaction(
        self, send_events_mock: MagicMock
    ):
        """
        ``approveHash`` called on Safe B for a proposal of B is bound to it.

        The untrusted proposal becomes trusted and is published, whatever arrives first
        """
        for is_indexed_from_traces, is_proposed_first in itertools.product(
            (True, False), repeat=2
        ):
            with self.subTest(
                is_indexed_from_traces=is_indexed_from_traces,
                is_proposed_first=is_proposed_first,
            ):
                send_events_mock.reset_mock()
                owner = Account.create().address
                safe_status = SafeLastStatusFactory(owners=[owner])

                multisig_tx = self._propose_and_approve_hash(
                    safe_status.address,
                    safe_status.address,
                    owner,
                    is_indexed_from_traces,
                    is_proposed_first,
                )

                self.assertTrue(multisig_tx.trusted)
                self.assertEqual(
                    list(multisig_tx.confirmations.values_list("owner", flat=True)),
                    [owner],
                )
                sent_event_types = get_sent_event_types(send_events_mock)
                # Not an exact count: `MultisigTransactionFactory` saves twice, and
                # the second save publishes the trusted transaction again
                self.assertIn(
                    TransactionServiceEventType.PENDING_MULTISIG_TRANSACTION.name,
                    sent_event_types,
                )

    def test_approve_hash_replaces_confirmation_made_on_another_safe(self):
        """
        A confirmation made on another Safe does not block the owner's ``approveHash``.

        The confirmation is of the same owner, for the same hash, and the
        ``approveHash`` is on the transaction's Safe
        """
        owner = Account.create().address
        safe_status = SafeLastStatusFactory(owners=[owner])
        other_safe_status = SafeLastStatusFactory(owners=[owner])
        multisig_tx = MultisigTransactionFactory(
            safe=safe_status.address, trusted=False, ethereum_tx=None
        )
        safe_tx_hash = to_0x_hex_str(HexBytes(multisig_tx.safe_tx_hash))
        self._process_approve_hash(
            other_safe_status.address, owner, safe_tx_hash, False
        )
        self.assertFalse(multisig_tx.confirmations.exists())

        self._process_approve_hash(safe_status.address, owner, safe_tx_hash, False)

        multisig_confirmation = MultisigConfirmation.objects.get(
            multisig_transaction_hash=safe_tx_hash, owner=owner
        )
        self.assertEqual(multisig_confirmation.safe_address, safe_status.address)
        self.assertEqual(multisig_confirmation.multisig_transaction_id, safe_tx_hash)
        multisig_tx.refresh_from_db()
        self.assertTrue(multisig_tx.trusted)

    def test_approve_hash_links_ethereum_tx_only_for_transaction_safe(self):
        """
        ``approveHash`` links its ethereum tx to an existing confirmation of the owner.

        It does it only when it is made on the transaction's Safe
        """
        owner = Account.create().address
        safe_status = SafeLastStatusFactory(owners=[owner])
        other_safe_status = SafeLastStatusFactory(owners=[owner])
        multisig_tx = MultisigTransactionFactory(
            safe=safe_status.address, ethereum_tx=None
        )
        safe_tx_hash = to_0x_hex_str(HexBytes(multisig_tx.safe_tx_hash))
        [(multisig_confirmation, _)] = (
            MultisigConfirmation.objects.get_or_create_for_transaction(
                multisig_tx,
                {
                    owner: {
                        "signature": HexBytes("0x" + "01" * 65),
                        "signature_type": SafeSignatureType.EOA.value,
                    }
                },
            )
        )

        self._process_approve_hash(
            other_safe_status.address, owner, safe_tx_hash, False
        )
        multisig_confirmation.refresh_from_db()
        self.assertIsNone(multisig_confirmation.ethereum_tx_id)

        self._process_approve_hash(safe_status.address, owner, safe_tx_hash, False)
        multisig_confirmation.refresh_from_db()
        self.assertIsNotNone(multisig_confirmation.ethereum_tx_id)

    def test_exec_transaction_replaces_confirmation_made_on_another_safe(self):
        """
        A signer's confirmation made on another Safe for the executed hash is replaced.

        The confirmation of the execution signature replaces it
        """
        exec_decoded_tx = InternalTxDecodedFactory(
            function_name="execTransaction", internal_tx__value=0
        )
        exec_arguments = exec_decoded_tx.arguments
        # The default `execTransaction` signature is an approved hash of this owner
        signer = fast_to_checksum_address("0x2d8d6cafa6b8b7eed96c3711734d24df40c121e7")
        safe_status = SafeLastStatusFactory(
            address=exec_decoded_tx.internal_tx._from, owners=[signer], nonce=0
        )
        safe_tx_hash = to_0x_hex_str(
            SafeTx(
                None,
                safe_status.address,
                exec_arguments["to"],
                exec_arguments["value"],
                exec_arguments["data"],
                exec_arguments["operation"],
                exec_arguments["safeTxGas"],
                exec_arguments["baseGas"],
                exec_arguments["gasPrice"],
                exec_arguments["gasToken"],
                exec_arguments["refundReceiver"],
                safe_nonce=0,
                safe_version=self.tx_processor.get_safe_version_from_master_copy(
                    safe_status.master_copy
                )
                or "1.3.0",
                chain_id=self.ethereum_client.get_chain_id(),
            ).safe_tx_hash
        )
        other_safe_address = Account.create().address
        SafeLastStatusFactory(address=other_safe_address, owners=[signer])
        self._process_approve_hash(other_safe_address, signer, safe_tx_hash, False)

        self.tx_processor.process_decoded_transactions([exec_decoded_tx])

        multisig_confirmation = MultisigConfirmation.objects.get(
            multisig_transaction_hash=safe_tx_hash, owner=signer
        )
        self.assertEqual(multisig_confirmation.multisig_transaction_id, safe_tx_hash)
        self.assertEqual(multisig_confirmation.safe_address, safe_status.address)
        self.assertIsNone(multisig_confirmation.ethereum_tx_id)

    @mock.patch.object(QueueService, "send_events")
    def test_tx_processor_setup_sends_safe_created_event(
        self, send_events_mock: MagicMock
    ):
        safe_address = Account.create().address
        internal_tx_decoded = InternalTxDecodedFactory(
            function_name="setup",
            internal_tx___from=safe_address,
            internal_tx__value=0,
        )
        ethereum_tx = internal_tx_decoded.internal_tx.ethereum_tx

        # Indexers insert the Safe before `setup` is processed, with no event
        with self.captureOnCommitCallbacks(execute=True):
            SafeContract.objects.bulk_create(
                [SafeContract(address=safe_address, ethereum_tx=ethereum_tx)],
                ignore_conflicts=True,
            )
        send_events_mock.assert_not_called()

        with self.captureOnCommitCallbacks(execute=True):
            self.tx_processor.process_decoded_transactions([internal_tx_decoded])

        send_events_mock.assert_called_once_with(
            [
                {
                    "address": safe_address,
                    "type": TransactionServiceEventType.SAFE_CREATED.name,
                    "txHash": to_0x_hex_str(HexBytes(ethereum_tx.tx_hash)),
                    "blockNumber": ethereum_tx.block_id,
                    "chainId": str(EthereumNetwork.GANACHE.value),
                }
            ]
        )

    @mock.patch.object(QueueService, "send_events")
    def test_tx_processor_setup_reprocessed_sends_no_safe_created_event(
        self, send_events_mock: MagicMock
    ):
        safe_address = Account.create().address
        internal_tx_decoded = InternalTxDecodedFactory(
            function_name="setup",
            internal_tx___from=safe_address,
            internal_tx__value=0,
        )
        SafeContractFactory(
            address=safe_address,
            ethereum_tx=internal_tx_decoded.internal_tx.ethereum_tx,
        )
        # Safe stored long ago, its `setup` is processed again
        SafeContract.objects.filter(address=safe_address).update(
            created=timezone.now() - timedelta(days=1)
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.tx_processor.process_decoded_transactions([internal_tx_decoded])

        send_events_mock.assert_not_called()

    @mock.patch.object(QueueService, "send_events")
    def test_tx_processor_approve_hash_existing_confirmation_sends_no_event(
        self, send_events_mock: MagicMock
    ):
        # An owner that signed off-chain already got a `NEW_CONFIRMATION`, approving the
        # same hash on-chain must not send a second one
        tx_processor = self.tx_processor
        safe_address = Account.create().address
        multisig_transaction = MultisigTransactionFactory(safe=safe_address)
        confirmation = MultisigConfirmationFactory(
            multisig_transaction=multisig_transaction,
            multisig_transaction_hash=multisig_transaction.safe_tx_hash,
            ethereum_tx=None,
            signature_type=SafeSignatureType.EOA.value,
        )
        SafeLastStatusFactory(address=safe_address)
        send_events_mock.reset_mock()

        with self.captureOnCommitCallbacks(execute=True):
            tx_processor.process_decoded_transactions(
                [
                    InternalTxDecodedFactory(
                        function_name="approveHash",
                        arguments={
                            "hashToApprove": multisig_transaction.safe_tx_hash,
                            "owner": confirmation.owner,
                        },
                        internal_tx___from=safe_address,
                        internal_tx__value=0,
                    )
                ]
            )

        send_events_mock.assert_not_called()
        self.assertEqual(
            MultisigConfirmation.objects.filter(
                multisig_transaction_hash=multisig_transaction.safe_tx_hash
            ).count(),
            1,
        )

    @mock.patch.object(QueueService, "send_events")
    def test_tx_processor_exec_transaction_sends_event(
        self, send_events_mock: MagicMock
    ):
        safe_last_status = SafeLastStatusFactory(nonce=0)
        exec_transaction_decoded = InternalTxDecodedFactory(
            function_name="execTransaction",
            internal_tx___from=safe_last_status.address,
            internal_tx__value=0,
        )

        # Load the decoded tx the same way the indexer does
        pending_exec_transaction_decoded = (
            InternalTxDecoded.objects.pending_for_safes().get(
                pk=exec_transaction_decoded.pk
            )
        )

        def build_event_payload_without_queries(sender, instance, **kwargs):
            if sender is not MultisigTransaction:
                return build_event_payload(sender, instance, **kwargs)
            with self.assertNumQueries(0):
                return build_event_payload(sender, instance, **kwargs)

        with (
            mock.patch(
                "safe_transaction_service.history.signals.build_event_payload",
                side_effect=build_event_payload_without_queries,
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.tx_processor.process_decoded_transactions(
                [pending_exec_transaction_decoded]
            )

        payloads = [
            payload
            for call in send_events_mock.call_args_list
            for payload in call.args[0]
        ]
        self.assertEqual(
            [payload["type"] for payload in payloads],
            [
                TransactionServiceEventType.EXECUTED_MULTISIG_TRANSACTION.name,
                TransactionServiceEventType.NEW_CONFIRMATION.name,
            ],
        )
        self.assertEqual(
            payloads[0]["executor"],
            exec_transaction_decoded.internal_tx.ethereum_tx._from,
        )

    def test_tx_processor_get_execution_result(self):
        tx_processor = self.tx_processor
        other_hash = to_0x_hex_str(fast_keccak_text("hola"))

        # ExecutionFailure v1.4.1 — indexed txHash in topics[1], payment=0 in data
        logs = [
            {
                "topics": [
                    "0x23428b18acfb3ea64b08dc0c1d296ea9c09702c09083ca5272e64d115b687d23",
                    "0xd6dfcc85421ca06ca8501b3f3e843b6db54a291d4545377a0db34f79cb02e58c",
                ],
                "data": "0x0000000000000000000000000000000000000000000000000000000000000000",
            }
        ]
        ethereum_tx = EthereumTxFactory(logs=logs)
        self.assertEqual(
            tx_processor.get_execution_result(
                ethereum_tx,
                "0xd6dfcc85421ca06ca8501b3f3e843b6db54a291d4545377a0db34f79cb02e58c",
            ),
            (True, 0),
        )
        self.assertEqual(
            tx_processor.get_execution_result(ethereum_tx, other_hash), (False, None)
        )

        # ExecutionFailure v1.3.0 — unindexed txHash, payment in data
        logs = [
            {
                "topics": [
                    "0x23428b18acfb3ea64b08dc0c1d296ea9c09702c09083ca5272e64d115b687d23",
                ],
                "data": "0xb3418ba0a5d1af8a5e17b410e54f709e89ed6f45362ef772c12f70529c538ae7"
                "0000000000000000000000000000000000000000000000000000023f62a7b29c",
            }
        ]
        ethereum_tx = EthereumTxFactory(logs=logs)
        self.assertEqual(
            tx_processor.get_execution_result(
                ethereum_tx,
                "0xb3418ba0a5d1af8a5e17b410e54f709e89ed6f45362ef772c12f70529c538ae7",
            ),
            (True, 2471261352604),
        )
        self.assertEqual(
            tx_processor.get_execution_result(ethereum_tx, other_hash), (False, None)
        )

        # ExecutionSuccess v1.3.0 — unindexed txHash, payment=0 in data
        logs = [
            {
                "topics": [
                    "0x442e715f626346e8c54381002da614f62bee8d27386535b2521ec8540898556e",
                ],
                "data": "0x71a7bab18403a05d3ab369b3206ceaca9b4ab3e29d0b804ed7d05c6403a53df8"
                "0000000000000000000000000000000000000000000000000000000000000000",
            }
        ]
        ethereum_tx = EthereumTxFactory(logs=logs)
        self.assertEqual(
            tx_processor.get_execution_result(
                ethereum_tx,
                "0x71a7bab18403a05d3ab369b3206ceaca9b4ab3e29d0b804ed7d05c6403a53df8",
            ),
            (False, 0),
        )
        self.assertEqual(
            tx_processor.get_execution_result(ethereum_tx, other_hash), (False, None)
        )

        # ExecutionSuccess v1.4.1 — indexed txHash in topics[1], payment in data
        logs = [
            {
                "topics": [
                    "0x442e715f626346e8c54381002da614f62bee8d27386535b2521ec8540898556e",
                    "0xa3324f8210e3d1772329133a15ad3bb31b848c8ca2498e36a787982a685d2484",
                ],
                "data": "0x0000000000000000000000000000000000000000000000000000038fc9cbcc74",
            }
        ]
        ethereum_tx = EthereumTxFactory(logs=logs)
        self.assertEqual(
            tx_processor.get_execution_result(
                ethereum_tx,
                "0xa3324f8210e3d1772329133a15ad3bb31b848c8ca2498e36a787982a685d2484",
            ),
            (False, 3916100783220),
        )
        self.assertEqual(
            tx_processor.get_execution_result(ethereum_tx, other_hash), (False, None)
        )

        # No matching log → default
        ethereum_tx = EthereumTxFactory(logs=[])
        self.assertEqual(
            tx_processor.get_execution_result(
                ethereum_tx,
                "0xa3324f8210e3d1772329133a15ad3bb31b848c8ca2498e36a787982a685d2484",
            ),
            (False, None),
        )

    def test_tx_is_version_breaking_signatures(self):
        tx_processor = self.tx_processor
        self.assertTrue(tx_processor.is_version_breaking_signatures("0.0.1", "1.1.1"))
        self.assertTrue(tx_processor.is_version_breaking_signatures("0.0.1", "1.3.0"))
        self.assertTrue(tx_processor.is_version_breaking_signatures("0.0.1", "1.4.0"))
        self.assertTrue(tx_processor.is_version_breaking_signatures("1.0.0", "1.3.0"))
        self.assertTrue(tx_processor.is_version_breaking_signatures("1.1.1", "1.3.0"))
        self.assertTrue(tx_processor.is_version_breaking_signatures("1.2.0", "1.3.0"))
        self.assertTrue(tx_processor.is_version_breaking_signatures("1.2.1", "1.4.0"))
        self.assertFalse(tx_processor.is_version_breaking_signatures("1.0.0", "1.2.2"))
        self.assertFalse(tx_processor.is_version_breaking_signatures("1.1.0", "1.2.0"))
        self.assertFalse(tx_processor.is_version_breaking_signatures("0.0.1", "0.9.0"))

        # Reversed
        self.assertTrue(tx_processor.is_version_breaking_signatures("1.1.1", "0.0.1"))
        self.assertTrue(tx_processor.is_version_breaking_signatures("1.3.0", "0.0.1"))
        self.assertTrue(tx_processor.is_version_breaking_signatures("1.3.0", "0.0.1"))
        self.assertTrue(tx_processor.is_version_breaking_signatures("1.3.0", "1.0.0"))
        self.assertTrue(tx_processor.is_version_breaking_signatures("1.3.0", "1.1.1"))
        self.assertTrue(tx_processor.is_version_breaking_signatures("1.3.0", "1.2.0"))
        self.assertTrue(tx_processor.is_version_breaking_signatures("1.4.0", "1.2.1"))
        self.assertFalse(tx_processor.is_version_breaking_signatures("1.2.2", "1.0.0"))
        self.assertFalse(tx_processor.is_version_breaking_signatures("1.2.0", "1.1.0"))
        self.assertFalse(tx_processor.is_version_breaking_signatures("0.9.0", "0.0.1"))

    def test_tx_processor_change_master_copy(self):
        tx_processor = self.tx_processor
        owner = Account.create().address
        safe_address = Account.create().address
        fallback_handler = Account.create().address
        threshold = 1
        safe_1_1_0_master_copy = SafeMasterCopyFactory(version="1.1.0")
        safe_1_2_0_master_copy = SafeMasterCopyFactory(version="1.2.0")
        safe_1_3_0_master_copy = SafeMasterCopyFactory(version="1.3.0")
        tx_processor.process_decoded_transactions(
            [
                InternalTxDecodedFactory(
                    function_name="setup",
                    owner=owner,
                    threshold=threshold,
                    fallback_handler=fallback_handler,
                    internal_tx__to=safe_1_1_0_master_copy.address,
                    internal_tx___from=safe_address,
                )
            ]
        )
        tx_processor.process_decoded_transactions(
            [
                InternalTxDecodedFactory(
                    function_name="execTransaction", internal_tx___from=safe_address
                ),
                InternalTxDecodedFactory(
                    function_name="changeMasterCopy",
                    master_copy=safe_1_2_0_master_copy.address,
                    internal_tx___from=safe_address,
                ),
            ]
        )
        self.assertEqual(MultisigTransaction.objects.get().nonce, 0)
        MultisigTransactionFactory(
            safe=safe_address, nonce=1, ethereum_tx=None
        )  # This will not be deleted as execTransaction will insert a tx with nonce=1
        MultisigTransactionFactory(
            safe=safe_address, nonce=2, ethereum_tx=None
        )  # This will be deleted when migrating to the 1.3.0 master copy
        upgrade_tx = InternalTxDecodedFactory(
            function_name="changeMasterCopy",
            master_copy=safe_1_3_0_master_copy.address,
            internal_tx___from=safe_address,
        )
        MultisigTransactionFactory(
            safe=safe_address,
            nonce=3,
            ethereum_tx=None,
            created=upgrade_tx.internal_tx.timestamp + timedelta(seconds=1),
        )  # This will not be deleted, as it was proposed after the upgrade was mined
        self.assertEqual(
            MultisigTransaction.objects.filter(safe=safe_address, nonce=2).count(), 1
        )
        self.assertEqual(MultisigTransaction.objects.count(), 4)
        tx_processor.process_decoded_transactions(
            [
                InternalTxDecodedFactory(
                    function_name="execTransaction", internal_tx___from=safe_address
                ),
                upgrade_tx,
            ]
        )

        self.assertEqual(
            MultisigTransaction.objects.filter(safe=safe_address, nonce=1).count(), 2
        )
        self.assertEqual(
            MultisigTransaction.objects.filter(safe=safe_address, nonce=2).count(), 0
        )  # It was deleted
        self.assertEqual(
            MultisigTransaction.objects.filter(safe=safe_address, nonce=3).count(), 1
        )
        self.assertEqual(MultisigTransaction.objects.count(), 4)

    def test_process_module_tx(self):
        safe_tx_processor = self.tx_processor
        safe_last_status = SafeLastStatusFactory()
        module_internal_tx_decoded = InternalTxDecodedFactory(
            function_name="execTransactionFromModule",
            internal_tx___from=safe_last_status.address,
            internal_tx__to="0x34CfAC646f301356fAa8B21e94227e3583Fe3F5F",
            internal_tx__trace_address="0,0,0,4",
            internal_tx__ethereum_tx__tx_hash="0x59f20a56a94ad4ee934468eb26b9148151289c97fefece779e05d98befd156f0",
        )

        self.assertEqual(ModuleTransaction.objects.count(), 0)
        with self.assertRaises(
            CannotFindPreviousTrace
        ):  # trace_transaction not supported
            safe_tx_processor.process_decoded_transactions(
                [module_internal_tx_decoded]
            )[0]
            self.assertEqual(ModuleTransaction.objects.count(), 0)

        with mock.patch.object(
            TracingManager,
            "trace_transaction",
            autospec=True,
            return_value=module_traces,
        ):
            safe_tx_processor.process_decoded_transactions(
                [module_internal_tx_decoded]
            )[0]
            self.assertEqual(ModuleTransaction.objects.count(), 1)
            module_tx = ModuleTransaction.objects.get()
            self.assertEqual(
                to_0x_hex_str(bytes(module_tx.data)),
                module_internal_tx_decoded.arguments["data"],
            )
            self.assertEqual(
                module_tx.module, "0x03967E5b71577ba3498E1a87E425139B22B3c085"
            )
            self.assertEqual(
                module_tx.operation, module_internal_tx_decoded.arguments["operation"]
            )
            self.assertEqual(module_tx.to, module_internal_tx_decoded.arguments["to"])
            self.assertEqual(
                module_tx.value, module_internal_tx_decoded.arguments["value"]
            )

    @mock.patch.object(QueueService, "send_events")
    def test_process_module_tx_sends_event(self, send_events_mock: MagicMock):
        safe_tx_processor = self.tx_processor
        safe_last_status = SafeLastStatusFactory()
        module_internal_tx_decoded = InternalTxDecodedFactory(
            function_name="execTransactionFromModule",
            internal_tx___from=safe_last_status.address,
            internal_tx__to="0x34CfAC646f301356fAa8B21e94227e3583Fe3F5F",
            internal_tx__trace_address="0,0,0,4",
            internal_tx__ethereum_tx__tx_hash="0x59f20a56a94ad4ee934468eb26b9148151289c97fefece779e05d98befd156f0",
        )

        with mock.patch.object(
            TracingManager,
            "trace_transaction",
            autospec=True,
            return_value=module_traces,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                safe_tx_processor.process_decoded_transactions(
                    [module_internal_tx_decoded]
                )

            self.assertEqual(ModuleTransaction.objects.count(), 1)
            module_tx = ModuleTransaction.objects.get()
            send_events_mock.assert_called_once_with(
                [
                    {
                        "timestamp": int(module_tx.internal_tx.timestamp.timestamp()),
                        "address": module_tx.safe,
                        "type": TransactionServiceEventType.MODULE_TRANSACTION.name,
                        "module": module_tx.module,
                        "txHash": to_0x_hex_str(
                            HexBytes(module_tx.internal_tx.ethereum_tx_id)
                        ),
                        "chainId": str(EthereumNetwork.GANACHE.value),
                    }
                ]
            )

    def test_process_disable_module_tx(self):
        safe_tx_processor = self.tx_processor
        safe_last_status = SafeLastStatusFactory(nonce=0)
        safe_address = safe_last_status.address
        module = Account.create().address
        disable_module_tx_decoded = InternalTxDecodedFactory(
            function_name="disableModule",
            module=module,
            internal_tx___from=safe_address,
            internal_tx__value=0,
        )

        with self.assertLogs(
            "safe_transaction_service.history.indexers.tx_processor", level="ERROR"
        ) as cm:
            self.assertFalse(
                safe_tx_processor.process_decoded_transactions(
                    [disable_module_tx_decoded]
                )[0]
            )
            self.assertTrue(
                any(ModuleCannotBeDisabled.__name__ in line for line in cm.output)
            )

        enable_module_tx_decoded = InternalTxDecodedFactory(
            function_name="enableModule",
            module=module,
            internal_tx___from=safe_address,
            internal_tx__value=0,
        )
        self.assertTrue(
            safe_tx_processor.process_decoded_transactions([enable_module_tx_decoded])[
                0
            ]
        )
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_last_status.enabled_modules, [module])
        self.assertTrue(
            safe_tx_processor.process_decoded_transactions([disable_module_tx_decoded])[
                0
            ]
        )
        safe_last_status = SafeLastStatus.objects.get(address=safe_address)
        self.assertEqual(safe_last_status.enabled_modules, [])

    def test_store_new_safe_status(self):
        # Create a new SafeLastStatus
        safe_last_status = SafeLastStatusFactory(nonce=0)
        safe_address = safe_last_status.address
        safe_last_status_db = SafeLastStatus.objects.get()
        self.assertEqual(safe_last_status_db.address, safe_address)
        self.assertEqual(safe_last_status_db.nonce, 0)

        # Increase nonce and store it
        safe_last_status.nonce = 5
        self.tx_processor.store_new_safe_status(
            safe_last_status, safe_last_status.internal_tx, ["nonce"]
        )
        safe_last_status_db = SafeLastStatus.objects.get()
        self.assertEqual(safe_last_status_db.address, safe_address)
        self.assertEqual(safe_last_status_db.nonce, 5)

        # Use the factory to create a new SafeLastStatus
        new_safe_last_status = SafeLastStatusFactory(nonce=1)
        # Remove it, as we want to use it to replace our previous SafeLastStatus
        new_safe_last_status.delete()
        self.assertNotEqual(new_safe_last_status.address, safe_address)
        new_safe_last_status.address = safe_address

        self.tx_processor.store_new_safe_status(
            new_safe_last_status, new_safe_last_status.internal_tx, []
        )
        safe_last_status_db = SafeLastStatus.objects.get()
        self.assertEqual(safe_last_status_db.address, safe_address)
        self.assertEqual(safe_last_status_db.nonce, 1)

    def build_safe_config_payload(
        self,
        internal_tx_decoded: InternalTxDecoded,
        change: str,
        data: dict,
        safe_last_status: SafeLastStatus,
        owners: list[str],
        threshold: int,
        enabled_modules: list[str] | None = None,
    ) -> dict:
        internal_tx = internal_tx_decoded.internal_tx
        return {
            "timestamp": int(internal_tx.timestamp.timestamp()),
            "address": safe_last_status.address,
            "type": TransactionServiceEventType.SAFE_CONFIG_UPDATED.name,
            "txHash": to_0x_hex_str(HexBytes(internal_tx.ethereum_tx_id)),
            "change": change,
            "data": data,
            "status": {
                "owners": owners,
                "threshold": threshold,
                "nonce": safe_last_status.nonce,
                "enabledModules": enabled_modules or [],
                "guard": safe_last_status.guard or NULL_ADDRESS,
                "moduleGuard": safe_last_status.module_guard or NULL_ADDRESS,
                "fallbackHandler": safe_last_status.fallback_handler,
                "masterCopy": safe_last_status.master_copy,
            },
            "chainId": str(EthereumNetwork.GANACHE.value),
        }

    @mock.patch.object(QueueService, "send_events")
    def test_tx_processor_config_changes_send_events(self, send_events_mock: MagicMock):
        """Config changes of a batch are sent in a single publish, in order."""
        owner = Account.create().address
        new_owner = Account.create().address
        safe_last_status = SafeLastStatusFactory(owners=[owner], threshold=1)
        safe_address = safe_last_status.address
        # L1: one decoded call changes the owners and the threshold
        add_owner_tx = InternalTxDecodedFactory(
            function_name="addOwnerWithThreshold",
            owner=new_owner,
            threshold=2,
            internal_tx___from=safe_address,
            internal_tx__value=0,
        )
        change_threshold_tx = InternalTxDecodedFactory(
            function_name="changeThreshold",
            threshold=1,
            internal_tx___from=safe_address,
            internal_tx__value=0,
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.tx_processor.process_decoded_transactions(
                [add_owner_tx, change_threshold_tx]
            )

        # Every event of the batch is published together
        owners = [new_owner, owner]
        send_events_mock.assert_called_once_with(
            [
                self.build_safe_config_payload(
                    add_owner_tx,
                    "ADDED_OWNER",
                    {"owner": new_owner},
                    safe_last_status,
                    owners,
                    2,
                ),
                self.build_safe_config_payload(
                    add_owner_tx,
                    "CHANGED_THRESHOLD",
                    {"threshold": 2},
                    safe_last_status,
                    owners,
                    2,
                ),
                self.build_safe_config_payload(
                    change_threshold_tx,
                    "CHANGED_THRESHOLD",
                    {"threshold": 1},
                    safe_last_status,
                    owners,
                    1,
                ),
            ]
        )

    @mock.patch.object(QueueService, "send_events")
    def test_tx_processor_config_change_without_threshold_sends_event(
        self, send_events_mock: MagicMock
    ):
        """An owner added without threshold (L2) sends only ``ADDED_OWNER``."""
        # L2: `AddedOwner` is decoded without threshold, `ChangedThreshold` comes
        # as a separate event
        owner = Account.create().address
        new_owner = Account.create().address
        safe_last_status = SafeLastStatusFactory(owners=[owner], threshold=1)
        add_owner_tx = InternalTxDecodedFactory(
            function_name="addOwnerWithThreshold",
            arguments={"owner": new_owner, "_threshold": None},
            internal_tx___from=safe_last_status.address,
            internal_tx__value=0,
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.tx_processor.process_decoded_transactions([add_owner_tx])

        send_events_mock.assert_called_once_with(
            [
                self.build_safe_config_payload(
                    add_owner_tx,
                    "ADDED_OWNER",
                    {"owner": new_owner},
                    safe_last_status,
                    [new_owner, owner],
                    1,
                ),
            ]
        )

    @mock.patch.object(QueueService, "send_events")
    def test_tx_processor_failed_config_change_sends_no_event(
        self, send_events_mock: MagicMock
    ):
        """A config change that cannot be applied sends no event."""
        owner = Account.create().address
        safe_last_status = SafeLastStatusFactory(owners=[owner], threshold=1)
        safe_address = safe_last_status.address
        failing_remove_owner_tx = InternalTxDecodedFactory(
            function_name="removeOwner",
            old_owner=Account.create().address,
            threshold=1,
            internal_tx___from=safe_address,
            internal_tx__value=0,
        )
        enable_module_tx = InternalTxDecodedFactory(
            function_name="enableModule",
            internal_tx___from=safe_address,
            internal_tx__value=0,
        )
        module = enable_module_tx.arguments["module"]

        with (
            self.captureOnCommitCallbacks(execute=True),
            self.assertLogs(
                "safe_transaction_service.history.indexers.tx_processor",
                level="ERROR",
            ),
        ):
            results = self.tx_processor.process_decoded_transactions(
                [failing_remove_owner_tx, enable_module_tx]
            )

        self.assertEqual(results, [False, True])
        send_events_mock.assert_called_once_with(
            [
                self.build_safe_config_payload(
                    enable_module_tx,
                    "ENABLED_MODULE",
                    {"module": module},
                    safe_last_status,
                    [owner],
                    1,
                    enabled_modules=[module],
                ),
            ]
        )

    @mock.patch.object(QueueService, "send_events")
    def test_tx_processor_old_config_change_sends_no_event(
        self, send_events_mock: MagicMock
    ):
        """Config changes older than the event window send no event."""
        safe_last_status = SafeLastStatusFactory(threshold=1)
        change_threshold_tx = InternalTxDecodedFactory(
            function_name="changeThreshold",
            threshold=2,
            internal_tx___from=safe_last_status.address,
            internal_tx__value=0,
            internal_tx__timestamp=timezone.now() - timedelta(hours=2),
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.tx_processor.process_decoded_transactions([change_threshold_tx])

        self.assertEqual(
            SafeLastStatus.objects.get(address=safe_last_status.address).threshold, 2
        )
        send_events_mock.assert_not_called()
