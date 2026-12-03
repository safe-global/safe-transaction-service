# SPDX-License-Identifier: FSL-1.1-MIT
import re
import time

from eth_typing import ChecksumAddress, Hash32, HexStr
from eth_utils import keccak
from hexbytes import HexBytes
from safe_eth.eth.eip712 import eip712_encode, eip712_encode_hash
from safe_eth.eth.utils import fast_keccak

from safe_transaction_service.history.models import TransferDict
from safe_transaction_service.tokens.models import Token


class TemporarySignatureHelper:
    @classmethod
    def calculate_totp(
        cls, totp_tx: int = 3600, totp_t0: int = 0, previous: bool = False
    ) -> int:
        """
        https://en.wikipedia.org/wiki/Time-based_One-time_Password_algorithm.

        :param totp_tx: the Unix time from which to start counting time steps (default is 0)
        :param totp_t0: an interval which will be used to calculate the value of the
            counter CT (default is 3600 seconds).
        :param previous: Calculate totp for the previous interval
        :return: totp
        """
        if previous:
            totp_t0 += totp_tx  # Allow previous interval

        return int((time.time() - totp_t0) // totp_tx)


class DeleteMultisigTxSignatureHelper(TemporarySignatureHelper):
    @classmethod
    def calculate_hash(
        cls,
        safe_address: ChecksumAddress,
        safe_tx_hash: HexStr,
        chain_id: int,
        previous_totp: bool = False,
    ) -> Hash32:
        """
        Build a EIP712 object and calculate its hash.

        :param safe_address:
        :param safe_tx_hash:
        :param chain_id:
        :param previous_totp:
        :return: Hash for the EIP712 generated object from the provided parameters
        """
        totp = cls.calculate_totp(previous=previous_totp)

        payload = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "DeleteRequest": [
                    {"name": "safeTxHash", "type": "bytes32"},
                    {"name": "totp", "type": "uint256"},
                ],
            },
            "primaryType": "DeleteRequest",
            "domain": {
                "name": "Safe Transaction Service",
                "version": "1.0",
                "chainId": chain_id,
                "verifyingContract": safe_address,
            },
            "message": {
                "safeTxHash": safe_tx_hash,
                "totp": totp,
            },
        }

        return eip712_encode_hash(payload)


class DelegateSignatureHelperV2(TemporarySignatureHelper):
    @classmethod
    def calculate_hash_and_preimage(
        cls,
        delegate_address: ChecksumAddress,
        chain_id: int | None,
        previous_totp: bool = False,
    ) -> tuple[Hash32, bytes]:
        """
        Build a EIP712 object and calculate its hash.

        :param delegate_address:
        :param chain_id:
        :param previous_totp: if true calculate previous totp interval
        :return: Hash for the EIP712 generated object from the provided parameters with the preimage
        """
        totp = cls.calculate_totp(previous=previous_totp)

        payload = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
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
            },
            "message": {
                "delegateAddress": delegate_address,
                "totp": totp,
            },
        }

        if chain_id:
            payload["types"]["EIP712Domain"].append(
                {"name": "chainId", "type": "uint256"}
            )
            payload["domain"]["chainId"] = chain_id

        preimage = b"".join(eip712_encode(payload))
        return fast_keccak(preimage), preimage


def build_transfer_unique_id(
    transaction_hash: bytes,
    log_index: int | None = None,
    trace_address: str | None = None,
) -> str:
    """
    Build the unique transfer id shared by the API and the queue events, so the format is defined in a single place.

    Token transfers (ERC20/ERC721) are identified as ``e`` + transaction_hash + log_index.
    Ether transfers (internal txs) are identified as ``i`` + transaction_hash + trace_address.

    :param transaction_hash: transaction hash, as bytes
    :param log_index: log index, set for token transfers
    :param trace_address: trace address, set for ether transfers
    :return: unique transfer id
    :raises ValueError: if not exactly one of ``log_index`` / ``trace_address`` is provided
    """
    if (log_index is None) == (trace_address is None):
        raise ValueError(
            "Exactly one of log_index (token transfers) or trace_address "
            "(ether transfers) must be provided"
        )
    tx_hash = bytes(HexBytes(transaction_hash)).hex()
    if trace_address is not None:
        return f"i{tx_hash}{trace_address}"
    return f"e{tx_hash}{log_index}"


def is_valid_unique_transfer_id(unique_transfer_id: str) -> bool:
    """
    Check if transfer_id starts with 'e' or 'i' followed by keccak256 and ended by digits or digits separated by commas.

    :param unique_transfer_id:
    :return: ``True`` for a valid ``unique_transfer_id``, ``False`` otherwise
    """
    token_transfer_id_pattern = r"^(e)([a-fA-F0-9]{64})(\d+)"
    internal_transfer_id_pattern = r"^(i)([a-fA-F0-9]{64})(\d*)(,\d+)*"

    return bool(
        re.fullmatch(token_transfer_id_pattern, unique_transfer_id)
        or re.fullmatch(internal_transfer_id_pattern, unique_transfer_id)
    )


def add_tokens_to_transfers(transfers: TransferDict) -> TransferDict:
    """
    Add tokens to transfer if is a token transfer.

    :param transfers:
    :return: transfers with tokens
    """
    tokens = {
        token.address: token
        for token in Token.objects.filter(
            address__in={
                transfer["token_address"]
                for transfer in transfers
                if transfer["token_address"]
            }
        )
    }
    for transfer in transfers:
        transfer["token"] = tokens.get(transfer["token_address"])
    return transfers


# Deprecated ---------------------------------------------------------------


class DelegateSignatureHelper(TemporarySignatureHelper):
    """
    Delegate signature helper.

    .. deprecated:: 4.38.0
       Deprecated in favour of DelegateSignatureHelperV2
    """

    @classmethod
    def calculate_hash(
        cls,
        address: ChecksumAddress,
        eth_sign: bool = False,
        previous_totp: bool = False,
    ) -> bytes:
        totp = cls.calculate_totp(previous=previous_totp)
        message = address + str(totp)
        if eth_sign:
            return keccak(
                text="\x19Ethereum Signed Message:\n" + str(len(message)) + message
            )
        else:
            return keccak(text=message)

    @classmethod
    def calculate_all_possible_hashes(cls, delegate: ChecksumAddress) -> list[bytes]:
        return [
            cls.calculate_hash(delegate),
            cls.calculate_hash(delegate, eth_sign=True),
            cls.calculate_hash(delegate, previous_totp=True),
            cls.calculate_hash(delegate, eth_sign=True, previous_totp=True),
        ]
