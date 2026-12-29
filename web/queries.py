from datetime import datetime, time, timedelta

from django.core.exceptions import PermissionDenied
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.utils import timezone

from accounts.permissions import (
    HISTORY_CAPABILITIES,
    OPERATION_CAPABILITIES,
    capabilities,
    require_access,
    visible_movements,
)
from inventory.models import Movement, MovementLine, Reference

from .forms import HistoryFilterForm, StockListForm


def confirmed_movements(actor):
    return visible_movements(actor, Movement.objects.filter(status=Movement.Status.CONFIRMED))


def confirmed_today(actor):
    day = timezone.localdate()
    zone = timezone.get_current_timezone()
    return confirmed_movements(actor).filter(
        occurred_at__gte=datetime.combine(day, time.min, tzinfo=zone),
        occurred_at__lt=datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone),
    )


def history_lines(actor):
    lines = MovementLine.objects.all()
    if "catalog_manage" not in capabilities(actor):
        lines = lines.filter(Q(movement__status="confirmed") | Q(reference__active=True))
    return lines


def history_selection(actor, params, *, documents=False):
    allowed = capabilities(actor)
    if documents:
        require_access(actor, "reports_view")
    elif not allowed & HISTORY_CAPABILITIES:
        raise PermissionDenied("O seu perfil não permite consultar movimentos.")
    own_kinds = allowed & OPERATION_CAPABILITIES
    form = HistoryFilterForm(params, documents=documents, show_own_states=bool(own_kinds))
    if not form.is_valid():
        return form, Movement.objects.none()
    data = form.cleaned_data
    status = data["status"] or "confirmed"
    if status == "confirmed":
        movements = confirmed_movements(actor)
    else:
        movements = Movement.objects.filter(created_by=actor, kind__in=own_kinds, status=status, workflow_version=1)
    lines = history_lines(actor)
    if data["kind"] == "correction":
        movements = movements.filter(correction_of__isnull=False)
    elif data["kind"]:
        movements = movements.filter(kind=data["kind"], correction_of__isnull=True)
    if data["reference"]:
        lines = lines.filter(reference_id=data["reference"])
        movements = movements.filter(pk__in=lines.values("movement_id"))
    if term := data["q"]:
        match = (
            Q(person_name__icontains=term) | Q(draft_person_name__icontains=term)
            | Q(original_label__icontains=term) | Q(document_number__icontains=term)
            | Q(documents__metadata__report_number__iexact=term)
        )
        reference_match = Q(reference_name__icontains=term) | Q(reference__code__icontains=term)
        if status != "confirmed":
            reference_match |= Q(reference__active=True, reference__name__icontains=term)
        match |= Q(pk__in=lines.filter(reference_match).values("movement_id"))
        number, separator, year = term.lower().removeprefix("mov-").partition("/")
        if number.isascii() and number.isdigit() and len(number) <= 18:
            if not separator:
                match |= Q(pk=int(number))
            elif year.isascii() and year.isdigit() and len(year) in {2, 4}:
                digits = int(year)
                years = [digits] if len(year) == 4 else range(digits or 100, 10000, 100)
                match |= Q(report_number__number=int(number), report_number__year__in=years)
        movements = movements.filter(match)
    if data["start"]:
        movements = movements.filter(date__gte=data["start"])
    if data["end"]:
        movements = movements.filter(date__lte=data["end"])
    order = ("date", "pk") if data["sort"] == "oldest" else ("-date", "-pk")
    return form, movements.order_by(*order).distinct()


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
