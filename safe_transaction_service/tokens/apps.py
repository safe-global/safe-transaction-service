# SPDX-License-Identifier: FSL-1.1-MIT
from django.apps import AppConfig


class TokensConfig(AppConfig):
    name = "safe_transaction_service.tokens"
    verbose_name = "Tokens for Safe Transaction Service"

    def ready(self):
        from . import signals  # noqa: F401, PLC0415
