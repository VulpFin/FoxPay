"""Read-only queries behind the seller dashboard.

Every function takes the merchant that the view has already checked membership
for, and every query starts from that merchant. Nothing here looks an object up
by ID alone.
"""
import csv
import json
from datetime import datetime, time, timedelta, timezone as datetime_timezone
from urllib.parse import urlencode

from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Count, Exists, Max, OuterRef, Q, Subquery, Sum
from django.db.models.functions import TruncDate, TruncMonth, TruncWeek
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date

from .models import LedgerEntry, MerchantWebhookEvent, PaymentAttempt, PaymentIntent, Refund
from .templatetags.foxpay_money import major_units
from .templatetags.foxpay_seller import route_name


PAGE_SIZE = 25
ENVIRONMENTS = [("live", "Live"), ("test", "Test")]
PAYMENT_GROUPS = {
    "paid": ("Paid", ["succeeded", "captured"]),
    "refunded": ("Refunded", ["partially_refunded", "refunded"]),
    "waiting": ("Waiting to be paid", [
        "created", "awaiting_payment_method", "requires_payment_method", "pending", "processing", "requires_action", "authorized",
    ]),
    "failed": ("Failed", ["failed"]),
    "closed": ("Canceled or expired", ["canceled", "cancelled", "expired"]),
}
SETTLED = PAYMENT_GROUPS["paid"][1] + PAYMENT_GROUPS["refunded"][1]
REFUND_STATUSES = [(value, value.capitalize()) for value in ("pending", "succeeded", "failed", "canceled")]
SUBSCRIPTION_STATUSES = [
    (value, value.replace("_", " ").capitalize())
    for value in ("active", "trialing", "past_due", "paused", "unpaid", "incomplete", "incomplete_expired", "canceled")
]
EVENT_STATUSES = [(value, value.capitalize()) for value in ("pending", "delivered", "failed")]
# Providers report these once a dispute is over. Anything else may still need the seller.
CLOSED_DISPUTES = ["won", "lost", "closed", "resolved", "accepted", "warning_closed", "charge_refunded", "canceled"]
RANGES = [(7, "7 days"), (30, "30 days"), (90, "90 days"), (365, "12 months")]
REDACTED_KEYS = {"client_secret", "foxpay_checkout_url", "checkout_url"}


def _choice(params, name, allowed, default=""):
    value = params.get(name, "")
    return value if value in allowed else default


def _search(params):
    return params.get("q", "").replace("\x00", "").strip()[:160]


def _day_start(day):
    return datetime.combine(day, time.min, tzinfo=datetime_timezone.utc)


def _date(params, name):
    try:
        return parse_date(params.get(name, ""))
    except ValueError:
        return None


def _page(params, queryset, filters):
    page = Paginator(queryset, PAGE_SIZE).get_page(params.get("page"))
    return {
        "page": page,
        "filters": filters,
        "filtered": any(filters.values()),
        "query": urlencode({key: value for key, value in filters.items() if value}),
    }


def default_environment(merchant):
    return "live" if merchant.status == "active" and merchant.live_payments_enabled else "test"


def add_refund_totals(payment):
    refunds = list(payment.refunds.all())
    payment.dashboard_refunded_amount = sum(item.amount for item in refunds if item.status == Refund.STATUS_SUCCEEDED)
    reserved = sum(item.amount for item in refunds if item.status not in {Refund.STATUS_FAILED, Refund.STATUS_CANCELED})
    payment.dashboard_refundable_amount = max(payment.amount - reserved, 0)
    return payment


def filter_payments(merchant, params, *, can_customers):
    filters = {
        "q": _search(params),
        "status": _choice(params, "status", PAYMENT_GROUPS),
        "method": _choice(params, "method", dict(PaymentAttempt.METHOD_CHOICES)),
        "mode": _choice(params, "mode", dict(ENVIRONMENTS)),
        "from": _date(params, "from"),
        "to": _date(params, "to"),
    }
    payments = merchant.payment_intents.order_by("-created_at", "-pk")
    if filters["q"]:
        text = filters["q"]
        match = (
            Q(public_id__icontains=text) | Q(reference__icontains=text) | Q(description__icontains=text)
            | Exists(PaymentAttempt.objects.filter(intent=OuterRef("pk"), provider_reference__icontains=text))
        )
        if can_customers:
            match |= Q(customer__email__icontains=text) | Q(customer__name__icontains=text)
        payments = payments.filter(match)
    if filters["status"]:
        payments = payments.filter(status__in=PAYMENT_GROUPS[filters["status"]][1])
    if filters["method"]:
        # A checkout can offer both, so for a paid one only the method that paid counts.
        offered = PaymentAttempt.objects.filter(intent=OuterRef("pk"), method=filters["method"])
        payments = payments.filter(
            (Q(status__in=SETTLED) & Exists(offered.filter(status=PaymentAttempt.STATUS_SUCCEEDED)))
            | (~Q(status__in=SETTLED) & Exists(offered))
        )
    if filters["mode"]:
        payments = payments.filter(environment=filters["mode"])
    if filters["from"]:
        payments = payments.filter(created_at__gte=_day_start(filters["from"]))
    if filters["to"] and filters["to"].year < 9999:
        payments = payments.filter(created_at__lt=_day_start(filters["to"] + timedelta(days=1)))
    return payments, filters


def payments_context(merchant, params, can):
    payments, filters = filter_payments(merchant, params, can_customers=can("customers"))
    context = _page(params, payments.select_related("customer").prefetch_related("refunds"), filters)
    for payment in context["page"]:
        add_refund_totals(payment)
    context.update({
        "payment_groups": [(key, label) for key, (label, _) in PAYMENT_GROUPS.items()],
        "methods": PaymentAttempt.METHOD_CHOICES,
        "environments": ENVIRONMENTS,
        "can_exports": can("exports"),
    })
    return context


def _safe_cell(value):
    """Stop a spreadsheet from running text that a buyer or shop supplied."""
    value = str(value)
    return f"'{value}" if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")) else value


class _Echo:
    def write(self, value):
        return value


def payments_csv(merchant, params, *, can_customers):
    payments, _ = filter_payments(merchant, params, can_customers=can_customers)
    payments = payments.select_related("customer").prefetch_related("refunds", "attempts__provider_config")
    header = ["Payment", "Created (UTC)", "Mode", "Status", "Currency", "Amount", "Refunded", "Paid through", "Reference", "Description"]
    if can_customers:
        header += ["Customer name", "Customer email"]
    writer = csv.writer(_Echo())

    def rows():
        # The mark tells Excel that the file is UTF-8.
        yield "\ufeff" + writer.writerow(header)
        for payment in payments.iterator(chunk_size=500):
            add_refund_totals(payment)
            paid = [item for item in payment.attempts.all() if item.status == PaymentAttempt.STATUS_SUCCEEDED]
            row = [
                payment.public_id, payment.created_at.strftime("%Y-%m-%d %H:%M:%S"), payment.environment,
                payment.get_status_display(), payment.currency, major_units(payment.amount, payment.currency),
                major_units(payment.dashboard_refunded_amount, payment.currency),
                route_name(paid[-1]) if paid else "", payment.reference, payment.description,
            ]
            if can_customers:
                row += [payment.customer.name, payment.customer.email] if payment.customer else ["", ""]
            yield writer.writerow([_safe_cell(cell) for cell in row])

    response = StreamingHttpResponse(rows(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="foxpay-{merchant.slug}-payments-{timezone.now():%Y-%m-%d}.csv"'
    response["Cache-Control"] = "no-store"
    return response


def _timeline(payment, attempts, refunds, disputes, ledger):
    items = [(payment.created_at, "Payment created", "")]
    items += [(item.created_at, f"{route_name(item)} offered at checkout", "") for item in attempts]
    for entry in ledger:
        if entry.transaction_type == "payment_succeeded":
            items.append((entry.created_at, "Paid", "good"))
    for refund in refunds:
        items.append((refund.created_at, "Refund requested", ""))
        finished = next((entry.created_at for entry in ledger if entry.refund_id == refund.pk), None)
        if finished:
            items.append((finished, "Refund completed", "good"))
        elif refund.status == Refund.STATUS_FAILED:
            items.append((refund.last_error_at or refund.updated_at, "Refund failed", "bad"))
    items += [(item.created_at, "Dispute opened", "bad") for item in disputes]
    return [{"at": at, "label": label, "tone": tone} for at, label, tone in sorted(items, key=lambda item: item[0])]


def payment_detail_context(merchant, public_id, can):
    payment = get_object_or_404(merchant.payment_intents.select_related("customer").prefetch_related("refunds"), public_id=public_id)
    add_refund_totals(payment)
    attempts = list(payment.attempts.select_related("provider_config", "crypto_invoice").order_by("created_at", "pk"))
    refunds = list(payment.refunds.select_related("provider_config").order_by("created_at", "pk"))
    disputes = list(payment.disputes.select_related("provider_config").order_by("created_at", "pk"))
    ledger = list(payment.ledger_transactions.order_by("created_at", "pk"))
    paid_by = next((item for item in reversed(attempts) if item.status == PaymentAttempt.STATUS_SUCCEEDED), None)
    context = {
        "payment": payment,
        "attempts": attempts,
        "refunds": refunds,
        "disputes": disputes,
        "paid_by": paid_by,
        "paid_at": next((item.created_at for item in ledger if item.transaction_type == "payment_succeeded"), None),
        "timeline": _timeline(payment, attempts, refunds, disputes, ledger),
        "net_amount": payment.amount - payment.dashboard_refunded_amount,
        "is_settled": payment.status in SETTLED,
        "show_refund_form": bool(
            can("refunds") and paid_by and paid_by.method == PaymentAttempt.METHOD_CARD and payment.dashboard_refundable_amount
        ),
        "show_manual_refund": bool(paid_by and paid_by.method == PaymentAttempt.METHOD_CRYPTO),
        # Shops can put buyer details in metadata, so it follows the same rule as customers.
        "shop_details": list(payment.metadata.items()) if can("customers") or can("keys") or can("webhooks") else [],
    }
    if can("webhooks"):
        context["payment_events"] = merchant.webhook_events.filter(
            Q(event_type__startswith="payment_intent.", payload__id=payment.public_id)
            | Q(payload__payment_intent=payment.public_id)
        ).order_by("-created_at", "-pk")[:20]
    return context


def refunds_context(merchant, params, can):
    filters = {
        "q": _search(params),
        "status": _choice(params, "status", dict(REFUND_STATUSES)),
        "mode": _choice(params, "mode", dict(ENVIRONMENTS)),
    }
    refunds = merchant.refunds.select_related("payment_intent", "provider_config").order_by("-created_at", "-pk")
    if filters["q"]:
        text = filters["q"]
        refunds = refunds.filter(
            Q(public_id__icontains=text) | Q(provider_refund_id__icontains=text)
            | Q(payment_intent__public_id__icontains=text) | Q(payment_intent__reference__icontains=text)
        )
    if filters["status"]:
        # "created" is the moment before a refund is sent, so sellers see it as pending.
        refunds = refunds.filter(status__in=["created", "pending"] if filters["status"] == "pending" else [filters["status"]])
    if filters["mode"]:
        refunds = refunds.filter(payment_intent__environment=filters["mode"])
    return {**_page(params, refunds, filters), "refund_statuses": REFUND_STATUSES, "environments": ENVIRONMENTS}


def customers_context(merchant, params, can):
    filters = {"q": _search(params)}
    customers = merchant.customers.annotate(
        paid_count=Count("payment_intents", filter=Q(payment_intents__status__in=SETTLED)),
        last_payment_at=Max("payment_intents__created_at"),
    ).order_by("-created_at", "-pk")
    if filters["q"]:
        text = filters["q"]
        customers = customers.filter(Q(name__icontains=text) | Q(email__icontains=text) | Q(external_id__icontains=text))
    return _page(params, customers, filters)


def customer_detail_context(merchant, customer_uuid, params):
    customer = get_object_or_404(merchant.customers, uuid=customer_uuid)
    payments = customer.payment_intents.filter(merchant=merchant)
    paid = {
        (row["environment"], row["currency"]): row
        for row in payments.filter(status__in=SETTLED).order_by().values("environment", "currency").annotate(total=Sum("amount"), count=Count("pk"))
    }
    refunded = {
        (row["payment_intent__environment"], row["currency"]): row["total"]
        for row in merchant.refunds.filter(payment_intent__customer=customer, status=Refund.STATUS_SUCCEEDED)
        .order_by().values("payment_intent__environment", "currency").annotate(total=Sum("amount"))
    }
    totals = [
        {"environment": key[0], "currency": key[1], "count": row["count"], "net": row["total"] - refunded.get(key, 0)}
        for key, row in sorted(paid.items())
    ]
    context = _page(params, payments.prefetch_related("refunds").order_by("-created_at", "-pk"), {})
    for payment in context["page"]:
        add_refund_totals(payment)
    return {
        **context,
        "customer": customer,
        "totals": totals,
        "subscriptions": customer.subscription_references.filter(merchant=merchant).order_by("-created_at", "-pk"),
    }


def subscriptions_context(merchant, params, can):
    filters = {"q": _search(params), "status": _choice(params, "status", dict(SUBSCRIPTION_STATUSES))}
    subscriptions = merchant.subscription_references.select_related("customer").order_by("-created_at", "-pk")
    if filters["q"]:
        match = Q(plan_name__icontains=filters["q"]) | Q(provider_reference__icontains=filters["q"])
        if can("customers"):
            match |= Q(customer__email__icontains=filters["q"]) | Q(customer__name__icontains=filters["q"])
        subscriptions = subscriptions.filter(match)
    if filters["status"]:
        subscriptions = subscriptions.filter(status=filters["status"])
    return {**_page(params, subscriptions, filters), "subscription_statuses": SUBSCRIPTION_STATUSES}


def _ledger_entries(merchant, environment, start):
    """One side of each double entry: a debit is money taken, a credit is money returned."""
    return LedgerEntry.objects.filter(
        transaction__merchant=merchant, account__merchant=merchant, account__code="external_provider_receivable",
        transaction__payment_intent__environment=environment, transaction__created_at__gte=start,
    ).order_by()


def _sides():
    return {
        "taken": Sum("amount", filter=Q(direction=LedgerEntry.DIRECTION_DEBIT), default=0),
        "refunded": Sum("amount", filter=Q(direction=LedgerEntry.DIRECTION_CREDIT), default=0),
        "count": Count("pk", filter=Q(direction=LedgerEntry.DIRECTION_DEBIT)),
    }


def money_totals(merchant, environment, start):
    rows = list(_ledger_entries(merchant, environment, start).values("currency").annotate(**_sides()))
    for row in rows:
        row["net"] = row["taken"] - row["refunded"]
    return sorted(rows, key=lambda row: (row["currency"] != merchant.default_currency, -row["count"], row["currency"]))


def open_disputes(merchant):
    return merchant.disputes.exclude(status__in=CLOSED_DISPUTES)


def overview_context(merchant, params, can):
    environment = _choice(params, "mode", dict(ENVIRONMENTS), default_environment(merchant))
    now = timezone.now()
    disputes = open_disputes(merchant).filter(payment_intent__environment=environment)
    context = {
        "environment": environment,
        "environments": ENVIRONMENTS,
        "totals": money_totals(merchant, environment, _day_start((now - timedelta(days=29)).date())),
        "recent_payments": [
            add_refund_totals(payment)
            for payment in merchant.payment_intents.filter(environment=environment)
            .prefetch_related("refunds").order_by("-created_at", "-pk")[:5]
        ],
        "payment_count": merchant.payment_intents.filter(environment=environment).count(),
        "dispute_count": disputes.count(),
        "next_dispute": disputes.filter(evidence_due_at__gte=now).order_by("evidence_due_at").first(),
        "pending_refund_count": merchant.refunds.filter(
            payment_intent__environment=environment, status__in=[Refund.STATUS_CREATED, Refund.STATUS_PENDING]
        ).count(),
        "connection_count": merchant.provider_connections.filter(status="active", environment=environment).count(),
    }
    if can("webhooks"):
        context["failed_event_count"] = merchant.webhook_events.filter(
            status=MerchantWebhookEvent.STATUS_FAILED, created_at__gte=now - timedelta(days=30)
        ).count()
    return context


def _buckets(days, today):
    """Return the bucket function and every bucket start, so quiet days show as zero."""
    first = today - timedelta(days=days - 1)
    if days <= 30:
        return TruncDate, [first + timedelta(days=offset) for offset in range(days)], "day"
    if days <= 90:
        start = first - timedelta(days=first.weekday())
        return TruncWeek, [start + timedelta(days=7 * index) for index in range((today - start).days // 7 + 1)], "week"
    months = [today.replace(day=1)]
    while len(months) < 12:
        months.append((months[-1] - timedelta(days=1)).replace(day=1))
    return TruncMonth, months[::-1], "month"


def reports_context(merchant, params, can):
    environment = _choice(params, "mode", dict(ENVIRONMENTS), default_environment(merchant))
    days = int(_choice(params, "days", {str(value) for value, _ in RANGES}, "30"))
    truncate, starts, unit = _buckets(days, timezone.now().date())
    start = _day_start(starts[0])
    totals = money_totals(merchant, environment, start)
    currencies = [row["currency"] for row in totals]
    currency = _choice(params, "currency", currencies, currencies[0] if currencies else "")
    context = {
        "environment": environment, "environments": ENVIRONMENTS, "days": days, "ranges": RANGES, "unit": unit,
        "currency": currency, "currencies": currencies, "total": next((row for row in totals if row["currency"] == currency), None),
        "range_start": starts[0], "keep": f"&days={days}",
    }
    if not currency:
        return context
    entries = _ledger_entries(merchant, environment, start).filter(currency=currency)
    found = {}
    for row in entries.annotate(bucket=truncate("transaction__created_at", tzinfo=datetime_timezone.utc)).values("bucket").annotate(**_sides()):
        bucket = row["bucket"].date() if isinstance(row["bucket"], datetime) else row["bucket"]
        found[bucket] = row
    empty = {"taken": 0, "refunded": 0, "count": 0}
    bars = [{**empty, **found.get(day, {}), "day": day} for day in starts]
    peak = max(bar["taken"] for bar in bars)
    for index, bar in enumerate(bars):
        bar["net"] = bar["taken"] - bar["refunded"]
        bar["height"] = max(round(bar["taken"] * 100 / peak, 1), 1) if peak and bar["taken"] else 0
        bar["show_label"] = index in {0, len(bars) // 2, len(bars) - 1}
    paid_attempt = PaymentAttempt.objects.filter(
        intent=OuterRef("transaction__payment_intent"), status=PaymentAttempt.STATUS_SUCCEEDED
    ).order_by("-created_at", "-pk")
    providers = list(
        entries.annotate(
            provider=Subquery(paid_attempt.values("provider")[:1]),
            provider_name=Subquery(paid_attempt.values("provider_config__display_name")[:1]),
        ).values("provider", "provider_name").annotate(**_sides())
    )
    for row in providers:
        row["name"] = row["provider_name"] or (row["provider"] or "Unknown").replace("-", " ").capitalize()
        row["net"] = row["taken"] - row["refunded"]
    context.update({
        "bars": bars,
        "peak": peak,
        "active_bars": [bar for bar in reversed(bars) if bar["taken"] or bar["refunded"]],
        "providers": sorted(providers, key=lambda row: (-row["taken"], row["name"])),
    })
    return context


def events_context(merchant, params, can):
    filters = {"q": _search(params), "status": _choice(params, "status", dict(EVENT_STATUSES))}
    events = merchant.webhook_events.annotate(attempt_count=Count("delivery_attempts"), last_attempt_at=Max("delivery_attempts__created_at"))
    if filters["q"]:
        events = events.filter(Q(event_type__icontains=filters["q"]) | Q(payload__id=filters["q"]) | Q(payload__payment_intent=filters["q"]))
    if filters["status"]:
        events = events.filter(status=filters["status"])
    return {**_page(params, events.order_by("-created_at", "-pk"), filters), "event_statuses": EVENT_STATUSES}


def _redact(value):
    if isinstance(value, dict):
        return {key: "[hidden]" if key in REDACTED_KEYS and item else _redact(item) for key, item in value.items()}
    return [_redact(item) for item in value] if isinstance(value, list) else value


def event_detail_context(merchant, event_uuid):
    event = get_object_or_404(merchant.webhook_events, uuid=event_uuid)
    return {
        "event": event,
        "deliveries": event.delivery_attempts.filter(endpoint__merchant=merchant).select_related("endpoint").order_by("-created_at", "-pk"),
        "max_attempts": settings.FOXPAY_WEBHOOK_MAX_ATTEMPTS,
        "payload": json.dumps(_redact(event.payload), indent=2, ensure_ascii=False),
    }
