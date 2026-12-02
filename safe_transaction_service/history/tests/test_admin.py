# SPDX-License-Identifier: FSL-1.1-MIT
from django.contrib.admin import site
from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase

from ..admin import SafeContractAdmin
from ..models import SafeContract
from .factories import SafeContractFactory


class TestSafeContractAdmin(TestCase):
    request_factory = RequestFactory()

    @classmethod
    def setUpTestData(cls) -> None:
        cls.superuser = User.objects.create_superuser(
            "alfred", "alfred@example.com", "password"
        )
        cls.safe_contract = SafeContractFactory.create()
        cls.banned_safe_contract = SafeContractFactory.create(banned=True)

    def setUp(self) -> None:
        self.safe_contract_admin = SafeContractAdmin(SafeContract, site)
        return super().setUp()

    def test_unfiltered_lookup(self) -> None:
        """
        The changelist without filters returns every Safe.
        """
        request = self.request_factory.get("/")
        request.user = self.superuser

        changelist = self.safe_contract_admin.get_changelist_instance(request)

        self.assertEqual(
            set(changelist.get_queryset(request)),
            {self.safe_contract, self.banned_safe_contract},
        )

    def test_banned_filter_lookup(self) -> None:
        """
        The `banned` filter returns only the Safes with that value.
        """
        request = self.request_factory.get("/", {"banned__exact": "1"})
        request.user = self.superuser
        changelist = self.safe_contract_admin.get_changelist_instance(request)
        self.assertEqual(
            list(changelist.get_queryset(request)), [self.banned_safe_contract]
        )

        request = self.request_factory.get("/", {"banned__exact": "0"})
        request.user = self.superuser
        changelist = self.safe_contract_admin.get_changelist_instance(request)
        self.assertEqual(list(changelist.get_queryset(request)), [self.safe_contract])
