import csv
import io
import uuid
from datetime import datetime, timedelta, timezone as datetime_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from tg11_auth.models import TG11IdentityLink

from .ledger import record_payment_success, record_refund
from .models import (
    AuditLog, Customer, Dispute, LedgerTransaction, Merchant, MerchantMembership, MerchantWebhookAttempt, MerchantWebhookEndpoint,
    MerchantWebhookEvent, PaymentIntent, Refund, SubscriptionReference,
)
from .seller_pages import _buckets, _safe_cell
from .services import serialize_intent


class SellerPagesTests(TestCase):
    def setUp(self):
        self.mine = self.seller("mine")
        self.theirs = self.seller("theirs")
        self.client.force_login(self.mine.owner)

    def seller(self, slug):
        """A seller with one of everything, each carrying the seller's own name."""
        owner = get_user_model().objects.create_user(slug, email=f"{slug}@example.com")
        TG11IdentityLink.objects.create(user=owner, subject=str(uuid.uuid4()), application="foxpay")
        merchant = Merchant.objects.create(owner=owner, name=slug.title(), slug=slug, status="active", live_payments_enabled=True)
        MerchantMembership.objects.create(merchant=merchant, user=owner, role="owner")
        customer = Customer.objects.create(merchant=merchant, name=f"{slug} buyer", email=f"buyer@{slug}.example", external_id=f"{slug}-c1")
        payment = self.payment(merchant, 5000, customer=customer, description=f"{slug} order", reference=f"{slug}-ref", metadata={"note": f"{slug} note"})
        refund = Refund.objects.create(
            merchant=merchant, payment_intent=payment, amount=1000, currency="USD", status="succeeded", provider="mock", provider_refund_id=f"{slug}-refund",
        )
        record_refund(refund)
        Dispute.objects.create(merchant=merchant, payment_intent=payment, provider="mock", amount=700, currency="USD", reason=f"{slug}_reason")
        SubscriptionReference.objects.create(merchant=merchant, customer=customer, provider="stripe", provider_reference=f"{slug}-sub", plan_name=f"{slug} plan", status="active", amount=500, currency="USD")
        endpoint, _ = MerchantWebhookEndpoint.create_with_secret(merchant, f"https://{slug}.example/hook", description=f"{slug} hook")
        event = MerchantWebhookEvent.objects.create(merchant=merchant, event_type="payment_intent.succeeded", payload=serialize_intent(payment), status="failed")
        MerchantWebhookAttempt.objects.create(event=event, endpoint=endpoint, status_code=500)
        merchant.test = {"payment": payment, "customer": customer, "event": event, "refund": refund}
        return merchant

    def payment(self, merchant, amount, currency="USD", environment="live", status="succeeded", method="card", **fields):
        payment = PaymentIntent.objects.create(merchant=merchant, amount=amount, currency=currency, environment=environment, status=status, **fields)
        paid = status == "succeeded"
        payment.attempts.create(method=method, provider="mock", status="succeeded" if paid else "pending", amount=amount, currency=currency, provider_reference=f"ref-{payment.pk}")
        if paid:
            record_payment_success(payment)
        return payment

    def section(self, name, slug="mine", **params):
        return self.client.get(reverse("seller_section", args=[slug, name]), params)

    def role(self, role):
        MerchantMembership.objects.filter(merchant=self.mine).update(role=role)

    def detail_urls(self, slug, seller):
        return [
            reverse("seller_payment", args=[slug, seller.test["payment"].public_id]),
            reverse("seller_customer", args=[slug, seller.test["customer"].uuid]),
            reverse("seller_event", args=[slug, seller.test["event"].uuid]),
        ]

    def test_every_page_shows_only_this_sellers_data(self):
        pages = {name: self.section(name) for name in ("overview", "payments", "refunds", "customers", "subscriptions", "disputes", "reports", "events", "webhooks")}
        pages.update({url: self.client.get(url) for url in self.detail_urls("mine", self.mine)})
        for name, response in pages.items():
            with self.subTest(page=name):
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("theirs", response.content.decode().lower())
                self.assertIn("no-store", response["Cache-Control"])
        for name in ("overview", "reports"):
            self.assertContains(pages[name], "$50.00")
            self.assertContains(pages[name], "$40.00")
            self.assertNotContains(pages[name], "$100.00")

    def test_another_sellers_pages_and_records_are_not_found(self):
        for name in ("overview", "payments", "refunds", "customers", "subscriptions", "disputes", "reports", "events"):
            with self.subTest(section=name):
                self.assertEqual(self.section(name, slug="theirs").status_code, 404)
        # Their records, through their address and through mine.
        for url in self.detail_urls("theirs", self.theirs) + self.detail_urls("mine", self.theirs):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(reverse("seller_export_payments", args=["theirs"])).status_code, 404)

    def test_search_cannot_reach_another_seller(self):
        payment = self.theirs.test["payment"]
        for section, text in [
            ("payments", payment.public_id), ("payments", "theirs"), ("payments", f"ref-{payment.pk}"), ("refunds", "theirs"),
            ("customers", "theirs"), ("subscriptions", "theirs"), ("events", payment.public_id),
        ]:
            with self.subTest(section=section, text=text):
                self.assertEqual(self.section(section, q=text).context["page"].paginator.count, 0)

    def test_signed_out_people_are_sent_to_sign_in(self):
        self.client.logout()
        for url in self.detail_urls("mine", self.mine) + [reverse("seller_export_payments", args=["mine"])]:
            self.assertEqual(self.client.get(url).status_code, 302)

    def test_roles(self):
        payment_url, customer_url, event_url = self.detail_urls("mine", self.mine)
        export_url = reverse("seller_export_payments", args=["mine"])
        # role: customers, webhook events, export, refund form
        for role, allowed in {
            "owner": (1, 1, 1, 1), "administrator": (1, 1, 0, 0), "finance": (1, 0, 1, 1),
            "developer": (0, 1, 0, 0), "support": (1, 0, 0, 0), "viewer": (0, 0, 0, 0),
        }.items():
            self.role(role)
            customers, events, export, refund = allowed
            with self.subTest(role=role):
                for url, ok in [
                    (customer_url, customers), (reverse("seller_section", args=["mine", "customers"]), customers),
                    (event_url, events), (reverse("seller_section", args=["mine", "events"]), events), (export_url, export),
                ]:
                    self.assertEqual(self.client.get(url).status_code, 200 if ok else 403, url)
                page = self.client.get(payment_url).content.decode()
                self.assertEqual("Send refund" in page, bool(refund))
                self.assertEqual("mine buyer" in page, bool(customers))
                self.assertEqual("mine buyer" in self.section("subscriptions").content.decode(), bool(customers))
                # Searching must not confirm an email that the role can't see.
                for section in ("payments", "subscriptions"):
                    self.assertEqual(self.section(section, q="buyer@mine").context["page"].paginator.count, customers)
        self.assertNotContains(self.client.get(payment_url), "mine note")

    def test_payment_filters(self):
        self.payment(self.mine, 200, environment="test", description="test one")
        waiting = self.payment(self.mine, 300, status="requires_payment_method", method="crypto")
        old = self.payment(self.mine, 400, method="crypto")
        PaymentIntent.objects.filter(pk=old.pk).update(created_at=datetime(2026, 3, 5, 23, 59, tzinfo=datetime_timezone.utc))
        first = self.mine.test["payment"]
        for params, count in [
            ({}, 4), ({"status": "paid"}, 3), ({"status": "waiting"}, 1), ({"mode": "test"}, 1), ({"method": "crypto"}, 2),
            ({"from": "2026-03-05", "to": "2026-03-05"}, 1), ({"to": "2026-03-04"}, 0), ({"q": "mine-ref"}, 1),
            ({"q": first.public_id}, 1), ({"q": f"ref-{waiting.pk}"}, 1), ({"q": "buyer@mine"}, 1),
            # Nonsense is ignored instead of failing the page.
            ({"status": "x", "mode": "x", "from": "2026-99-99", "to": "9999-12-31", "page": "x", "q": "\x00"}, 4),
        ]:
            with self.subTest(params=params):
                self.assertEqual(self.section("payments", **params).context["page"].paginator.count, count)

    def test_pages_keep_their_filters(self):
        for index in range(30):
            PaymentIntent.objects.create(merchant=self.mine, amount=100, currency="USD", description=f"bulk {index}")
        response = self.section("payments", q="bulk", page=2)
        self.assertEqual(len(response.context["page"]), 5)
        self.assertContains(response, "?q=bulk&amp;page=1")

    def test_payment_page_adds_up_refunds_and_hides_the_form_when_it_cannot_work(self):
        payment = self.mine.test["payment"]
        response = self.client.get(reverse("seller_payment", args=["mine", payment.public_id]))
        self.assertEqual(response.context["net_amount"], 4000)
        self.assertContains(response, 'max="40.00" value="40.00"')
        self.assertEqual(
            [item["label"] for item in response.context["timeline"]],
            ["Payment created", "Mock offered at checkout", "Paid", "Refund requested", "Refund completed", "Dispute opened"],
        )
        self.assertNotContains(response, payment.client_secret)
        crypto = self.client.get(reverse("seller_payment", args=["mine", self.payment(self.mine, 300, method="crypto").public_id]))
        self.assertContains(crypto, "by hand")
        self.assertNotContains(crypto, "Send refund")
        unpaid = self.client.get(reverse("seller_payment", args=["mine", self.payment(self.mine, 300, status="canceled").public_id]))
        self.assertNotContains(unpaid, "Send refund")

    def test_reports_keep_currencies_and_modes_apart(self):
        self.payment(self.mine, 700, currency="JPY")
        self.payment(self.mine, 9900, environment="test")
        usd = self.section("reports")
        self.assertEqual((usd.context["total"]["taken"], usd.context["total"]["refunded"], usd.context["total"]["count"]), (5000, 1000, 1))
        self.assertEqual(sum(bar["taken"] for bar in usd.context["bars"]), 5000)
        self.assertEqual(sum(row["taken"] for row in usd.context["providers"]), 5000)
        self.assertContains(self.section("reports", currency="JPY"), "\u00a5700")
        self.assertEqual(self.section("reports", mode="test").context["total"]["taken"], 9900)

    def test_every_report_range_includes_its_first_day(self):
        now = datetime(2026, 12, 31, 12, tzinfo=datetime_timezone.utc)
        for days in (7, 30, 90, 365):
            with self.subTest(days=days), patch("apps.payments.seller_pages.timezone.now", return_value=now):
                start = self.section("reports", days=days).context["bars"][0]["day"]
                first = datetime.combine(start, datetime.min.time(), tzinfo=datetime_timezone.utc)
                LedgerTransaction.objects.filter(transaction_type="payment_succeeded").update(created_at=first)
                context = self.section("reports", days=days).context
                self.assertEqual(context["bars"][0]["taken"], 5000)
                self.assertEqual(sum(bar["taken"] for bar in context["bars"]), context["total"]["taken"])

    def test_customer_total_is_after_refunds(self):
        response = self.client.get(reverse("seller_customer", args=["mine", self.mine.test["customer"].uuid]))
        self.assertEqual(response.context["totals"], [{"environment": "live", "currency": "USD", "count": 1, "net": 4000}])

    def test_overview_points_at_problems(self):
        Refund.objects.create(merchant=self.mine, payment_intent=self.mine.test["payment"], amount=100, currency="USD", status="pending")
        Dispute.objects.create(merchant=self.mine, payment_intent=self.mine.test["payment"], provider="mock", amount=1, currency="USD", status="won")
        Dispute.objects.filter(merchant=self.mine, status="needs_response").update(evidence_due_at=timezone.now() + timedelta(days=3))
        response = self.section("overview")
        for text in ("1 open dispute<", "1 pending refund<", "1 webhook event never delivered", "Next evidence due"):
            self.assertContains(response, text)

    def test_event_page_hides_checkout_secrets(self):
        response = self.client.get(reverse("seller_event", args=["mine", self.mine.test["event"].uuid]))
        self.assertContains(response, "HTTP 500")
        self.assertContains(response, self.mine.test["payment"].public_id)
        self.assertNotContains(response, self.mine.test["payment"].client_secret)

    def test_export_matches_the_filters_and_is_logged(self):
        PaymentIntent.objects.filter(pk=self.mine.test["payment"].pk).update(description="=HYPERLINK(1)")
        self.payment(self.mine, 300, currency="JPY", description="yen")
        url = reverse("seller_export_payments", args=["mine"])
        response = self.client.get(url)
        text = b"".join(response.streaming_content).decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(text)))
        self.assertEqual([(row["Amount"], row["Refunded"], row["Currency"]) for row in rows], [("300", "0", "JPY"), ("50.00", "10.00", "USD")])
        self.assertEqual(rows[1]["Description"], "'=HYPERLINK(1)")
        self.assertEqual(rows[1]["Customer email"], "buyer@mine.example")
        self.assertNotIn("theirs", text)
        filtered = b"".join(self.client.get(url, {"q": "yen"}).streaming_content).decode()
        self.assertEqual(len(filtered.splitlines()), 2)
        self.assertEqual(AuditLog.objects.filter(merchant=self.mine, action="payments.exported").count(), 2)

    def test_empty_seller_pages_load(self):
        owner = self.mine.owner
        empty = Merchant.objects.create(owner=owner, name="Empty", slug="empty")
        MerchantMembership.objects.create(merchant=empty, user=owner, role="owner")
        for name in ("overview", "payments", "refunds", "customers", "subscriptions", "disputes", "reports", "events"):
            with self.subTest(section=name):
                self.assertContains(self.section(name, slug="empty"), "empty-state")


class SellerPageHelperTests(SimpleTestCase):
    def test_year_range_is_twelve_whole_months(self):
        for today, first in [(datetime(2027, 1, 31).date(), (2026, 2)), (datetime(2028, 2, 29).date(), (2027, 3))]:
            _, months, unit = _buckets(365, today)
            self.assertEqual((len(months), (months[0].year, months[0].month), unit), (12, first, "month"))
            self.assertEqual(months[-1], today.replace(day=1))

    def test_spreadsheet_formulas_are_defused(self):
        for value in ("=1+1", "+1", "-1", "@x", " =1", "\t=1"):
            self.assertTrue(_safe_cell(value).startswith("'"))
        self.assertEqual(_safe_cell("Order 1"), "Order 1")
