from datetime import datetime, time, timedelta

from django.core.exceptions import PermissionDenied
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.utils import timezone

from accounts.permissions import capabilities, require_access, visible_movements
from inventory.models import Movement, Reference

from .forms import StockListForm


def confirmed_movements(actor):
    return visible_movements(actor, Movement.objects.filter(status=Movement.Status.CONFIRMED))


def confirmed_today(actor):
    day = timezone.localdate()
    zone = timezone.get_current_timezone()
    return confirmed_movements(actor).filter(
        occurred_at__gte=datetime.combine(day, time.min, tzinfo=zone),
        occurred_at__lt=datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone),
    )


def low_stock(references):
    return references.filter(minimum__isnull=False, current_stock__lte=F("minimum"))


def stock_selection(actor, params):
    """Same authorized filters and order for the list, totals and download."""
    require_access(actor, "stock_view")
    include_inactive = "catalog_manage" in capabilities(actor)
    if not include_inactive and {"inactive", "all"}.intersection(params.getlist("state")):
        raise PermissionDenied("O seu perfil não permite consultar referências inativas.")
    form = StockListForm(params, include_inactive=include_inactive)
    references = Reference.objects.select_related("location", "sector")
    if not form.is_valid():
        return form, references.none()
    filters = form.cleaned_data
    state = filters["state"]
    if state != "all":
        references = references.filter(active=state != "inactive")
    if term := filters["q"]:
        references = references.filter(Q(name__icontains=term) | Q(code__icontains=term))
    for field in ("location", "sector"):
        if filters[field]:
            references = references.filter(**{field: filters[field]})
    availability = filters["availability"]
    if availability == "with":
        references = references.filter(current_stock__gt=0)
    elif availability == "without":
        references = references.filter(current_stock=0)
    elif availability == "low":
        references = low_stock(references)
    order = {
        "location": (Lower("location__name"), Lower("sector__name").asc(nulls_last=True)),
        "quantity": ("-current_stock",),
    }.get(filters["sort"], ())
    return form, references.order_by(*order, Lower("name"), "pk")
