# SPDX-License-Identifier: FSL-1.1-MIT
import json
from collections.abc import Sequence
from typing import Any

from django.conf import settings

import safe_eth.eth.django.serializers as eth_serializers
from eth_typing import ChecksumAddress, HexStr
from hexbytes import HexBytes
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from safe_eth.eth import get_auto_ethereum_client
from safe_eth.eth.eip712 import eip712_encode
from safe_eth.eth.utils import fast_keccak
from safe_eth.safe.safe_signature import SafeSignature, SafeSignatureType
from safe_eth.util.util import to_0x_hex_str

from safe_transaction_service.utils.serializers import (
    get_safe_owners,
)

from .models import SIGNATURE_LENGTH, SafeMessage, SafeMessageConfirmation
from .utils import (
    SafeDomainSeparatorNotAvailable,
    get_message_encoded,
    get_safe_message_hash_and_preimage_for_message,
)


# Request serializers
class SafeMessageSignatureParserMixin:
    def get_valid_owner_from_signatures(
        self,
        safe_signatures: Sequence[SafeSignature],
        safe_address: ChecksumAddress,
        safe_message: SafeMessage | None,
    ) -> tuple[ChecksumAddress, SafeSignatureType]:
        """
        Get the valid owner from the signatures.

        :param safe_signatures:
        :param safe_address:
        :param safe_message: Safe message database object (if already created)
        :return:
        :raises ValidationError:
        """
        if len(safe_signatures) != 1:
            raise ValidationError(
                f"1 owner signature was expected, {len(safe_signatures)} received"
            )

        ethereum_client = get_auto_ethereum_client()
        for safe_signature in safe_signatures:
            if not safe_signature.is_valid(ethereum_client, safe_address):
                raise ValidationError(
                    f"Signature={to_0x_hex_str(safe_signature.signature)} for owner={safe_signature.owner} is not valid"
                )

        owner = safe_signatures[0].owner
        signature_type = safe_signatures[0].signature_type
        # Check signature is not already in database
        if (
            safe_message
            and SafeMessageConfirmation.objects.filter(
                safe_message=safe_message, owner=owner
            ).exists()
        ):
            raise ValidationError(f"Signature for owner {owner} already exists")

        owners = get_safe_owners(safe_address)
        if owner in settings.BANNED_EOAS:
            raise ValidationError(
                f"Signer={owner} is not authorized to interact with the service"
            )

        if owner not in owners:
            raise ValidationError(f"{owner} is not an owner of the Safe")

        return owner, signature_type


class SafeMessageSerializer(SafeMessageSignatureParserMixin, serializers.Serializer):
    message = serializers.JSONField()
    safe_app_id = serializers.IntegerField(allow_null=True, default=None, min_value=0)
    signature = eth_serializers.HexadecimalField(
        min_length=65, max_length=SIGNATURE_LENGTH
    )
    origin = serializers.CharField(max_length=200, allow_null=True, default=None)

    def validate_origin(self, origin):
        # Origin field on db is a JsonField
        if origin:
            try:
                origin = json.loads(origin)
            except ValueError:
                pass
        else:
            origin = {}

        return origin

    def validate_message(self, value: str | dict[str, Any]):
        if isinstance(value, str):
            return value

        if isinstance(value, dict):
            try:
                eip712_encode(value)
                return value
            except ValueError as exc:
                raise ValidationError(
                    "Provided dictionary is not a valid EIP712 message"
                ) from exc

        raise ValidationError("Provided value is not a valid message")

    def validate(self, attrs):
        attrs = super().validate(attrs)
        safe_address = self.context["safe_address"]
        attrs["safe"] = safe_address
        message = attrs["message"]
        signature = attrs["signature"]
        # Encode EIP-191 or EIP-712 original message as bytes
        # Use fast_keccak to maintain compatibility with the old version
        message_hash = fast_keccak(get_message_encoded(message))
        try:
            safe_message_hash, safe_message_preimage = (
                get_safe_message_hash_and_preimage_for_message(
                    safe_address, message_hash
                )
            )
        except SafeDomainSeparatorNotAvailable as exc:
            raise ValidationError(
                f"{safe_address} is not a Safe or its version does not support messages"
            ) from exc
        attrs["message_hash"] = safe_message_hash

        if SafeMessage.objects.filter(message_hash=safe_message_hash).exists():
            raise ValidationError(
                f"Message with hash {to_0x_hex_str(safe_message_hash)} for safe {safe_address} already exists in DB"
            )

        # Preimage is encoded for the Safe. But if an EIP-1271 signature is used, owner's Safe will be called
        # the preimage will be encoded again for the owner Safe. That's what needs to be signed by the user
        # So original data -> EIP-191 or EIP-712 encoded -> Safe encoded data -> Owner encoded data
        safe_signatures = SafeSignature.parse_signature(
            signature, safe_message_hash, safe_hash_preimage=safe_message_preimage
        )

        owner, signature_type = self.get_valid_owner_from_signatures(
            safe_signatures, safe_address, None
        )

        attrs["proposed_by"] = owner
        attrs["signature_type"] = signature_type.value
        return attrs

    def create(self, validated_data):
        signature = validated_data.pop("signature")
        signature_type = validated_data.pop("signature_type")

        safe_message = SafeMessage.objects.create(**validated_data)
        SafeMessageConfirmation.objects.create(
            safe_message=safe_message,
            owner=validated_data["proposed_by"],
            signature=signature,
            signature_type=signature_type,
        )
        return safe_message


class SafeMessageSignatureSerializer(
    SafeMessageSignatureParserMixin, serializers.Serializer
):
    signature = eth_serializers.HexadecimalField(
        min_length=65, max_length=SIGNATURE_LENGTH
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)

        safe_message: SafeMessage = self.context["safe_message"]
        attrs["safe_message"] = safe_message
        signature: HexStr = attrs["signature"]
        safe_address = safe_message.safe
        message_hash = fast_keccak(get_message_encoded(safe_message.message))
        safe_message_hash, safe_message_preimage = (
            get_safe_message_hash_and_preimage_for_message(safe_address, message_hash)
        )
        assert to_0x_hex_str(safe_message_hash) == safe_message.message_hash

        safe_signatures = SafeSignature.parse_signature(
            signature, safe_message_hash, safe_hash_preimage=safe_message_preimage
        )
        owner, signature_type = self.get_valid_owner_from_signatures(
            safe_signatures, safe_address, safe_message
        )

        attrs["owner"] = owner
        attrs["signature_type"] = signature_type.value
        return attrs

    def create(self, validated_data):
        safe_message_confirmation = SafeMessageConfirmation.objects.create(
            **validated_data
        )
        safe_message = validated_data["safe_message"]
        SafeMessage.objects.filter(pk=safe_message.pk).update(
            modified=safe_message_confirmation.modified
        )
        return safe_message_confirmation


# Response serializers
class SafeMessageConfirmationResponseSerializer(serializers.Serializer):
    created = serializers.DateTimeField()
    modified = serializers.DateTimeField()
    owner = eth_serializers.EthereumAddressField()
    signature = eth_serializers.HexadecimalField()
    signature_type = serializers.SerializerMethodField()

    def get_signature_type(self, obj: SafeMessageConfirmation) -> str:
        return SafeSignatureType(obj.signature_type).name


class SafeMessageResponseSerializer(serializers.Serializer):
    created = serializers.DateTimeField()
    modified = serializers.DateTimeField()
    safe = eth_serializers.EthereumAddressField()
    message_hash = eth_serializers.Sha3HashField()
    message = serializers.JSONField()
    proposed_by = eth_serializers.EthereumAddressField()
    safe_app_id = serializers.IntegerField()
    confirmations = serializers.SerializerMethodField()
    prepared_signature = serializers.SerializerMethodField()
    prepared_signature_eip1271 = serializers.SerializerMethodField()
    origin = serializers.SerializerMethodField()

    def get_confirmations(self, obj: SafeMessage) -> dict[str, Any]:
        """
        Serialize the confirmations of the message.

        :param obj: SafeMessage instance
        :return: Serialized queryset
        """
        return SafeMessageConfirmationResponseSerializer(
            obj.confirmations, many=True
        ).data

    def get_prepared_signature(self, obj: SafeMessage) -> str | None:
        """
        Build the signature sorted by owner.

        Note: this is a raw concatenation of per-owner confirmations and is only directly
        usable when every confirmation is an EOA signature. For messages with ``CONTRACT_SIGNATURE``
        confirmations (nested EIP-1271) use ``preparedSignatureEip1271`` instead.

        :param obj: SafeMessage instance
        :return: Serialized queryset
        """
        signature = HexBytes(obj.build_signature())
        return to_0x_hex_str(HexBytes(signature)) if signature else None

    def get_prepared_signature_eip1271(self, obj: SafeMessage) -> str | None:
        """
        Build a single EIP-1271 signature of the Safe.

        It is ready to be consumed as a ``SafeSignature`` whose owner is ``obj.safe``
        (e.g. for ``/api/v2/delegates/`` when the delegator is a Safe). Handles both
        EOA-only and ``CONTRACT_SIGNATURE`` confirmations, including nested ones.

        :param obj: SafeMessage instance
        :return: Hex-encoded signature, or ``None`` if there are no parseable confirmations yet
        """
        signature = obj.build_eip1271_signature()
        return to_0x_hex_str(HexBytes(signature)) if signature else None

    def get_origin(self, obj: SafeMessage) -> str:
        return obj.origin if isinstance(obj.origin, str) else json.dumps(obj.origin)
