# SPDX-License-Identifier: FSL-1.1-MIT
from unittest import mock

from django.test import TestCase

from eth_account import Account
from safe_eth.eth.utils import fast_keccak
from safe_eth.safe import Safe
from safe_eth.safe.tests.safe_test_case import SafeTestCaseMixin

from safe_transaction_service.history.tests.factories import (
    SafeLastStatusFactory,
    SafeMasterCopyFactory,
)

from ..utils import (
    get_indexed_safe_version,
    get_safe_message_hash_and_preimage_for_message,
)


class TestSafeMessagesUtils(SafeTestCaseMixin, TestCase):
    def test_get_indexed_safe_version(self):
        """Version comes from the indexed singleton, and is None when the Safe or its singleton are not indexed."""
        safe_last_status = SafeLastStatusFactory()
        self.assertIsNone(get_indexed_safe_version(Account.create().address))
        self.assertIsNone(get_indexed_safe_version(safe_last_status.address))

        safe_master_copy = SafeMasterCopyFactory(
            address=safe_last_status.master_copy, version="1.3.0"
        )
        self.assertEqual(get_indexed_safe_version(safe_last_status.address), "1.3.0")

        safe_master_copy.version = "1.3.0+L2"
        safe_master_copy.save(update_fields=["version"])
        self.assertEqual(get_indexed_safe_version(safe_last_status.address), "1.3.0")

    def test_get_safe_message_hash_and_preimage_for_message_indexed_safe(self):
        """An indexed Safe gets its version from the database, a not indexed one from the node."""
        message_hash = fast_keccak(b"message")
        not_indexed_safe = self.deploy_test_safe_v1_5_0()
        with mock.patch.object(
            Safe, "detect_version", return_value="1.5.0"
        ) as detect_version_mock:
            get_safe_message_hash_and_preimage_for_message(
                not_indexed_safe.address, message_hash
            )
        detect_version_mock.assert_called_once()

        indexed_safe = self.deploy_test_safe_v1_5_0()
        SafeLastStatusFactory(
            address=indexed_safe.address, master_copy=self.safe_contract_V1_5_0.address
        )
        SafeMasterCopyFactory(
            address=self.safe_contract_V1_5_0.address, version="1.5.0"
        )
        with mock.patch.object(Safe, "detect_version") as detect_version_mock:
            self.assertEqual(
                get_safe_message_hash_and_preimage_for_message(
                    indexed_safe.address, message_hash
                ),
                indexed_safe.get_message_hash_and_preimage(message_hash),
            )
        detect_version_mock.assert_not_called()
