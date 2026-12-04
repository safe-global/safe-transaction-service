# SPDX-License-Identifier: FSL-1.1-MIT
import base64
import dataclasses
import json
import logging
import operator
import random
from collections.abc import Sequence
from typing import Any
from urllib.parse import urljoin

from django.conf import settings
from django.core.cache import cache as django_cache

import gevent
import requests
from cache_memoize import cache_memoize
from cachetools import TTLCache, cachedmethod
from eth_typing import ChecksumAddress
from redis import Redis
from safe_eth.eth import EthereumClient, EthereumNetwork, get_auto_ethereum_client
from safe_eth.eth.clients import EnsClient
from urllib3.exceptions import LocationValueError

from safe_transaction_service.tokens.constants import (
    CRYPTO_KITTIES_CONTRACT_ADDRESSES,
    ENS_CONTRACTS_WITH_TLD,
)
from safe_transaction_service.tokens.models import Token
from safe_transaction_service.utils.public_https_session import (
    NonPublicAddressError,
    build_public_https_session,
)
from safe_transaction_service.utils.redis import get_redis
from safe_transaction_service.utils.utils import chunks

from ..exceptions import NodeConnectionException
from ..models import ERC721Transfer

logger = logging.getLogger(__name__)


class CollectiblesServiceException(Exception):
    pass


class MetadataRetrievalException(CollectiblesServiceException):
    pass


class MetadataRetrievalExceptionTimeout(CollectiblesServiceException):
    pass


def ipfs_to_http(uri: str | None) -> str | None:
    """
    Point an ``ipfs://`` uri to the IPFS gateway.

    :return: ``uri`` with ``ipfs://`` pointing to the IPFS gateway, or ``None``
        if the ``ipfs://`` uri cannot be parsed
    """
    if uri and uri.startswith("ipfs://"):
        uri = uri.replace("ipfs://ipfs/", "ipfs://")
        try:
            return urljoin(
                settings.IPFS_GATEWAY, uri.replace("ipfs://", "", 1)
            )  # Use ipfs gateway
        except ValueError:
            return None
    return uri


@dataclasses.dataclass
class Erc721InfoWithLogo:
    """ERC721 info from Blockchain."""

    address: str
    name: str
    symbol: str
    logo_uri: str

    @classmethod
    def from_token(cls, token: Token):
        return cls(
            token.address,
            token.name,
            token.symbol,
            token.get_full_logo_uri(),
        )


@dataclasses.dataclass
class Collectible:
    """Collectible built from ERC721InfoWithLogo."""

    token_name: str
    token_symbol: str
    logo_uri: str
    address: str
    id: int
    uri: str


@dataclasses.dataclass
class CollectibleWithMetadata(Collectible):
    """Collectible with metadata parsed if possible."""

    metadata: dict[str, Any]
    name: str | None = dataclasses.field(init=False)
    description: str | None = dataclasses.field(init=False)
    image_uri: str | None = dataclasses.field(init=False)

    def get_name(self) -> str | None:
        if self.metadata:
            for key in ("name",):
                if key in self.metadata:
                    return self.metadata[key]
        return None

    def get_description(self) -> str | None:
        if self.metadata:
            for key in ("description",):
                if key in self.metadata:
                    return self.metadata[key]
        return None

    def get_metadata_image(self) -> str | None:
        if not self.metadata:
            return None

        for key in ("image", "image_url", "image_uri", "imageUri", "imageUrl"):
            if isinstance(image := self.metadata.get(key), str):
                return image

        for key, value in self.metadata.items():
            if (
                key.lower().startswith("image")
                and isinstance(value, str)
                and value.startswith("http")
            ):
                return value
        return None

    def __post_init__(self):
        self.name = self.get_name()
        self.description = self.get_description()
        self.image_uri = ipfs_to_http(self.get_metadata_image())


class CollectiblesServiceProvider:
    def __new__(cls):
        if not hasattr(cls, "instance"):
            cls.instance = CollectiblesService(get_auto_ethereum_client(), get_redis())

        return cls.instance

    @classmethod
    def del_singleton(cls):
        if hasattr(cls, "instance"):
            del cls.instance


class CollectiblesService:
    METADATA_MAX_CONTENT_LENGTH = int(
        0.2 * 1024 * 1024
    )  # 0.2Mb is the maximum metadata size allowed
    COLLECTIBLE_EXPIRATION = 60 * 60 * 24 * 2  # Keep collectibles by 2 days in cache
    TOKEN_EXPIRATION = 60 * 60
    METADATA_MAX_REDIRECTS = 3

    def __init__(self, ethereum_client: EthereumClient, redis: Redis):
        self.ethereum_client = ethereum_client
        self.ethereum_network = ethereum_client.get_network()
        self.redis = redis
        self.metadata_https_session = build_public_https_session(
            max_redirects=self.METADATA_MAX_REDIRECTS,
            trusted_url_prefixes=[settings.IPFS_GATEWAY],
        )

        base_url = settings.ENS_SUBGRAPH_URL
        api_key = settings.ENS_SUBGRAPH_API_KEY
        subgraph_id = settings.ENS_SUBGRAPH_ID

        # If the ENS subgraph is configured, always use it
        if base_url and api_key and subgraph_id:
            config = EnsClient.SubgraphConfig(
                base_url=base_url,
                api_key=api_key,
                subgraph_id=subgraph_id,
            )
        # Else, provide fallback for Sepolia, Holesky or empty configuration.
        else:
            logger.warning(
                "Using fallback EnsClient configuration. This configuration is not suitable for production and it is "
                "recommended to setup a Subgraph API key. Mandatory for networks other than Sepolia or Holesky."
                "See https://docs.ens.domains/web/subgraph"
            )
            config = self.fallback_ens_client()

        self.ens_service: EnsClient = EnsClient(config=config)

        self.cache_token_info: TTLCache[ChecksumAddress, Erc721InfoWithLogo] = TTLCache(
            maxsize=4096, ttl=self.TOKEN_EXPIRATION
        )
        self.ens_image_url = settings.TOKENS_ENS_IMAGE_URL

    def fallback_ens_client(self) -> EnsClient.Config:
        if self.ethereum_network == EthereumNetwork.SEPOLIA:
            return EnsClient.Config(
                "https://api.studio.thegraph.com/query/49574/enssepolia/version/latest",
            )
        elif self.ethereum_network == EthereumNetwork.HOLESKY:
            return EnsClient.Config(
                "https://api.studio.thegraph.com/query/49574/ensholesky/version/latest",
            )
        else:
            logger.warning(
                "No fallback Ens Client configuration for network=%s available",
                self.ethereum_network,
            )
            return EnsClient.Config("")

    def get_metadata_cache_key(self, address: str, token_id: int):
        return f"metadata:{address}:{token_id}"

    def _decode_base64_uri(self, uri: str) -> dict[str, Any] | None:
        """
        Decode data:application/json;base64 uris.

        :param uri: Base64 uri
        :return: `Dict` if `base 64 json` is valid, `None` otherwise
        """
        pattern = "data:application/json;base64,"

        if uri and uri.startswith(pattern):
            try:
                return json.loads(base64.b64decode(uri[len(pattern) :]))
            except ValueError:
                # b64decode can raise ValueError and binascii.Error (inherits from ValueError)
                # json.loads can raise a JSONDecodeError (inherits from ValueError)
                return None
        return None

    def _retrieve_metadata_from_uri(self, uri: str) -> Any:
        """
        Get metadata from URI.

        IPFS, HTTPS, and BASE64/JSON are supported. Plain HTTP is only allowed for the
        configured IPFS gateway.

        :param uri: Metadata URI, like https://example.org/token/3 or ipfs://<keccak256>
        :return: Metadata as a decoded json
        """
        if not uri:
            raise MetadataRetrievalException("Empty URI")

        # Check base64
        if base_64_decoded := self._decode_base64_uri(uri):
            return base_64_decoded

        if not (fetch_uri := ipfs_to_http(uri)):
            raise MetadataRetrievalException(uri)
        uri = fetch_uri

        try:
            logger.debug("Getting metadata for uri=%s", uri)
            with self.metadata_https_session.get(
                uri, timeout=10, stream=True
            ) as response:
                if not response.ok:
                    logger.debug("Cannot get metadata for uri=%s", uri)
                    raise MetadataRetrievalException(uri)

                content_length = response.headers.get("content-length", 0)
                content_type = response.headers.get("content-type", "")
                if int(content_length) > self.METADATA_MAX_CONTENT_LENGTH:
                    raise MetadataRetrievalException(
                        f"Content-length={content_length} for uri={uri} is too big"
                    )

                if "application/json" not in content_type:
                    raise MetadataRetrievalException(
                        f"Content-type={content_type} for uri={uri} is not valid, "
                        f'expected "application/json"'
                    )

                logger.debug("Got metadata for uri=%s", uri)

                # Some requests don't provide `Content-Length` on the headers
                if len(response.content) > self.METADATA_MAX_CONTENT_LENGTH:
                    raise MetadataRetrievalException(
                        f"Retrieved content for uri={uri} is too big"
                    )

                return response.json()
        except (
            NonPublicAddressError,
            requests.TooManyRedirects,
            requests.exceptions.InvalidSchema,
            requests.exceptions.InvalidURL,
            requests.exceptions.MissingSchema,
            LocationValueError,
        ) as e:
            raise MetadataRetrievalException(f"{uri}: {e}") from e
        except (OSError, ValueError) as e:
            raise MetadataRetrievalExceptionTimeout(uri) from e

    def build_collectible(
        self,
        token_info: Erc721InfoWithLogo | None,
        token_address: ChecksumAddress,
        token_id: int,
        token_metadata_uri: str | None,
    ) -> Collectible:
        """
        Build a collectible from the input parameters.

        :param token_info: information of collectible like name, symbol...
        :param token_address:
        :param token_id:
        :param token_metadata_uri:
        """
        if not token_metadata_uri:
            if token_address in CRYPTO_KITTIES_CONTRACT_ADDRESSES:
                token_metadata_uri = f"https://api.cryptokitties.co/kitties/{token_id}"
            else:
                logger.info(
                    "Not available token_uri to retrieve metadata for ERC721 token=%s with token-id=%d",
                    token_address,
                    token_id,
                )
        name = token_info.name if token_info else ""
        symbol = token_info.symbol if token_info else ""
        logo_uri = token_info.logo_uri if token_info else ""
        return Collectible(
            name, symbol, logo_uri, token_address, token_id, token_metadata_uri
        )

    def get_metadata(self, collectible: Collectible | CollectibleWithMetadata) -> Any:
        """
        Return metadata for a collectible.

        :param collectible:
        """
        if not settings.COLLECTIBLES_ENABLE_DOWNLOAD_METADATA:
            logger.warning("Downloading collectibles metadata is disabled")
            return None
        if tld := ENS_CONTRACTS_WITH_TLD.get(
            collectible.address
        ):  # Special case for ENS
            label_name = self.ens_service.query_by_domain_hash(collectible.id)
            return {
                "name": f"{label_name}.{tld}" if label_name else f".{tld}",
                "description": ("" if label_name else "Unknown ")
                + f".{tld} ENS Domain",
                "image": self.ens_image_url,
            }

        return self._retrieve_metadata_from_uri(collectible.uri)

    def get_collectibles(
        self,
        safe_address: ChecksumAddress,
        only_trusted: bool = False,
        exclude_spam: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[Collectible], int]:
        """
        Get the collectibles of a Safe.

        :param safe_address:
        :param only_trusted: If True, return balance only for trusted tokens
        :param exclude_spam: If True, exclude spam tokens
        :param limit: page size
        :param offset: page position
        :return: Collectibles (using the owner, addresses and the token_ids) and count (total of collectibles)
        """
        # Cache based on the number of erc721 events
        number_erc721_events = ERC721Transfer.objects.to_or_from(safe_address).count()

        if number_erc721_events == 0:
            # No need for further DB/Cache calls
            return [], 0

        cache_key = (
            f"collectibles:{safe_address}:{only_trusted}:{exclude_spam}:{limit}:{offset}:"
            f"{number_erc721_events}"
        )
        cache_key_count = (
            f"collectibles_count:{safe_address}:{only_trusted}:{exclude_spam}"
        )
        if collectibles := django_cache.get(cache_key):
            count = django_cache.get(cache_key_count)
            return collectibles, count
        else:
            collectibles, count = self._get_collectibles(
                safe_address,
                only_trusted,
                exclude_spam,
                limit=limit,
                offset=offset,
            )
            django_cache.set(cache_key, collectibles, 60 * 10)  # 10 minutes cache
            django_cache.set(cache_key_count, count, 60 * 10)  # 10 minutes cache
            return collectibles, count

    def _get_collectibles(
        self,
        safe_address: ChecksumAddress,
        only_trusted: bool = False,
        exclude_spam: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[Collectible], int]:
        """
        Get the collectibles of a Safe.

        :param safe_address:
        :param only_trusted: If True, return balance only for trusted tokens
        :param exclude_spam: If True, exclude spam tokens
        :param limit: page size
        :param offset: page position
        :return: Collectibles (using the owner, addresses and the token_ids) and count (total of collectibles)
        """
        addresses_with_token_ids = ERC721Transfer.objects.erc721_owned_by(
            safe_address, only_trusted=only_trusted, exclude_spam=exclude_spam
        )
        if not addresses_with_token_ids:
            return [], 0

        count = len(addresses_with_token_ids)
        # TODO Paginate on DB
        if limit is not None:
            addresses_with_token_ids = addresses_with_token_ids[offset : offset + limit]

        for address, _ in addresses_with_token_ids:
            # Store tokens in database if not present
            self.get_token_info(address)  # This is cached

        logger.debug("Getting token_uris for %s", addresses_with_token_ids)
        # Chunk token uris to prevent stressing the node
        token_uris = []

        for addresses_with_token_ids_chunk in chunks(addresses_with_token_ids, 25):
            token_uris.extend(self.get_token_uris(addresses_with_token_ids_chunk))
        logger.debug("Got token_uris for %s", addresses_with_token_ids)
        collectibles = []
        for (token_address, token_id), token_uri in zip(
            addresses_with_token_ids, token_uris, strict=False
        ):
            token_info = self.get_token_info(token_address)
            collectible = self.build_collectible(
                token_info, token_address, token_id, token_uri
            )
            collectibles.append(collectible)

        return collectibles, count

    def _get_collectibles_with_metadata(
        self,
        safe_address: ChecksumAddress,
        only_trusted: bool = False,
        exclude_spam: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[CollectibleWithMetadata], int]:
        """
        Get collectibles using the owner, addresses and the token_ids.

        :param safe_address:
        :param only_trusted: If True, return balance only for trusted tokens
        :param exclude_spam: If True, exclude spam tokens
        :param limit: page size
        :param offset: page position
        :return: collectibles and count
        """
        # Async retry for getting metadata if fetching fails
        from ..tasks import retry_get_metadata_task  # noqa: PLC0415

        collectibles_with_metadata: list[CollectibleWithMetadata] = []
        collectibles, count = self.get_collectibles(
            safe_address,
            only_trusted=only_trusted,
            exclude_spam=exclude_spam,
            limit=limit,
            offset=offset,
        )
        metadata_cache_keys = [
            self.get_metadata_cache_key(collectible.address, collectible.id)
            for collectible in collectibles
        ]
        cached_results = self.redis.mget(metadata_cache_keys)

        collectibles_not_cached = []
        jobs = []
        for cached, collectible in zip(cached_results, collectibles, strict=False):
            if cached:
                collectible_cache = json.loads(cached)
                collectibles_with_metadata.append(
                    CollectibleWithMetadata(
                        collectible_cache["token_name"],
                        collectible_cache["token_symbol"],
                        collectible_cache["logo_uri"],
                        collectible_cache["address"],
                        collectible_cache["id"],
                        collectible_cache["uri"],
                        collectible_cache["metadata"],
                    )
                )
            else:
                collectibles_not_cached.append(collectible)
                jobs.append(gevent.spawn(self.get_metadata, collectible))
                collectibles_with_metadata.append(None)  # Keeps the order

        _ = gevent.joinall(jobs)
        collectibles_with_metadata_not_cached = []
        redis_pipe = self.redis.pipeline()
        for collectible, job in zip(collectibles_not_cached, jobs, strict=False):
            try:
                metadata = job.get()
                if not isinstance(metadata, dict):
                    metadata = {}
                    logger.warning(
                        "A dictionary metadata was expected on token-uri=%s for token-address=%s",
                        collectible.uri,
                        collectible.address,
                    )
            except MetadataRetrievalException:
                metadata = {}
                logger.warning(
                    "Cannot retrieve metadata on token-uri=%s for token-address=%s",
                    collectible.uri,
                    collectible.address,
                )
            except MetadataRetrievalExceptionTimeout:
                metadata = {}
                logger.warning(
                    "Timeout retrieving metadata on token-uri=%s for token-address=%s, retrying asynchronous ",
                    collectible.uri,
                    collectible.address,
                )
                retry_get_metadata_task.apply_async(
                    (collectible.address, collectible.id),
                    countdown=random.randint(0, 60),  # Don't retry all at once
                )

            collectible_with_metadata = CollectibleWithMetadata(
                collectible.token_name,
                collectible.token_symbol,
                collectible.logo_uri,
                collectible.address,
                collectible.id,
                collectible.uri,
                metadata,
            )
            collectibles_with_metadata_not_cached.append(collectible_with_metadata)
            redis_pipe.set(
                self.get_metadata_cache_key(collectible.address, collectible.id),
                json.dumps(dataclasses.asdict(collectible_with_metadata)),
                self.COLLECTIBLE_EXPIRATION,
            )
        redis_pipe.execute()

        # Creates a collectibles metadata keeping the initial order
        for collectible_metadata_cached_index in range(len(collectibles_with_metadata)):
            if collectibles_with_metadata[collectible_metadata_cached_index] is None:
                collectibles_with_metadata[collectible_metadata_cached_index] = (
                    collectibles_with_metadata_not_cached.pop(0)
                )

        return collectibles_with_metadata, count

    def get_collectibles_with_metadata_paginated(
        self,
        safe_address: ChecksumAddress,
        only_trusted: bool = False,
        exclude_spam: bool = False,
        limit: int = 10,
        offset: int = 0,
    ) -> tuple[list[CollectibleWithMetadata], int]:
        """
        Get collectibles paginated.

        :param safe_address:
        :param only_trusted: If True, return balance only for trusted tokens
        :param exclude_spam: If True, exclude spam tokens
        :param limit: page size
        :param offset: page position
        :return: collectibles and count
        """
        return self._get_collectibles_with_metadata(
            safe_address, only_trusted, exclude_spam, limit=limit, offset=offset
        )

    @cachedmethod(cache=operator.attrgetter("cache_token_info"))
    @cache_memoize(TOKEN_EXPIRATION, prefix="collectibles-get_token_info")  # 1 hour
    def get_token_info(
        self, token_address: ChecksumAddress
    ) -> Erc721InfoWithLogo | None:
        """
        Get the ERC721 token info.

        :param token_address:
        :return: Erc721 name and symbol. If it cannot be found, `name=''` and `symbol=''`
        """
        try:
            token = Token.objects.get(address=token_address)
            return Erc721InfoWithLogo.from_token(token)
        except Token.DoesNotExist:
            if token := Token.objects.create_from_blockchain(token_address):
                return Erc721InfoWithLogo.from_token(token)

    def get_token_uris(
        self, addresses_with_token_ids: Sequence[tuple[ChecksumAddress, int]]
    ) -> list[str | None]:
        """
        Cache token_uris, as they shouldn't change.

        :param addresses_with_token_ids:
        :return: List of token_uris in the same other that `addresses_with_token_ids` were provided
        """

        def get_redis_key(address_with_token_id: tuple[ChecksumAddress, int]) -> str:
            token_address, token_id = address_with_token_id
            return f"token-uri:{token_address}:{token_id}"

        # Try finding missing token uris in redis
        redis_token_uris = self.redis.mget(
            get_redis_key(address_with_token_id)
            for address_with_token_id in addresses_with_token_ids
        )
        # Redis does not allow `None`, so empty string is used for uris searched but not found
        found_uris: dict[tuple[ChecksumAddress, int], str | None] = {}
        not_found_uris: list[tuple[ChecksumAddress, int]] = []

        for address_with_token_id, token_uri in zip(
            addresses_with_token_ids, redis_token_uris, strict=False
        ):
            if token_uri is None:
                not_found_uris.append(address_with_token_id)
            else:
                found_uris[address_with_token_id] = (
                    token_uri.decode() if token_uri else None
                )

        try:
            # Find missing token uris in blockchain
            logger.debug(
                "Getting token uris from blockchain for %d addresses with tokenIds",
                len(not_found_uris),
            )
            blockchain_token_uris = {
                address_with_token_id: token_uri if token_uri else None
                for address_with_token_id, token_uri in zip(
                    not_found_uris,
                    self.ethereum_client.erc721.get_token_uris(not_found_uris),
                    strict=False,
                )
            }
            logger.debug("Got token uris from blockchain")
        except OSError, ValueError:
            logger.warning(
                "Problem when getting token uris from blockchain, trying individually",
                exc_info=True,
            )
            blockchain_token_uris = {}
            for not_found_uri in not_found_uris:
                try:
                    token_uri = self.ethereum_client.erc721.get_token_uris(
                        [not_found_uri]
                    )[0]
                    blockchain_token_uris[not_found_uri] = (
                        token_uri if token_uri else None
                    )
                except ValueError:
                    blockchain_token_uris[not_found_uri] = None
                    logger.warning(
                        "ValueError when getting token uri from blockchain for token and tokenId %s",
                        not_found_uri,
                        exc_info=True,
                    )
                except OSError as exc:
                    raise NodeConnectionException from exc

        if blockchain_token_uris:
            pipe = self.redis.pipeline()
            redis_map_to_store = {
                get_redis_key(address_with_token_id): (
                    token_uri if token_uri is not None else ""
                )
                for address_with_token_id, token_uri in blockchain_token_uris.items()
            }
            pipe.mset(redis_map_to_store)
            for key in redis_map_to_store:
                pipe.expire(key, self.COLLECTIBLE_EXPIRATION)
            pipe.execute()
            found_uris.update(blockchain_token_uris)

        return [
            found_uris[address_with_token_id]
            for address_with_token_id in addresses_with_token_ids
        ]
