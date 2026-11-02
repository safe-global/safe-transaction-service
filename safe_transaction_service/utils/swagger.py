# SPDX-License-Identifier: FSL-1.1-MIT
import logging
import os
import re

from django.conf import settings

from drf_spectacular.drainage import add_trace_message, error, get_override, warn
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.openapi import AutoSchema
from drf_spectacular.plumbing import camelize_operation
from drf_spectacular.settings import spectacular_settings

from safe_transaction_service.utils.views.mixins import BannedSafeMixin


class SafeAutoSchema(AutoSchema):
    """
    Service-wide schema customizations.

    Documents the HTTP 451 response on every view guarded by ``BannedSafeMixin``, so the
    OpenAPI schema always matches the behavior without documenting it on each view
    """

    def _get_response_bodies(self, direction="response"):
        response_bodies = super()._get_response_bodies(direction)
        if direction == "response" and isinstance(self.view, BannedSafeMixin):
            response_bodies.setdefault(
                "451",
                {"description": "Safe is unavailable for legal reasons (banned)"},
            )
        return response_bodies


def optional_bearer_auth_hook(result, generator, request, public):
    """
    Make the Safe API key optional on every operation.

    drf-spectacular gives each public operation `security: [{}]`, which would
    override the root `security`.
    """
    for path_item in result["paths"].values():
        for operation in path_item.values():
            operation.pop("security", None)
    result["security"] = [{"bearerAuth": []}, {}]
    return result


class IgnoreVersionSchemaGenerator(SchemaGenerator):
    def get_schema(self, request=None, public=False):
        """
        Generate the OpenAPI schema, adding a path prefix if present.

        If the 'HTTP_X_FORWARDED_PREFIX' header is set (usually by a proxy),
        it adds that prefix to all paths in the schema, and publishes
        ``SCHEMA_SERVER_URL`` as the server for these paths.

        :param request: The incoming request.
        :param public: Whether to generate a public schema.
        :return: The generated OpenAPI schema with updated paths if a prefix is found.
        """
        schema = super().get_schema(request=request, public=public)
        # `manage.py spectacular` generates the schema without a request
        prefix = request.META.get("HTTP_X_FORWARDED_PREFIX", "") if request else ""
        logging.info("prefix: %s", prefix)  # noqa: LOG015

        if prefix:
            new_paths = {}
            for path_endpoint, endpoint_info in schema["paths"].items():
                new_paths[f"{prefix}{path_endpoint}"] = endpoint_info
            schema["paths"] = new_paths
            # Only the prefixed paths are the public ones
            if settings.SCHEMA_SERVER_URL:
                schema["servers"] = [{"url": settings.SCHEMA_SERVER_URL.rstrip("/")}]

        return schema

    def parse(self, input_request, public):
        """Iterate endpoints generating per method path operations."""
        result = {}
        self._initialise_endpoints()
        endpoints = self._get_paths_and_endpoints()

        if spectacular_settings.SCHEMA_PATH_PREFIX is None:
            # estimate common path prefix if none was given. only use it if we encountered more
            # than one view to prevent emission of erroneous and unnecessary fallback names.
            non_trivial_prefix = (
                len({view.__class__ for _, _, _, view in endpoints}) > 1
            )
            if non_trivial_prefix:
                path_prefix = os.path.commonpath([path for path, _, _, _ in endpoints])
                path_prefix = re.escape(
                    path_prefix
                )  # guard for RE special chars in path
            else:
                path_prefix = "/"
        else:
            path_prefix = spectacular_settings.SCHEMA_PATH_PREFIX
        if not path_prefix.startswith("^"):
            path_prefix = (
                "^" + path_prefix
            )  # make sure regex only matches from the start

        for path, path_regex, method, view in endpoints:
            # emit queued up warnings/error that happened prior to generation (decoration)
            for w in get_override(view, "warnings", []):
                warn(w)
            for e in get_override(view, "errors", []):
                error(e)

            view.request = spectacular_settings.GET_MOCK_REQUEST(
                method, path, view, input_request
            )

            if not (public or self.has_view_permissions(path, method, view)):
                continue

            # Remove versioning api

            assert isinstance(view.schema, AutoSchema), (
                f"Incompatible AutoSchema used on View {view.__class__}. Is DRF's "
                f'DEFAULT_SCHEMA_CLASS pointing to "drf_spectacular.openapi.AutoSchema" '
                f"or any other drf-spectacular compatible AutoSchema?"
            )
            with add_trace_message(getattr(view, "__class__", view)):
                operation = view.schema.get_operation(
                    path, path_regex, path_prefix, method, self.registry
                )

            # operation was manually removed via @extend_schema
            if not operation:
                continue

            if spectacular_settings.SCHEMA_PATH_PREFIX_TRIM:
                path = re.sub(  # noqa: PLW2901
                    pattern=path_prefix, repl="", string=path, flags=re.IGNORECASE
                )

            if spectacular_settings.SCHEMA_PATH_PREFIX_INSERT:
                path = spectacular_settings.SCHEMA_PATH_PREFIX_INSERT + path  # noqa: PLW2901

            if not path.startswith("/"):
                path = "/" + path  # noqa: PLW2901

            if spectacular_settings.CAMELIZE_NAMES:
                path, operation = camelize_operation(path, operation)  # noqa: PLW2901

            result.setdefault(path, {})
            result[path][method.lower()] = operation

        return result
