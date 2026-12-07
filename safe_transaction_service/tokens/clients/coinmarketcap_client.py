# SPDX-License-Identifier: FSL-1.1-MIT
import logging
import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

from safe_eth.eth.utils import fast_to_checksum_address

from .base_client import BaseHTTPClient

logger = logging.getLogger(__name__)


@dataclass
class CoinMarketCapToken:
    id: int  # CoinMarketCap id
    name: str
    symbol: str
    token_address: str  # For tokens
    logo_uri: str


class CoinMarketCapClient(BaseHTTPClient):
    base_url = "https://pro-api.coinmarketcap.com/"
    base_logo_uri = "https://s2.coinmarketcap.com/static/img/coins/200x200/"

    def __init__(self, api_token: str, request_timeout: int = 10):
        super().__init__(request_timeout=request_timeout)
        self.api_token = api_token
        self.headers = {
            "Accepts": "application/json",
            "X-CMC_PRO_API_KEY": api_token,
        }

    def download_file(self, url: str, target_folder: str, local_filename: str) -> str:
        if not os.path.exists(target_folder):
            os.makedirs(target_folder)
        with self.http_session.get(
            url, stream=True, timeout=self.request_timeout
        ) as response:
            if not response.ok:
                logger.warning("Image not found for url %s", url)
                return None
            with open(os.path.join(target_folder, local_filename), "wb") as f:
                for chunk in response.iter_content(chunk_size=1024):
                    if chunk:
                        f.write(chunk)
            return local_filename

    def get_map(self) -> list[dict[str, Any]]:
        """
        Get the CoinMarketCap cryptocurrency map.

        For example:

        [
            {'id': 1659,
             'name': 'Gnosis',
             'symbol': 'GNO',
             'slug': 'gnosis-gno',
             'is_active': 1,
             'rank': 137,
             'first_historical_data': '2017-05-01T20:09:54.000Z',
             'last_historical_data': '2020-06-15T09:24:12.000Z',
             'platform': {'id': 1027,
                          'name': 'Ethereum',
                          'symbol': 'ETH',
                          'slug': 'ethereum',
                          'token_address': '0x6810e776880c02933d47db1b9fc05908e5386b96'}
            }, ...
        ]
        :return:
        """
        relative_url = "v1/cryptocurrency/map"
        url = urljoin(self.base_url, relative_url)
        parameters = {
            # 'listing_status': 'active',
            # 'start': '1',
            "limit": "5000",
        }

        try:
            return (
                self.http_session.get(
                    url,
                    headers=self.headers,
                    params=parameters,
                    timeout=self.request_timeout,
                )
                .json()
                .get("data", [])
            )
        except OSError:
            logger.warning("Problem getting tokens from coinmarketcap", exc_info=True)
            return []

    def get_ethereum_tokens(self) -> list[CoinMarketCapToken]:
        tokens = []
        for token in self.get_map():
            if (
                token
                and token["is_active"]
                and token["platform"]
                and token["platform"]["name"] == "Ethereum"
            ):
                try:
                    checksummed_address = fast_to_checksum_address(
                        token["platform"]["token_address"]
                    )
                    tokens.append(
                        CoinMarketCapToken(
                            token["id"],
                            token["name"],
                            token["symbol"],
                            checksummed_address,
                            urljoin(self.base_logo_uri, f"{token['id']}.png"),
                        )
                    )
                except ValueError:
                    logger.warning(
                        "Invalid address %s for token %s with id %d",
                        token["platform"]["token_address"],
                        token["name"],
                        token["id"],
                    )

        return tokens
