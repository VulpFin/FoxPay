import uuid
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from tg11_auth.models import TG11IdentityLink

from .models import Merchant, MerchantMembership, PaymentIntent
from .templatetags.foxpay_money import major_units, money, parse_major_units


class MoneyTests(SimpleTestCase):
    def test_display(self):
        for amount, currency, expected in [
            (0, "USD", "$0.00"), (1, "USD", "1\u00a2"), (50, "USD", "50\u00a2"), (99, "usd", "99\u00a2"),
            (100, "USD", "$1.00"), (300, "USD", "$3.00"), (12879, "USD", "$128.79"), (123456789, "USD", "$1,234,567.89"),
            (300, "JPY", "\u00a5300"), (12879, "JPY", "\u00a512,879"), (50, "EUR", "\u20ac0.50"), (300, "GBP", "\u00a33.00"),
            (300, "CAD", "CAD 3.00"), (300, "CNY", "CNY 3.00"), (1500, "KWD", "KWD 1.500"), (None, "USD", "-"),
        ]:
            with self.subTest(amount=amount, currency=currency):
                self.assertEqual(money(amount, currency), expected)

    def test_typed_amounts_round_trip(self):
        for amount, currency in [(1, "USD"), (12879, "USD"), (300, "JPY"), (1501, "KWD")]:
            with self.subTest(amount=amount, currency=currency):
                self.assertEqual(parse_major_units(major_units(amount, currency), currency), amount)
        self.assertEqual(parse_major_units("3", "USD"), 300)
        self.assertEqual(parse_major_units("3", "JPY"), 3)

    def test_bad_typed_amounts_are_refused(self):
        for value, currency in [
            ("", "USD"), ("abc", "USD"), ("0", "USD"), ("-1", "USD"), ("NaN", "USD"), ("Infinity", "USD"),
            ("1e999", "USD"), ("1.005", "USD"), ("3.5", "JPY"), ("1,000", "USD"), ("$3", "USD"),
        ]:
            with self.subTest(value=value, currency=currency), self.assertRaises(ValueError):
                parse_major_units(value, currency)


class SellerAmountTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_superuser("seller", email="seller@example.com", password="x")
        TG11IdentityLink.objects.create(user=self.owner, subject=str(uuid.uuid4()), application="foxpay")
        self.merchant = Merchant.objects.create(owner=self.owner, name="Seller", slug="seller", status="active")
        MerchantMembership.objects.create(merchant=self.merchant, user=self.owner, role="owner")
        self.client.force_login(self.owner)
        self.url = reverse("seller_section", args=["seller", "payments"])

    def intent(self, amount, currency):
        return PaymentIntent.objects.create(
            merchant=self.merchant, amount=amount, currency=currency, description="Test", status=PaymentIntent.STATUS_SUCCEEDED,
        )

    def refund(self, intent, **data):
        target = SimpleNamespace(public_id="re_test", status="succeeded", amount=150, currency=intent.currency)
        with patch("apps.payments.services.create_refund", return_value=target) as create:
            response = self.client.post(reverse("seller_create_refund", args=["seller", intent.public_id]), data, follow=True)
        return create, response

    def test_payments_page_shows_money_and_a_refund_field_in_the_same_unit(self):
        intents = [self.intent(12879, "USD"), self.intent(500, "JPY")]
        response = self.client.get(self.url)
        for text in [">$128.79</td>", ">$0.00</td>", ">\u00a5500</td>", ">\u00a50</td>"]:
            self.assertContains(response, text)
        self.assertNotContains(response, "12879")
        fields = ['min="0.01" step="0.01" max="128.79" value="128.79"', 'min="1" step="1" max="500" value="500"']
        for intent, field in zip(intents, fields):
            intent.attempts.create(method="card", provider="mock", status="succeeded", amount=intent.amount, currency=intent.currency)
            page = self.client.get(reverse("seller_payment", args=["seller", intent.public_id]))
            self.assertContains(page, f"Refund ({intent.currency})")
            self.assertContains(page, field)

    def test_typed_refund_reaches_the_service_in_minor_units(self):
        for currency, typed, expected in [("USD", "1.50", 150), ("JPY", "150", 150)]:
            with self.subTest(currency=currency):
                create, response = self.refund(self.intent(300, currency), refund_amount=typed)
                self.assertEqual(create.call_args.args[3]["amount"], expected)
        self.assertContains(response, "Refund re_test for \u00a5150 is succeeded.")

    def test_bad_or_old_page_refund_is_refused(self):
        intent = self.intent(300, "USD")
        for data in [{"refund_amount": "1.005"}, {"refund_amount": "x"}, {"amount": "300"}]:
            with self.subTest(data=data):
                create, response = self.refund(intent, **data)
                create.assert_not_called()
                self.assertContains(response, "No refund was made.")

    def test_staff_admin_shows_money_and_names_the_unit(self):
        intent = self.intent(12879, "USD")
        self.assertContains(self.client.get(reverse("admin:payments_paymentintent_changelist")), "$128.79")
        self.assertContains(self.client.get(reverse("admin:payments_paymentintent_change", args=[intent.pk])), "300 is $3.00 in USD")
        for name in ["refund", "dispute", "paymentlink", "paymentattempt", "subscriptionreference", "ledgertransaction"]:
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(f"admin:payments_{name}_changelist")).status_code, 200)
