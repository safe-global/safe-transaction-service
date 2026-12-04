# SPDX-License-Identifier: FSL-1.1-MIT
from django.http import HttpRequest

from safe_transaction_service.utils.request_context import (
    SAFE_REQ_ID_HEADER,
    safe_req_id_context,
)


class SafeRequestIdMiddleware:
    """
    Make the ``x-safe-req-id`` header available through a context variable.

    The header is set by the edge, and the code serving the request (event
    publishing, logs) reads it there.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        with safe_req_id_context(request.headers.get(SAFE_REQ_ID_HEADER)):
            return self.get_response(request)
