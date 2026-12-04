# SPDX-License-Identifier: FSL-1.1-MIT
import logging
from dataclasses import dataclass, replace
from datetime import datetime

from django.conf import settings

from eth_abi.exceptions import DecodingError
from eth_typing import ChecksumAddress
from eth_utils import event_abi_to_log_topic
from hexbytes import HexBytes
from safe_eth.eth import EthereumClient, get_auto_ethereum_client
from safe_eth.eth.contracts import (
    get_cpk_factory_contract,
    get_proxy_factory_V1_3_0_contract,
    get_proxy_factory_V1_4_1_contract,
    get_proxy_factory_V1_5_0_contract,
)
from safe_eth.safe import Safe
from safe_eth.safe.exceptions import CannotRetrieveSafeInfoException
from safe_eth.safe.multi_send import MultiSend
from safe_eth.safe.safe import SafeInfo
from web3 import Web3
from web3.exceptions import Web3RPCError

from safe_transaction_service.account_abstraction import models as aa_models
from safe_transaction_service.utils.abis.gelato import gelato_relay_1_balance_v2_abi
from safe_transaction_service.utils.abis.rhinestone import (
    RHINESTONE_SAFE_RELAY_EXECUTOR_ADDRESSES,
    rhinestone_safe_relay_executor_abi,
)

from ..exceptions import (
    CannotGetSafeInfoFromBlockchain,
    CannotGetSafeInfoFromDB,
    NodeConnectionException,
)
from ..models import (
    EthereumTx,
    InternalTx,
    InternalTxType,
    SafeLastStatus,
    SafeMasterCopy,
)

logger = logging.getLogger(__name__)

EthereumAddress = str


@dataclass
class SafeCreationInfo:
    created: datetime
    creator: EthereumAddress
    factory_address: EthereumAddress
    master_copy: EthereumAddress | None
    setup_data: bytes | None
    salt_nonce: int | None
    transaction_hash: str
    user_operation: aa_models.UserOperation | None


@dataclass
class ProxyCreationData:
    singleton: ChecksumAddress
    initializer: bytes
    salt_nonce: int | None


class SafeServiceProvider:
    def __new__(cls):
        if not hasattr(cls, "instance"):
            ethereum_client = get_auto_ethereum_client()
            ethereum_tracing_client = (
                EthereumClient(settings.ETHEREUM_TRACING_NODE_URL)
                if settings.ETHEREUM_TRACING_NODE_URL
                else None
            )
            cls.instance = SafeService(ethereum_client, ethereum_tracing_client)
        return cls.instance

    @classmethod
    def del_singleton(cls):
        if hasattr(cls, "instance"):
            del cls.instance


class SafeService:
    def __init__(
        self,
        ethereum_client: EthereumClient,
        ethereum_tracing_client: EthereumClient | None,
    ):
        """
        Set up the Safe service.

        :param ethereum_client: Used for regular RPC calls
        :param ethereum_tracing_client: Used for RPC calls requiring trace methods. It's required to get
            next or previous traces for a given `InternalTx` if not found on database
        """
        self.ethereum_client = ethereum_client
        self.ethereum_tracing_client = ethereum_tracing_client
        dummy_w3 = Web3()  # Not needed, just used to decode contracts
        self.proxy_factory_v1_5_0_contract = get_proxy_factory_V1_5_0_contract(dummy_w3)
        self.proxy_factory_v1_4_1_contract = get_proxy_factory_V1_4_1_contract(dummy_w3)
        self.proxy_factory_v1_3_0_contract = get_proxy_factory_V1_3_0_contract(dummy_w3)
        self.cpk_proxy_factory_contract = get_cpk_factory_contract(dummy_w3)
        self.gelato_relay_1_balance_v2_contract = dummy_w3.eth.contract(
            abi=gelato_relay_1_balance_v2_abi
        )
        self.rhinestone_safe_relay_executor_contract = dummy_w3.eth.contract(
            abi=rhinestone_safe_relay_executor_abi
        )
        # Relayers wrapping the creation call, with the name of the parameter holding the forwarded calldata
        # and the relayer addresses (`None` if the function selector is specific enough).
        # Creation data is decoded at read time from the stored transaction, so entries must be kept
        # for as long as Safes created through that relayer exist (Gelato is deprecated but still needed)
        self.relay_contracts = (
            (self.gelato_relay_1_balance_v2_contract, "_data", None),
            (
                self.rhinestone_safe_relay_executor_contract,
                "data",
                RHINESTONE_SAFE_RELAY_EXECUTOR_ADDRESSES,
            ),
        )
        self.proxy_creation_event_topic = event_abi_to_log_topic(
            self.proxy_factory_v1_4_1_contract.events.ProxyCreation().abi
        )

    def get_safe_creation_info(
        self, safe_address: ChecksumAddress
    ) -> SafeCreationInfo | None:
        """
        Get the creation info of a Safe.

        :param safe_address:
        :return: SafeCreation info for the provided ``safe_address``
        """
        try:
            # Get first the actual creation transaction for the safe
            creation_internal_tx = (
                InternalTx.objects.filter(
                    ethereum_tx__status=1,  # Ignore Internal Transactions for failed Transactions
                    tx_type=InternalTxType.CREATE.value,
                    contract_address=safe_address,
                )
                .select_related("ethereum_tx__block")
                .get()
            )
            creation_ethereum_tx = creation_internal_tx.ethereum_tx

            created_time = creation_ethereum_tx.block.timestamp

            # Get the parent trace for the creation
            # For L2s, `ProxyCreation` event is used to emulate the trace
            parent_internal_tx = self._get_parent_internal_tx(creation_internal_tx)

            creator = (parent_internal_tx or creation_ethereum_tx)._from
            proxy_factory = creation_internal_tx._from

            singleton: str | None = None
            initializer: bytes | None = None
            salt_nonce: int | None = None

            # For L2s, as traces are "simulated", they don't hold `data` and creation ethereum_tx must be used
            data_tx = parent_internal_tx if parent_internal_tx else creation_ethereum_tx

            # A regular ether transfer could trigger a Safe deployment, so it's not guaranteed that there will be
            # ``data`` for the transaction
            proxy_creation_data = (
                self._process_creation_data(
                    safe_address,
                    HexBytes(data_tx.data),
                    creation_ethereum_tx,
                    data_tx.to,
                )
                if data_tx.data
                else None
            )

            if proxy_creation_data:
                singleton = proxy_creation_data.singleton
                initializer = proxy_creation_data.initializer
                salt_nonce = proxy_creation_data.salt_nonce
            if not (singleton and initializer) and (
                setup_internal_tx := self._get_next_internal_tx(creation_internal_tx)
            ):
                singleton = setup_internal_tx.to
                initializer = setup_internal_tx.data
        except InternalTx.DoesNotExist:
            return None
        except OSError as exc:
            raise NodeConnectionException from exc

        user_operation = (
            aa_models.UserOperation.objects.filter(
                ethereum_tx=creation_ethereum_tx,
                sender=safe_address,
            )
            .exclude(init_code=None)
            .select_related("receipt", "safe_operation")
            .prefetch_related("safe_operation__confirmations")
            .first()
        )
        return SafeCreationInfo(
            created_time,
            creator,
            proxy_factory,
            singleton,
            initializer,
            salt_nonce,
            creation_internal_tx.ethereum_tx_id,
            user_operation,
        )

    def get_safe_info(self, safe_address: ChecksumAddress) -> SafeInfo:
        """
        Get the ``SafeInfo`` of a Safe.

        :param safe_address:
        :return: SafeInfo for the provided `safe_address`. First tries database, if not
            found or if `nonce=0` it will try blockchain
        :raises: CannotGetSafeInfoFromBlockchain
        """
        try:
            safe_info = self.get_safe_info_from_db(safe_address)
            if safe_info.nonce == 0:
                # This works for:
                # - Not indexed Safes
                # - Not L2 Safes on L2 networks
                raise CannotGetSafeInfoFromDB
            return safe_info
        except CannotGetSafeInfoFromDB:
            return self.get_safe_info_from_blockchain(safe_address)

    def get_safe_info_from_blockchain(self, safe_address: ChecksumAddress) -> SafeInfo:
        """
        Get the ``SafeInfo`` of a Safe from the blockchain.

        :param safe_address:
        :return: SafeInfo from blockchain
        """
        try:
            safe = Safe(safe_address, self.ethereum_client)
            safe_info = safe.retrieve_all_info()
            # Return same master copy information than the db method
            db_version = SafeMasterCopy.objects.get_version_for_address(
                safe_info.master_copy
            )
            if db_version:
                return replace(
                    safe_info,
                    version=db_version,
                )
            else:
                return safe_info
        except OSError as exc:
            raise NodeConnectionException from exc
        except CannotRetrieveSafeInfoException as exc:
            raise CannotGetSafeInfoFromBlockchain(safe_address) from exc

    def get_safe_info_from_db(self, safe_address: ChecksumAddress) -> SafeInfo:
        try:
            return SafeLastStatus.objects.get_or_generate(safe_address).get_safe_info()
        except SafeLastStatus.DoesNotExist as exc:
            raise CannotGetSafeInfoFromDB(safe_address) from exc

    def _process_creation_data(
        self,
        safe_address: ChecksumAddress,
        data: bytes,
        ethereum_tx: EthereumTx,
        to: ChecksumAddress | None,
    ) -> ProxyCreationData | None:
        """
        Process creation data and return the proper one for the provided Safe.

        For L2s multiple deployments can be present in the data, so we need to check
        the events and match them with the decoded data.

        :param safe_address:
        :param data: creation calldata, could hold more than one deployment (`MultiSend`, relayers...)
        :param ethereum_tx: holds the `ProxyCreation` logs
        :param to: contract called with `data`, used to detect relayers
        :return: ProxyCreationData for the provided Safe
        """
        proxy_creation_data_list = self._decode_creation_data(data, to)

        if not proxy_creation_data_list:
            return None

        if len(proxy_creation_data_list) == 1:
            return proxy_creation_data_list[0]

        # If there are more than one deployment, we need to know which one is the one we need
        deployed_safes = ethereum_tx.get_deployed_proxies_from_logs()
        if len(deployed_safes) == len(proxy_creation_data_list):
            for deployed_safe, proxy_creation_data in zip(
                deployed_safes, proxy_creation_data_list, strict=False
            ):
                if safe_address == deployed_safe:
                    return proxy_creation_data

        logger.warning(
            "[%s] Proxy creation data is not matching the proxies deployed %s",
            safe_address,
            deployed_safes,
        )
        return None

    def _decode_creation_data(
        self, data: bytes, to: ChecksumAddress | None = None
    ) -> list[ProxyCreationData]:
        """
        Decode creation data for Safe ProxyFactory deployments.

        For L1 networks the trace is present, so no need for `MultiSend` or relayer decoding. At much one
        `ProxyCreationData` will be returned.

        For L2 networks the data for the whole transaction will be decoded, so an approximation must
        be done to find the function parameters. There could be more than one `ProxyCreationData` when
        deploying Safes via contracts like `MultiSend`. `MultiSend`, `Gelato Relay` and Rhinestone
        `SafeRelayExecutor` transactions are supported.

        :param data:
        :param to: contract called with `data`, used to detect relayers
        :return: `ProxyCreationData`, `None` if it cannot be decoded
        """
        if not data:
            return []

        # Try to unwrap a relayer call (Gelato, Rhinestone). Relayer must be the first call
        data = self._decode_relay(data, to)

        # Try to decode using MultiSend. If not, take the original data
        multisend_data = [
            multisend_tx.data for multisend_tx in MultiSend.from_transaction_data(data)
        ] or [data]
        results = []
        for data in multisend_data:
            result = self._decode_proxy_factory(data) or self._decode_cpk_proxy_factory(
                data
            )
            if result:
                results.append(result)
        return results

    def _decode_relay(self, data: bytes, to: ChecksumAddress | None) -> bytes:
        """
        Try to unwrap the calldata forwarded by a supported relayer.

        Supported relayers:

        - Gelato Relay 1Balance V2 ``sponsoredCallV2(_target, _data, ...)``
        - Rhinestone ``SafeRelayExecutor.execute(id, target, data)``, only when `to` is the Rhinestone contract,
          as ``execute(uint256,address,bytes)`` is a generic selector used by other contracts

        The forwarded calldata is not validated here, the following `MultiSend`/`ProxyFactory` decoding
        will discard anything that is not a Safe creation.

        :param data:
        :param to: contract called with `data`
        :return: Forwarded `data` if a relayer is detected, original `data` otherwise
        """
        for relay_contract, data_parameter, relay_addresses in self.relay_contracts:
            try:
                _, decoded_relay_data = relay_contract.decode_function_input(data)
            except ValueError, DecodingError:
                # `ValueError` if the selector does not match, `DecodingError` if it matches but the payload
                # has a different shape
                continue

            if relay_addresses is not None and to not in relay_addresses:
                # Surfaces a relayer redeployment on a new address
                logger.warning(
                    "[%s] Relayer selector matched on an unknown relayer address",
                    to,
                )
                continue

            return HexBytes(decoded_relay_data[data_parameter])
        return data

    def _decode_proxy_factory(self, data: bytes) -> ProxyCreationData | None:
        """
        Decode contract creation function for Safe ProxyFactory 1.3.0, 1.4.1 and 1.5.0 deployments.

        1.5.0 adds ``createProxyWithNonceL2`` and ``createChainSpecificProxyWithNonceL2``, only decodable
        with the 1.5.0 ABI. The legacy ``createProxyWithNonce`` keeps the same signature across versions.

        :param data:
        :return: `ProxyCreationData`, `None` if it cannot be decoded
        """
        if not data:
            return None

        data_decoded = None
        for proxy_factory_contract in (
            self.proxy_factory_v1_3_0_contract,
            self.proxy_factory_v1_4_1_contract,
            self.proxy_factory_v1_5_0_contract,
        ):
            try:
                _, data_decoded = proxy_factory_contract.decode_function_input(data)
                break
            except ValueError, DecodingError:
                continue

        if data_decoded is None:
            return None

        singleton = (
            data_decoded.get("masterCopy")
            or data_decoded.get("_mastercopy")
            or data_decoded.get("_singleton")
            or data_decoded.get("singleton")
        )
        initializer = data_decoded.get("data") or data_decoded.get("initializer")
        salt_nonce = data_decoded.get("saltNonce")
        if singleton is not None and initializer is not None:
            return ProxyCreationData(singleton, initializer, salt_nonce)

        logger.error("Problem decoding proxy factory, data_decoded=%s", data_decoded)
        return None

    def _decode_cpk_proxy_factory(self, data: bytes) -> ProxyCreationData | None:
        """
        Decode contract creation function for Safe Contract Proxy Kit Safe deployments.

        The function is different from the regular ProxyFactory

        More info: https://github.com/5afe/contract-proxy-kit

        :param data:
        :return: `ProxyCreationData`, `None` if it cannot be decoded
        """
        if not data:
            return None
        try:
            _, data_decoded = self.cpk_proxy_factory_contract.decode_function_input(
                data
            )
            master_copy = data_decoded.get("masterCopy")
            setup_data = data_decoded.get("data")
            salt_nonce = data_decoded.get("saltNonce")
            return ProxyCreationData(master_copy, setup_data, salt_nonce)
        except ValueError, DecodingError:
            return None

    def _get_next_internal_tx(self, internal_tx: InternalTx) -> InternalTx | None:
        if child_trace := internal_tx.get_child(0):
            return child_trace
        if not self.ethereum_tracing_client:
            return None
        try:
            next_traces = self.ethereum_tracing_client.tracing.get_next_traces(
                internal_tx.ethereum_tx_id,
                internal_tx.trace_address_as_list,
                remove_calls=True,
            )
            return next_traces and InternalTx.objects.build_from_trace(
                next_traces[0], internal_tx.ethereum_tx
            )
        except ValueError, Web3RPCError:
            return None

    def _get_parent_internal_tx(self, internal_tx: InternalTx) -> InternalTx | None:
        if parent_trace := internal_tx.get_parent():
            return parent_trace
        if not self.ethereum_tracing_client:
            return None
        try:
            previous_trace = self.ethereum_tracing_client.tracing.get_previous_trace(
                internal_tx.ethereum_tx_id,
                internal_tx.trace_address_as_list,
                skip_delegate_calls=True,
            )
            return previous_trace and InternalTx.objects.build_from_trace(
                previous_trace, internal_tx.ethereum_tx
            )
        except ValueError, Web3RPCError:
            return None
