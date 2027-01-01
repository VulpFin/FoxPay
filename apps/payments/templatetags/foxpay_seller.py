from django import template


register = template.Library()

GOOD = {"succeeded", "captured", "active", "delivered", "won", "confirmed", "trialing"}
WARN = {
    "pending", "processing", "requires_action", "action_required", "authorized", "needs_response", "under_review",
    "past_due", "incomplete", "paused", "detected", "underpaid", "overpaid", "partially_refunded", "restricted",
}
BAD = {"failed", "lost", "unpaid", "incomplete_expired", "error"}


@register.filter
def status_tone(status):
    status = str(status).lower()
    return "good" if status in GOOD else "warn" if status in WARN else "bad" if status in BAD else "quiet"


@register.filter
def status_label(status):
    return str(status or "unknown").replace("_", " ").capitalize()


@register.filter
def route_name(item):
    """Name a seller would recognise for the provider route behind a record."""
    config = getattr(item, "provider_config", None)
    return (config.display_name if config else "") or str(item.provider or "--").replace("-", " ").replace("_", " ").capitalize()
