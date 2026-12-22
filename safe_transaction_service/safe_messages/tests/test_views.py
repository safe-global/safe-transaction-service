# SPDX-License-Identifier: FSL-1.1-MIT
import json
import logging
from unittest import mock
from unittest.mock import MagicMock

from django.urls import reverse

import eth_abi
from eth_abi.packed import encode_packed
from eth_account import Account
from hexbytes import HexBytes
from packaging.version import Version
from rest_framework import status
from rest_framework.exceptions import ErrorDetail
from rest_framework.test import APITestCase
from safe_eth.eth.eip712 import eip712_encode
from safe_eth.eth.utils import fast_keccak
from safe_eth.safe.safe_signature import SafeSignatureContract, SafeSignatureEOA
from safe_eth.safe.signatures import signature_to_bytes
from safe_eth.safe.tests.safe_test_case import SafeTestCaseMixin
from safe_eth.util.util import to_0x_hex_str
from web3.exceptions import Web3RPCError

from safe_transaction_service.history.helpers import DelegateSignatureHelperV2
from safe_transaction_service.history.models import SafeContractDelegate
from safe_transaction_service.history.tests.factories import SafeContractFactory
from safe_transaction_service.safe_messages.models import (
    SafeMessage,
    SafeMessageConfirmation,
)
from safe_transaction_service.safe_messages.tests.factories import (
    SafeMessageConfirmationFactory,
    SafeMessageFactory,
)
from safe_transaction_service.utils.utils import datetime_to_str

from ..utils import encode_eip191_message, encode_eip712_message
from .mocks import get_eip712_payload_mock

logger = logging.getLogger(__name__)


class TestMessageViews(SafeTestCaseMixin, APITestCase):
    def test_safe_message_view(self):
        random_safe_message_hash = (
            "0x8aca9664752dbae36135fd0956c956fc4a370feeac67485b49bcd4b99608ae41"
        )
        response = self.client.get(
            reverse("v1:safe_messages:message", args=(random_safe_message_hash,))
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            response.json(), {"detail": "No SafeMessage matches the given query."}
        )
        safe_message = SafeMessageFactory(safe=self.deploy_test_safe().address)
        response = self.client.get(
            reverse("v1:safe_messages:message", args=(safe_message.message_hash,))
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "created": datetime_to_str(safe_message.created),
                "modified": datetime_to_str(safe_message.modified),
                "safe": safe_message.safe,
                "messageHash": safe_message.message_hash,
                "message": safe_message.message,
                "proposedBy": safe_message.proposed_by,
                "safeAppId": safe_message.safe_app_id,
                "origin": json.dumps(safe_message.origin),
                "preparedSignature": None,
                "preparedSignatureEip1271": None,
                "confirmations": [],
            },
        )

        # Add a confirmation
        safe_message_confirmation = SafeMessageConfirmationFactory(
            safe_message=safe_message
        )
        response = self.client.get(
            reverse("v1:safe_messages:message", args=(safe_message.message_hash,))
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "created": datetime_to_str(safe_message.created),
                "modified": datetime_to_str(safe_message.modified),
                "safe": safe_message.safe,
                "messageHash": safe_message.message_hash,
                "message": safe_message.message,
                "proposedBy": safe_message.proposed_by,
                "safeAppId": safe_message.safe_app_id,
                "origin": json.dumps(safe_message.origin),
                "preparedSignature": to_0x_hex_str(safe_message_confirmation.signature),
                "preparedSignatureEip1271": to_0x_hex_str(
                    HexBytes(safe_message.build_eip1271_signature())
                ),
                "confirmations": [
                    {
                        "created": datetime_to_str(safe_message_confirmation.created),
                        "modified": datetime_to_str(safe_message_confirmation.modified),
                        "owner": safe_message_confirmation.owner,
                        "signature": to_0x_hex_str(safe_message_confirmation.signature),
                        "signatureType": "EOA",
                    }
                ],
            },
        )

    def test_safe_message_not_camel_case_view(self):
        safe_message = SafeMessageFactory(safe=self.deploy_test_safe().address)
        safe_message_confirmation = SafeMessageConfirmationFactory(
            safe_message=safe_message
        )
        safe_message.message = {"test_not_camel": 2}
        safe_message.save(update_fields=["message"])

        # Response message should not be camelcased
        response = self.client.get(
            reverse("v1:safe_messages:message", args=(safe_message.message_hash,))
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "created": datetime_to_str(safe_message.created),
                "modified": datetime_to_str(safe_message.modified),
                "safe": safe_message.safe,
                "messageHash": safe_message.message_hash,
                "message": safe_message.message,
                "proposedBy": safe_message.proposed_by,
                "safeAppId": safe_message.safe_app_id,
                "origin": json.dumps(safe_message.origin),
                "preparedSignature": to_0x_hex_str(safe_message_confirmation.signature),
                "preparedSignatureEip1271": to_0x_hex_str(
                    HexBytes(safe_message.build_eip1271_signature())
                ),
                "confirmations": [
                    {
                        "created": datetime_to_str(safe_message_confirmation.created),
                        "modified": datetime_to_str(safe_message_confirmation.modified),
                        "owner": safe_message_confirmation.owner,
                        "signature": to_0x_hex_str(safe_message_confirmation.signature),
                        "signatureType": "EOA",
                    }
                ],
            },
        )

    @mock.patch(
        "safe_transaction_service.safe_messages.serializers.get_safe_owners",
    )
    def test_safe_messages_create_view(self, get_owners_mock: MagicMock):
        account = Account.create()
        safe = self.deploy_test_safe()
        safe_address = safe.address
        messages = ["Text to sign message", get_eip712_payload_mock()]
        description = "Testing EIP191 message signing"
        messages_encoded = [
            encode_eip191_message(messages[0]),
            encode_eip712_message(messages[1]),
        ]
        safe_message_hashes = [
            safe.get_message_hash(fast_keccak(message_encoded))
            for message_encoded in messages_encoded
        ]
        signatures = [
            to_0x_hex_str(account.unsafe_sign_hash(safe_message_hash)["signature"])
            for safe_message_hash in safe_message_hashes
        ]

        sub_tests = ["create_eip191", "create_eip712"]

        for sub_test, message, safe_message_hash, signature in zip(
            sub_tests, messages, safe_message_hashes, signatures, strict=False
        ):
            SafeMessage.objects.all().delete()
            get_owners_mock.return_value = []
            with self.subTest(
                sub_test,
                message=message,
                safe_message_hash=safe_message_hash,
                signature=signature,
            ):
                data = {
                    "message": message,
                    "description": description,
                    "signature": signature,
                    "safeAppId": -1,
                }
                response = self.client.post(
                    reverse("v1:safe_messages:safe-messages", args=(safe_address,)),
                    format="json",
                    data=data,
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(
                    response.data,
                    {
                        "safe_app_id": [
                            ErrorDetail(
                                string="Ensure this value is greater than or equal to 0.",
                                code="min_value",
                            )
                        ]
                    },
                )

                data.pop("safeAppId")
                response = self.client.post(
                    reverse("v1:safe_messages:safe-messages", args=(safe_address,)),
                    format="json",
                    data=data,
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(
                    response.data,
                    {
                        "non_field_errors": [
                            ErrorDetail(
                                string=f"{account.address} is not an owner of the Safe",
                                code="invalid",
                            )
                        ]
                    },
                )

                # Test not valid signature
                with mock.patch.object(
                    SafeSignatureEOA, "is_valid", return_value=False
                ):
                    response = self.client.post(
                        reverse("v1:safe_messages:safe-messages", args=(safe_address,)),
                        format="json",
                        data=data,
                    )
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertEqual(
                        response.data,
                        {
                            "non_field_errors": [
                                ErrorDetail(
                                    string=f"Signature={data['signature']} for owner={account.address} is not valid",
                                    code="invalid",
                                )
                            ]
                        },
                    )

                get_owners_mock.return_value = [account.address]

                with self.settings(BANNED_EOAS={account.address}):
                    response = self.client.post(
                        reverse("v1:safe_messages:safe-messages", args=(safe_address,)),
                        format="json",
                        data=data,
                    )
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertEqual(
                        response.json(),
                        {
                            "nonFieldErrors": [
                                f"Signer={account.address} is not authorized to interact with the service"
                            ]
                        },
                    )

                response = self.client.post(
                    reverse("v1:safe_messages:safe-messages", args=(safe_address,)),
                    format="json",
                    data=data,
                )
                self.assertEqual(response.status_code, status.HTTP_201_CREATED)
                self.assertEqual(SafeMessage.objects.count(), 1)
                self.assertEqual(SafeMessageConfirmation.objects.count(), 1)

                response = self.client.post(
                    reverse("v1:safe_messages:safe-messages", args=(safe_address,)),
                    format="json",
                    data=data,
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(
                    response.data,
                    {
                        "non_field_errors": [
                            ErrorDetail(
                                string=f"Message with hash {to_0x_hex_str(safe_message_hash)} for safe {safe_address} "
                                f"already exists in DB",
                                code="invalid",
                            )
                        ]
                    },
                )

    def _test_safe_messages_create_using_1271_signature_view(self, safe_deployment_fn):
        account = Account.create()
        safe_owner = safe_deployment_fn(owners=[account.address])
        safe = safe_deployment_fn(owners=[safe_owner.address])

        safe_address = safe.address
        message = get_eip712_payload_mock()
        description = "Testing EIP712 message signing"
        message_encoded = b"".join(eip712_encode(message))
        safe_message_hash, safe_message_preimage = safe.get_message_hash_and_preimage(
            fast_keccak(message_encoded)
        )

        # >= v1.3.0: supports isValidSignature(bytes32, bytes) and isValidSignature(bytes, bytes)
        # < v1.3.0: only isValidSignature(bytes, bytes) with the preimage
        # < v1.5.0: test isValidSignature(bytes, bytes) for backward compatibility
        safe_owner_message_hash = safe_owner.get_message_hash(
            safe_message_hash
            if Version(safe.get_version()) >= Version("1.5.0")
            else safe_message_preimage
        )

        safe_owner_signature = account.unsafe_sign_hash(safe_owner_message_hash)[
            "signature"
        ]

        # Build EIP1271 signature v=0 r=safe v=dynamic_part dynamic_part=size+owner_signature
        signature_1271 = (
            signature_to_bytes(
                0, int.from_bytes(HexBytes(safe_owner.address), byteorder="big"), 65
            )
            + eth_abi.encode(["bytes"], [safe_owner_signature])[32:]
        )

        data = {
            "message": message,
            "description": description,
            "signature": to_0x_hex_str(HexBytes(signature_1271)),
        }
        response = self.client.post(
            reverse("v1:safe_messages:safe-messages", args=(safe_address,)),
            format="json",
            data=data,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            SafeMessage.objects.get().message_hash, to_0x_hex_str(safe_message_hash)
        )
        self.assertEqual(
            SafeMessageConfirmation.objects.get().owner, safe_owner.address
        )

    def test_safe_messages_create_using_1271_signature_v1_1_1_view(self):
        return self._test_safe_messages_create_using_1271_signature_view(
            self.deploy_test_safe_v1_1_1
        )

    def test_safe_messages_create_using_1271_signature_v1_3_0_view(self):
        return self._test_safe_messages_create_using_1271_signature_view(
            self.deploy_test_safe_v1_3_0
        )

    def test_safe_messages_create_using_1271_signature_v1_4_1_view(self):
        return self._test_safe_messages_create_using_1271_signature_view(
            self.deploy_test_safe_v1_4_1
        )

    def test_safe_messages_create_using_1271_signature_v1_5_0_view(self):
        return self._test_safe_messages_create_using_1271_signature_view(
            self.deploy_test_safe_v1_5_0
        )

    def test_safe_messages_create_view_not_a_safe(self):
        """Creating a message for an address without domainSeparator returns 400, not 500."""
        not_a_safe_address = Account.create().address
        data = {"message": "Text to sign message", "signature": "0x" + "12" * 65}
        response = self.client.post(
            reverse("v1:safe_messages:safe-messages", args=(not_a_safe_address,)),
            format="json",
            data=data,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data,
            {
                "non_field_errors": [
                    ErrorDetail(
                        string=f"{not_a_safe_address} is not a Safe or its version does not support messages",
                        code="invalid",
                    )
                ]
            },
        )
        self.assertEqual(SafeMessage.objects.count(), 0)

    def test_safe_messages_create_view_domain_separator_node_error(self):
        """A node error while getting the domainSeparator of a real Safe returns 503, not 400."""
        safe_address = self.deploy_test_safe().address
        data = {"message": "Text to sign message", "signature": "0x" + "12" * 65}
        url = reverse("v1:safe_messages:safe-messages", args=(safe_address,))
        # safe-eth-py returns None from the cached property when the node call fails
        with mock.patch(
            "safe_eth.safe.safe.Safe.domain_separator",
            new_callable=mock.PropertyMock,
            return_value=None,
        ):
            # The retry on a real Safe works, so the failure was transient
            response = self.client.post(url, format="json", data=data)
            self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

            # The retry fails on the node too
            with mock.patch(
                "safe_eth.safe.safe.Safe.retrieve_domain_separator",
                side_effect=Web3RPCError("header not found"),
            ):
                response = self.client.post(url, format="json", data=data)
            self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(SafeMessage.objects.count(), 0)

    def test_safe_message_add_signature_view_malformed_message_hash(self):
        """A malformed message hash returns 404, not 500."""
        message_hash_31_bytes = "0x" + "ab" * 31
        response = self.client.post(
            reverse("v1:safe_messages:signatures", args=(message_hash_31_bytes,)),
            format="json",
            data={"signature": "0x" + "12" * 65},
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @mock.patch(
        "safe_transaction_service.safe_messages.serializers.get_safe_owners",
        return_value=[],
    )
    def test_safe_message_add_signature_view(self, get_owners_mock: MagicMock):
        # Test not existing message
        safe_message_hash = (
            "0x8aca9664752dbae36135fd0956c956fc4a370feeac67485b49bcd4b99608ae41"
        )
        data = {"signature": "0x12"}
        response = self.client.post(
            reverse("v1:safe_messages:signatures", args=(safe_message_hash,)),
            format="json",
            data=data,
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # Test invalid signature
        safe_message = SafeMessageFactory(safe=self.deploy_test_safe().address)
        safe_message_confirmation = SafeMessageConfirmationFactory(
            safe_message=safe_message
        )
        response = self.client.post(
            reverse("v1:safe_messages:signatures", args=(safe_message.message_hash,)),
            format="json",
            data=data,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertDictEqual(
            response.data,
            {
                "signature": [
                    ErrorDetail(
                        string="Ensure this field has at least 65 hexadecimal chars (not counting 0x).",
                        code="min_length",
                    )
                ]
            },
        )

        # Test same signature
        data["signature"] = to_0x_hex_str(safe_message_confirmation.signature)
        response = self.client.post(
            reverse("v1:safe_messages:signatures", args=(safe_message.message_hash,)),
            format="json",
            data=data,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data,
            {
                "non_field_errors": [
                    ErrorDetail(
                        string=f"Signature for owner {safe_message_confirmation.owner} already exists",
                        code="invalid",
                    )
                ]
            },
        )

        # Test not existing owner
        owner_account = Account.create()
        data["signature"] = to_0x_hex_str(
            owner_account.unsafe_sign_hash(safe_message.message_hash)["signature"]
        )
        response = self.client.post(
            reverse("v1:safe_messages:signatures", args=(safe_message.message_hash,)),
            format="json",
            data=data,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data,
            {
                "non_field_errors": [
                    ErrorDetail(
                        string=f"{owner_account.address} is not an owner of the Safe",
                        code="invalid",
                    )
                ]
            },
        )

        # Test valid owner
        get_owners_mock.return_value = [owner_account.address]
        response = self.client.post(
            reverse("v1:safe_messages:signatures", args=(safe_message.message_hash,)),
            format="json",
            data=data,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(SafeMessage.objects.count(), 1)
        self.assertEqual(SafeMessageConfirmation.objects.count(), 2)
        safe_message_confirmation = SafeMessageConfirmation.objects.get(
            safe_message__safe=safe_message.safe, owner=owner_account.address
        )

        # Check SafeMessage modified was updated with new signature
        safe_message_modified = safe_message.modified
        safe_message.refresh_from_db()
        self.assertGreater(safe_message.modified, safe_message_modified)
        self.assertEqual(safe_message_confirmation.modified, safe_message.modified)

    def test_safe_messages_create_invalid_message_view(self):
        """An invalid message gets a 400, and the error does not repeat the message."""
        safe_address = Account.create().address
        nested_message: dict = {}
        for _ in range(1_000):
            nested_message = {"next": nested_message}
        invalid_eip712_message = {
            "types": {
                "EIP712Domain": [{"name": "name", "type": "string"}],
                "Node": [{"name": "next", "type": "Node"}],
            },
            "primaryType": "Node",
            "domain": {"name": "Test"},
            "message": nested_message,
        }
        for message, expected_error in (
            (
                invalid_eip712_message,
                "Provided dictionary is not a valid EIP712 message",
            ),
            (["Text to sign message"], "Provided value is not a valid message"),
        ):
            with self.subTest(expected_error=expected_error):
                response = self.client.post(
                    reverse("v1:safe_messages:safe-messages", args=(safe_address,)),
                    format="json",
                    data={"message": message, "signature": "0x" + "1" * 130},
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(
                    response.data,
                    {"message": [ErrorDetail(string=expected_error, code="invalid")]},
                )

    def test_safe_messages_list_view(self):
        safe_address = Account.create().address
        response = self.client.get(
            reverse("v1:safe_messages:safe-messages", args=(safe_address,))
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(), {"count": 0, "next": None, "previous": None, "results": []}
        )

        # Create a Safe message for a random Safe, it should not appear
        safe_message = SafeMessageFactory(safe=self.deploy_test_safe().address)
        response = self.client.get(
            reverse("v1:safe_messages:safe-messages", args=(safe_address,))
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(), {"count": 0, "next": None, "previous": None, "results": []}
        )

        response = self.client.get(
            reverse("v1:safe_messages:safe-messages", args=(safe_message.safe,))
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "count": 1,
                "next": None,
                "previous": None,
                "results": [
                    {
                        "created": datetime_to_str(safe_message.created),
                        "modified": datetime_to_str(safe_message.modified),
                        "safe": safe_message.safe,
                        "messageHash": safe_message.message_hash,
                        "message": safe_message.message,
                        "proposedBy": safe_message.proposed_by,
                        "safeAppId": safe_message.safe_app_id,
                        "origin": json.dumps(safe_message.origin),
                        "preparedSignature": None,
                        "preparedSignatureEip1271": None,
                        "confirmations": [],
                    }
                ],
            },
        )

        # Add a confirmation
        safe_message_confirmation = SafeMessageConfirmationFactory(
            safe_message=safe_message
        )
        response = self.client.get(
            reverse("v1:safe_messages:safe-messages", args=(safe_message.safe,))
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "count": 1,
                "next": None,
                "previous": None,
                "results": [
                    {
                        "created": datetime_to_str(safe_message.created),
                        "modified": datetime_to_str(safe_message.modified),
                        "safe": safe_message.safe,
                        "messageHash": safe_message.message_hash,
                        "message": safe_message.message,
                        "proposedBy": safe_message.proposed_by,
                        "safeAppId": safe_message.safe_app_id,
                        "origin": json.dumps(safe_message.origin),
                        "preparedSignature": to_0x_hex_str(
                            safe_message_confirmation.signature
                        ),
                        "preparedSignatureEip1271": to_0x_hex_str(
                            HexBytes(safe_message.build_eip1271_signature())
                        ),
                        "confirmations": [
                            {
                                "created": datetime_to_str(
                                    safe_message_confirmation.created
                                ),
                                "modified": datetime_to_str(
                                    safe_message_confirmation.modified
                                ),
                                "owner": safe_message_confirmation.owner,
                                "signature": to_0x_hex_str(
                                    safe_message_confirmation.signature
                                ),
                                "signatureType": "EOA",
                            }
                        ],
                    }
                ],
            },
        )

    def test_safe_messages_list_not_camel_case_view(self):
        safe_message = SafeMessageFactory(safe=self.deploy_test_safe().address)
        safe_message_confirmation = SafeMessageConfirmationFactory(
            safe_message=safe_message
        )
        safe_message.message = {"test_not_camel": 2}
        safe_message.save(update_fields=["message"])

        # Response message should not be camelcased
        response = self.client.get(
            reverse("v1:safe_messages:safe-messages", args=(safe_message.safe,))
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "count": 1,
                "next": None,
                "previous": None,
                "results": [
                    {
                        "created": datetime_to_str(safe_message.created),
                        "modified": datetime_to_str(safe_message.modified),
                        "safe": safe_message.safe,
                        "messageHash": safe_message.message_hash,
                        "message": safe_message.message,
                        "proposedBy": safe_message.proposed_by,
                        "safeAppId": safe_message.safe_app_id,
                        "origin": json.dumps(safe_message.origin),
                        "preparedSignature": to_0x_hex_str(
                            safe_message_confirmation.signature
                        ),
                        "preparedSignatureEip1271": to_0x_hex_str(
                            HexBytes(safe_message.build_eip1271_signature())
                        ),
                        "confirmations": [
                            {
                                "created": datetime_to_str(
                                    safe_message_confirmation.created
                                ),
                                "modified": datetime_to_str(
                                    safe_message_confirmation.modified
                                ),
                                "owner": safe_message_confirmation.owner,
                                "signature": to_0x_hex_str(
                                    safe_message_confirmation.signature
                                ),
                                "signatureType": "EOA",
                            }
                        ],
                    }
                ],
            },
        )

    def test_safe_messages_list_head(self):
        """HEAD on the Safe messages list returns 200 without body, like GET."""
        safe_message = SafeMessageFactory(safe=self.deploy_test_safe().address)
        url = reverse("v1:safe_messages:safe-messages", args=(safe_message.safe,))
        head_response = self.client.head(url)
        self.assertEqual(head_response.status_code, status.HTTP_200_OK)
        self.assertEqual(head_response.content, b"")
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)

    def test_safe_message_view_v1_1_1(self):
        random_safe_message_hash = (
            "0x8aca9664752dbae36135fd0956c956fc4a370feeac67485b49bcd4b99608ae41"
        )
        response = self.client.get(
            reverse("v1:safe_messages:message", args=(random_safe_message_hash,))
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            response.json(), {"detail": "No SafeMessage matches the given query."}
        )
        safe_message = SafeMessageFactory(safe=self.deploy_test_safe_v1_1_1().address)
        response = self.client.get(
            reverse("v1:safe_messages:message", args=(safe_message.message_hash,))
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "created": datetime_to_str(safe_message.created),
                "modified": datetime_to_str(safe_message.modified),
                "safe": safe_message.safe,
                "messageHash": safe_message.message_hash,
                "message": safe_message.message,
                "proposedBy": safe_message.proposed_by,
                "safeAppId": safe_message.safe_app_id,
                "origin": json.dumps(safe_message.origin),
                "preparedSignature": None,
                "preparedSignatureEip1271": None,
                "confirmations": [],
            },
        )

        # Add a confirmation
        safe_message_confirmation = SafeMessageConfirmationFactory(
            safe_message=safe_message
        )
        response = self.client.get(
            reverse("v1:safe_messages:message", args=(safe_message.message_hash,))
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "created": datetime_to_str(safe_message.created),
                "modified": datetime_to_str(safe_message.modified),
                "safe": safe_message.safe,
                "messageHash": safe_message.message_hash,
                "message": safe_message.message,
                "proposedBy": safe_message.proposed_by,
                "safeAppId": safe_message.safe_app_id,
                "origin": json.dumps(safe_message.origin),
                "preparedSignature": to_0x_hex_str(safe_message_confirmation.signature),
                "preparedSignatureEip1271": to_0x_hex_str(
                    HexBytes(safe_message.build_eip1271_signature())
                ),
                "confirmations": [
                    {
                        "created": datetime_to_str(safe_message_confirmation.created),
                        "modified": datetime_to_str(safe_message_confirmation.modified),
                        "owner": safe_message_confirmation.owner,
                        "signature": to_0x_hex_str(safe_message_confirmation.signature),
                        "signatureType": "EOA",
                    }
                ],
            },
        )

    def test_nested_eip1271_delegate_flow_end_to_end(self):
        """
        End-to-end: EOA owns Safe1, Safe1 owns Safe2, Safe2 owns Safe3.

        Add a delegate for Safe2 (delegator) in Safe3 (safe).

        Signatures are collected through ``/safe-messages/`` on Safe2 (one
        ``CONTRACT_SIGNATURE`` confirmation by Safe1, whose payload is the EOA's
        signature over the double-wrapped SafeMessage). The resulting
        ``preparedSignatureEip1271`` is then used as-is to create the delegate.
        """
        eoa = Account.create()
        chain_id = self.ethereum_client.get_chain_id()

        safe1 = self.deploy_test_safe(owners=[eoa.address], threshold=1)
        safe2 = self.deploy_test_safe(owners=[safe1.address], threshold=1)
        safe3 = self.deploy_test_safe(owners=[safe2.address], threshold=1)
        SafeContractFactory(address=safe3.address)

        delegate = Account.create()
        delegate_msg_hash, _ = DelegateSignatureHelperV2.calculate_hash_and_preimage(
            delegate.address, chain_id, previous_totp=False
        )
        totp = DelegateSignatureHelperV2.calculate_totp(previous=False)

        delegate_eip712_message = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                ],
                "Delegate": [
                    {"name": "delegateAddress", "type": "address"},
                    {"name": "totp", "type": "uint256"},
                ],
            },
            "primaryType": "Delegate",
            "domain": {
                "name": "Safe Transaction Service",
                "version": "1.0",
                "chainId": chain_id,
            },
            "message": {"delegateAddress": delegate.address, "totp": totp},
        }
        # The EIP-712 hash of the message we POST must match what the delegate
        # endpoint will reproduce locally via DelegateSignatureHelperV2.
        self.assertEqual(
            fast_keccak(b"".join(eip712_encode(delegate_eip712_message))),
            bytes(delegate_msg_hash),
        )

        # The EOA signs the doubly-wrapped SafeMessage hash. For Safe v1.5 the on-chain
        # `isValidSignature(bytes32, bytes)` recomputes the SafeMessage of its msg.sender
        # over the input hash, so we feed the bytes32 form into each `get_message_hash`.
        safe2_message_hash = safe2.get_message_hash(delegate_msg_hash)
        safe1_message_hash = safe1.get_message_hash(safe2_message_hash)
        eoa_signature = eoa.unsafe_sign_hash(safe1_message_hash)["signature"]

        # Safe1's CONTRACT_SIGNATURE blob, posted as the proposal for Safe2's SafeMessage
        # The dynamic part for a CONTRACT_SIGNATURE is `[32B length][raw signature bytes]`.
        # `encode_packed` lays them out directly without abi offset/padding, matching the
        # exact layout produced by `SafeSignatureContract.export_signature()`.
        eoa_signature_bytes = bytes(eoa_signature)
        safe1_contract_signature = signature_to_bytes(
            0, int.from_bytes(HexBytes(safe1.address), byteorder="big"), 65
        ) + encode_packed(
            ["uint256", "bytes"], [len(eoa_signature_bytes), eoa_signature_bytes]
        )
        # Cross-check the manual construction against the canonical builder in safe-eth-py
        safe1_contract_signature_via_helper = bytes(
            SafeSignatureContract.from_values(
                safe_owner=safe1.address,
                safe_hash=safe2_message_hash,
                safe_hash_preimage=safe2_message_hash,
                contract_signature=eoa_signature_bytes,
            ).export_signature()
        )
        self.assertEqual(safe1_contract_signature, safe1_contract_signature_via_helper)

        # 1) POST the SafeMessage on Safe2 with Safe1's EIP-1271 confirmation
        response = self.client.post(
            reverse("v1:safe_messages:safe-messages", args=(safe2.address,)),
            format="json",
            data={
                "message": delegate_eip712_message,
                "signature": to_0x_hex_str(HexBytes(safe1_contract_signature)),
            },
        )
        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, response.content
        )

        # 2) Retrieve preparedSignatureEip1271 from the SafeMessage detail endpoint
        safe_message_hash_hex = to_0x_hex_str(safe2_message_hash)
        response = self.client.get(
            reverse("v1:safe_messages:message", args=(safe_message_hash_hex,))
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        prepared_eip1271 = response.json()["preparedSignatureEip1271"]
        self.assertIsNotNone(prepared_eip1271)

        # 3) Use it directly as the delegator signature when adding the delegate to Safe3
        response = self.client.post(
            reverse("v2:history:delegates"),
            format="json",
            data={
                "label": "Nested 3-level Safe delegator",
                "safe": safe3.address,
                "delegate": delegate.address,
                "delegator": safe2.address,
                "signature": prepared_eip1271,
            },
        )
        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, response.content
        )

        self.assertEqual(SafeContractDelegate.objects.count(), 1)
        record = SafeContractDelegate.objects.get()
        self.assertEqual(record.delegate, delegate.address)
        self.assertEqual(record.delegator, safe2.address)
        self.assertEqual(record.safe_contract_id, safe3.address)


class TestBannedSafeViews(SafeTestCaseMixin, APITestCase):
    """
    Isolates the behavior for banned Safes (``SafeContract.banned``).

    They must return HTTP 451 Unavailable For Legal Reasons on every Safe-scoped
    endpoint
    """

    banned_response = {"detail": "Safe is unavailable for legal reasons"}

    def test_banned_safe_messages_view(self):
        safe_contract = SafeContractFactory()
        response = self.client.get(
            reverse("v1:safe_messages:safe-messages", args=(safe_contract.address,))
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        banned_safe_contract = SafeContractFactory(banned=True)
        url = reverse(
            "v1:safe_messages:safe-messages", args=(banned_safe_contract.address,)
        )
        response = self.client.get(url)
        self.assertEqual(
            response.status_code, status.HTTP_451_UNAVAILABLE_FOR_LEGAL_REASONS
        )
        self.assertEqual(response.json(), self.banned_response)

        response = self.client.post(url, format="json", data={})
        self.assertEqual(
            response.status_code, status.HTTP_451_UNAVAILABLE_FOR_LEGAL_REASONS
        )
        self.assertEqual(response.json(), self.banned_response)
