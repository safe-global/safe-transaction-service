# SPDX-License-Identifier: FSL-1.1-MIT
import functools
import os
from unittest.mock import MagicMock

import pytest
import requests


def just_test_if_mainnet_node() -> str:
    mainnet_node_url = os.environ.get("ETHEREUM_MAINNET_NODE")
    if hasattr(just_test_if_mainnet_node, "checked"):  # Just check node first time
        return mainnet_node_url

    if not mainnet_node_url:
        pytest.skip(
            "Mainnet node not defined, cannot test oracles", allow_module_level=True
        )
    else:
        try:
            if not requests.post(
                mainnet_node_url,
                timeout=5,
                json={
                    "jsonrpc": "2.0",
                    "method": "eth_blockNumber",
                    "params": [],
                    "id": 1,
                },
            ).ok:
                pytest.skip("Cannot connect to mainnet node", allow_module_level=True)
        except OSError:
            pytest.skip(
                "Problem connecting to the mainnet node", allow_module_level=True
            )
    just_test_if_mainnet_node.checked = True
    return mainnet_node_url


def skip_on(exception, reason="Test skipped due to a controlled exception"):
    """
    Skip a test if an exception is raised instead of failing it.

    :param exception:
    :param reason:
    :return:
    """

    def decorator_func(f):
        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            try:
                # Run the test
                return f(*args, **kwargs)
            except exception:
                pytest.skip(reason)

        return wrapper

    return decorator_func


def get_sent_event_types(send_events_mock: MagicMock) -> list[str]:
    """
    Get the types of the events sent.

    :param send_events_mock: Mock of ``QueueService.send_events``
    :return: Types of every event sent through the mock
    """
    return [
        payload["type"]
        for call in send_events_mock.call_args_list
        for payload in call.args[0]
    ]
