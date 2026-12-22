# SPDX-License-Identifier: FSL-1.1-MIT
from typing import Any

from eth_abi.exceptions import DecodingError
from eth_account.messages import encode_defunct
from eth_typing import ChecksumAddress, Hash32
from packaging.version import Version
from safe_eth.eth import get_auto_ethereum_client
from safe_eth.eth.eip712 import eip712_encode
from safe_eth.safe import Safe
from web3.exceptions import (
    BadFunctionCallOutput,
    ContractLogicError,
    MismatchedABI,
    Web3Exception,
)

from safe_transaction_service.history.exceptions import NodeConnectionException
from safe_transaction_service.history.models import SafeLastStatus, SafeMasterCopy


def encode_eip191_message(message: str) -> bytes:
    signable_message = encode_defunct(text=message)
    return (
        b"\x19"
        + signable_message.version
        + signable_message.header
        + signable_message.body
    )


def encode_eip712_message(message: dict[str, Any]) -> bytes:
    return b"".join(eip712_encode(message))


def get_message_encoded(message: str | dict[str, Any]) -> bytes:
    return (
        encode_eip191_message(message)
        if isinstance(message, str)
        else encode_eip712_message(message)
    )


class SafeDomainSeparatorNotAvailable(ValueError):
    pass


def get_indexed_safe_version(safe_address: ChecksumAddress) -> str | None:
    """
    Get the version of the Safe singleton from the indexed data, without RPC calls.

    :return: version, or ``None`` if the Safe or its singleton are not indexed
    """
    safe_master_copy_address = (
        SafeLastStatus.objects.filter(address=safe_address)
        .values_list("master_copy", flat=True)
        .first()
    )
    if not safe_master_copy_address:
        return None
    version = SafeMasterCopy.objects.get_version_for_address(safe_master_copy_address)
    # L2 singletons are stored as ``<version>+L2``, safe-eth-py only knows ``<version>``
    return Version(version).base_version if version else None


def get_safe_message_hash_and_preimage_for_message(
    safe_address: ChecksumAddress, message: bytes
) -> tuple[Hash32, bytes]:
    """
    Get the Safe message hash and its preimage for a message.

    :raises SafeDomainSeparatorNotAvailable: if ``safe_address`` is not a Safe,
        or is a Safe without ``domainSeparator`` (< v1.0.0)
    :raises NodeConnectionException: if ``domainSeparator`` could not be retrieved
        because of a node error
    """
    safe = Safe(
        safe_address,
        get_auto_ethereum_client(),
        version=get_indexed_safe_version(safe_address),
    )
    node_error_message = f"Cannot retrieve domainSeparator for Safe {safe_address}"
    try:
        if safe.domain_separator is None:
            # safe-eth-py returns ``None`` both for a missing ``domainSeparator`` and
            # for node errors, call it again to tell them apart
            safe.retrieve_domain_separator()
            raise NodeConnectionException(node_error_message)
    except (
        BadFunctionCallOutput,
        ContractLogicError,
        DecodingError,
        MismatchedABI,
    ) as exc:
        raise SafeDomainSeparatorNotAvailable(safe_address) from exc
    except NodeConnectionException:
        raise
    except (Web3Exception, OSError) as exc:
        raise NodeConnectionException(node_error_message) from exc
    return safe.get_message_hash_and_preimage(message)
