from functools import wraps

from django.conf import settings as django_settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Case, Count, F, Q, Sum, Value, When
from django.db.models.functions import Lower
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET

from accounts.permissions import (
    CAPABILITIES,
    capabilities,
    require_access,
    require_operation,
)
from inventory.models import AuditEvent, LocationChange, OpeningBalance, Reference

from .history_data import ledger_details, prepare_document_links, prepare_ledger_entry
from .queries import confirmed_today, history_selection, low_stock, stock_selection


def administrator_required(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        require_access(request.user, "admin")
        return view(request, *args, **kwargs)

    return login_required(wrapped)


def operation_required(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        require_operation(request.user)
        return view(request, *args, **kwargs)

    return login_required(wrapped)


def permission_required(capability):
    def decorate(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            require_access(request.user, capability)
            return view(request, *args, **kwargs)

        return login_required(wrapped)

    return decorate


def _page(request, queryset, size=40):
    params = request.GET.copy()
    params.pop("page", None)
    params.pop("partial", None)
    return {
        "page_obj": Paginator(queryset, size).get_page(request.GET.get("page")),
        "query_string": params.urlencode(),
    }


@login_required
@require_GET
def home(request):
    from .sheet_review import pending_for_review

    allowed = capabilities(request.user)
    if not allowed:
        raise PermissionDenied("O seu perfil não tem acesso à aplicação.")
    references = (
        Reference.objects.filter(active=True)
        if "stock_view" in allowed
        else Reference.objects.none()
    )
    totals = references.aggregate(total_stock=Sum("current_stock"), reference_count=Count("pk"))
    alerts = low_stock(references)
    daily = {
        kind: Count("pk", filter=Q(kind=kind))
        for kind in ("entry", "exit") if {"history_all", kind} & allowed
    }
    counts = confirmed_today(request.user).aggregate(**daily) if daily else {}
    pending = None
    if "admin" in allowed:
        pending = pending_for_review().aggregate(
            entry=Count("pk", filter=Q(payload__kind="entry")),
            exit=Count("pk", filter=Q(payload__kind="exit")),
        )
    return render(
        request,
        "web/home.html",
        {
            "section": "home",
            "total_stock": totals["total_stock"] or 0,
            "reference_count": totals["reference_count"],
            "alert_count": alerts.count(),
            "alerts": alerts.select_related("location", "sector")
            .annotate(shortfall=F("minimum") - F("current_stock"))
            .order_by(
                Case(When(current_stock=0, then=Value(0)), default=Value(1)),
                "-shortfall", Lower("name"), "pk",
            )[:5],
            "confirmed_counts": counts,
            "pending_counts": pending,
        },
    )


@login_required
@require_GET
def stock(request):
    form, references = stock_selection(request.user, request.GET)
    valid = form.is_valid()
    return render(
        request,
        "web/stock_results.html" if request.GET.get("partial") == "stock" else "web/stock.html",
        {
            "section": "stock",
            "form": form,
            "total_bottles": references.aggregate(total=Sum("current_stock", default=0))["total"],
            "export_available": valid,
            **_page(request, references),
        },
        status=200 if valid else 400,
    )


@login_required
@require_GET
def reference_detail(request, pk):
    require_access(request.user, "stock_view")
    allowed = capabilities(request.user)
    references = Reference.objects.select_related("location", "sector")
    if "catalog_manage" not in allowed:
        references = references.filter(active=True)
    reference = get_object_or_404(references, pk=pk)
    context = {"section": "stock", "reference": reference}
    if "history_all" in allowed:
        context["opening_balances"] = OpeningBalance.objects.filter(reference=reference).order_by("date", "pk")
    if {"history_all", "catalog_manage", "locations_manage"} <= allowed:
        changes = LocationChange.objects.filter(reference=reference, movement__isnull=True).select_related("changed_by")
        context.update(_page(request, changes.order_by("-changed_at", "-pk")))
    return render(request, "web/reference_detail.html", context)


@login_required
@require_GET
def history(request):
    form, movements = history_selection(request.user, request.GET)
    reference_id = form.cleaned_data.get("reference")
    page_data = _page(request, ledger_details(movements, request.user, reference_id), size=20)
    for movement in page_data["page_obj"]:
        prepare_ledger_entry(movement, reference_id=reference_id)
        prepare_document_links(movement, request.user)
    return render(
        request, "web/history.html",
        {"section": "history", "form": form, "reference_history": reference_id, **page_data},
        status=200 if form.is_valid() else 400,
    )


@login_required
@require_GET
def settings(request):
    channel = getattr(django_settings, "NATIVE_BACKUP_CHANNEL", None)
    return render(request, "web/settings.html", {"section": "settings", "native_backup_channel": channel if channel in {"synthetic", "release"} else None})


ADMINISTRATIVE_ACTIONS = {
    "account.created": "Conta criada", "account.updated": "Conta atualizada",
    "account.password_reset": "Reposição de palavra-passe",
    "profile.created": "Perfil criado", "profile.updated": "Perfil atualizado",
    "reference.created": "Referência criada", "reference.updated": "Referência atualizada",
    "reference.state_changed": "Estado da referência alterado",
    "location.created": "Localização criada", "location.updated": "Localização atualizada",
    "location.deleted": "Localização removida",
    "sector.created": "Setor criado", "sector.updated": "Setor atualizado", "sector.deleted": "Setor removido",
}
AUDIT_LABELS = {
    "user_id": "Conta", "profile_id": "Perfil", "reference_id": "Referência",
    "location_id": "Localização", "sector_id": "Setor", "name": "Designação",
    "role": "Tipo de conta", "profile": "Perfil", "active": "Ativo",
    "code": "Código", "box_capacity": "Capacidade por caixa", "minimum": "Stock mínimo",
    "capabilities": "Permissões",
}


def _audit_values(values, keys):
    if not isinstance(values, dict):
        return [(AUDIT_LABELS["active"], "Sim" if values else "Não")] if type(values) is bool else []
    rows = []
    for key in keys:
        if key in values and type(values[key]) in (str, bool, int, type(None)):
            value = values[key]
            if type(value) is bool:
                value = "Sim" if value else "Não"
            elif key == "role":
                value = {"admin": "Administrador", "viewer": "Consulta", "custom": "Personalizado"}.get(value, value)
            rows.append((AUDIT_LABELS[key], value))
    if "capabilities" in keys and isinstance(values.get("capabilities"), list):
        labels = [CAPABILITIES[key] for key in values["capabilities"] if isinstance(key, str) and key in CAPABILITIES]
        rows.append((AUDIT_LABELS["capabilities"], ", ".join(labels)))
    return rows


@administrator_required
@require_GET
def administrative_audit(request):
    events = AuditEvent.objects.filter(action__in=ADMINISTRATIVE_ACTIONS).select_related("actor").order_by("-pk")
    page_data = _page(request, events)
    for event in page_data["page_obj"]:
        event.action_label = ADMINISTRATIVE_ACTIONS[event.action]
        event.identifiers = _audit_values(event.details, ("user_id", "profile_id", "location_id", "sector_id"))
        if event.reference_id:
            event.identifiers.append((AUDIT_LABELS["reference_id"], event.reference_id))
        keys = ("name", "code", "active", "role", "profile", "location_id", "sector_id", "box_capacity", "minimum", "capabilities")
        event.before_values = _audit_values(event.details.get("before"), keys)
        event.after_values = _audit_values(event.details.get("after", event.details), keys)
    return render(request, "web/administrative_audit.html", {"section": "settings", **page_data})


FEATURES = {
    "entry": (
        "Entradas",
        "Rascunhos persistentes, várias referências, pessoas pesquisáveis e relatório opcional.",
    ),
    "exit": (
        "Saídas",
        "Conferência das quantidades, validação simples com PDF opcional ou assinatura com PDF obrigatório.",
    ),
    "inventory": (
        "Inventário físico",
        "Contagem em caixas e garrafas, motivo de ajuste e histórico de localização e setor.",
    ),
    "references": (
        "Referências",
        "Criação, edição e desativação com histórico preservado, capacidade de caixa e alertas opcionais.",
    ),
}


@administrator_required
@require_GET
def planned_feature(request, section):
    title, description = FEATURES[section]
    return render(
        request,
        "web/planned.html",
        {"section": section, "title": title, "description": description},
    )
