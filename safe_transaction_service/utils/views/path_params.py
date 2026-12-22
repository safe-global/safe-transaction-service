# SPDX-License-Identifier: FSL-1.1-MIT
from django.core.exceptions import ValidationError
from django.http import Http404

from safe_eth.eth.django.models import Keccak256Field


def raise_404_if_invalid_keccak256_hash(hash_path_param: str) -> None:
    """Raise ``Http404`` if a hash URL path param would be rejected by a ``Keccak256Field`` lookup."""
    try:
        Keccak256Field().to_python(hash_path_param)
    except ValidationError:
        raise Http404 from None
