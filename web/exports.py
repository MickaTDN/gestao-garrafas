"""Filtered XLSX downloads. No document bytes, credentials or raw import payloads."""

import io

from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import render
from django.views.decorators.http import require_GET
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

from accounts.permissions import HISTORY_CAPABILITIES, capabilities
from inventory.models import (
    AuditEvent,
    Document,
    Location,
    LocationChange,
    MovementLine,
    Reference,
    Sector,
)

from .catalog_forms import StyledFieldsMixin
from .history_data import historical_positions, ledger_details, position_label, prepare_ledger_entry
from .queries import confirmed_movements, history_selection, stock_selection
from .views import permission_required

DATASETS = {
    "stock": "Stock atual ativo",
    "references": "Referências ativas e inativas",
    "locations": "Localizações e setores",
    "history": "Histórico confirmado e ajustes",
    "transfers": "Transferências de localização e setor",
}


def _standalone_transfers_allowed(allowed):
    return {"history_all", "catalog_manage", "locations_manage"} <= allowed


def _allowed_datasets(allowed):
    return {
        key
        for key, permitted in (
            ("stock", "stock_view" in allowed),
            ("references", "catalog_manage" in allowed),
            ("locations", "locations_manage" in allowed),
            ("history", bool(allowed & HISTORY_CAPABILITIES)),
            ("transfers", bool(allowed & HISTORY_CAPABILITIES)),
        )
        if permitted
    }


class ExportForm(StyledFieldsMixin, forms.Form):
    dataset = forms.ChoiceField(label="Dados a exportar", choices=list(DATASETS.items()))
    q = forms.CharField(label="Referência: código ou designação", required=False, max_length=250)
    location = forms.ModelChoiceField(
        label="Localização", queryset=Location.objects.all(), required=False
    )
    sector = forms.ModelChoiceField(label="Setor", queryset=Sector.objects.all(), required=False)
    start = forms.DateField(
        label="Desde", required=False, widget=forms.DateInput(attrs={"type": "date"})
    )
    end = forms.DateField(
        label="Até", required=False, widget=forms.DateInput(attrs={"type": "date"})
    )
    state = forms.ChoiceField(
        label="Estado das referências",
        choices=[("", "Ambos"), ("active", "Ativas"), ("inactive", "Inativas")],
        required=False,
    )

    def __init__(self, *args, allowed, datasets, movements, **kwargs):
        super().__init__(*args, **kwargs)
        self.allowed = allowed
        self.fields["dataset"].choices = [(key, label) for key, label in DATASETS.items() if key in datasets]
        if "locations_manage" in allowed:
            return
        # A filter's choices must not disclose locations from somebody else's
        # history. Retain the locations on the movements the actor can read.
        used = (
            Q(planned_lines__movement__in=movements)
            | Q(changes_from__movement__in=movements)
            | Q(changes_to__movement__in=movements)
        )
        if allowed & {"stock_view", "catalog_manage"}:
            used |= Q(active=True)
        if "catalog_manage" in allowed:
            used |= Q(references__isnull=False)
        self.fields["location"].queryset = Location.objects.filter(used).distinct()
        self.fields["sector"].queryset = Sector.objects.filter(used).distinct()

    def clean(self):
        data = super().clean()
        if data.get("dataset") in {"history", "transfers"} and data.get("state") and "catalog_manage" not in self.allowed:
            raise PermissionDenied("O seu perfil não pode filtrar o histórico pelo estado atual da referência.")
        if data.get("dataset") == "locations" and (data.get("q") or data.get("state")):
            if not self.allowed & {"stock_view", "catalog_manage"} or (
                data.get("state") == "inactive" and "catalog_manage" not in self.allowed
            ):
                raise PermissionDenied("O seu perfil não pode pesquisar essas referências.")
        if data.get("start") and data.get("end") and data["start"] > data["end"]:
            raise forms.ValidationError("O início do período deve ser anterior ao fim.")
        if (
            data.get("sector")
            and data.get("location")
            and data["sector"].location_id != data["location"].pk
        ):
            raise forms.ValidationError("O setor não pertence à localização escolhida.")
        if data.get("dataset") in ("stock", "references", "locations") and (
            data.get("start") or data.get("end")
        ):
            raise forms.ValidationError("O período aplica-se apenas a histórico e transferências.")
        if data.get("dataset") == "stock" and data.get("state") == "inactive":
            raise forms.ValidationError(
                "O stock normal inclui apenas referências ativas; use Referências para exportar inativas."
            )
        return data


def text_cell(value):
    if not isinstance(value, str):
        return value
    value = ILLEGAL_CHARACTERS_RE.sub("", value)
    if len(value) > 32766:
        raise ValidationError(
            "Um texto excede o limite de célula do Excel. Restrinja os filtros ou reveja o campo."
        )
    if value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@")):
        value = "'" + value
    return value


def equivalent(quantity, capacity):
    return divmod(quantity, capacity) if quantity is not None and capacity else (None, None)


def _reference_filter(query, data, prefix=""):
    if data["q"]:
        query = query.filter(
            Q(**{prefix + "code__icontains": data["q"]})
            | Q(**{prefix + "name__icontains": data["q"]})
        )
    if data["state"]:
        query = query.filter(**{prefix + "active": data["state"] == "active"})
    return query


def reference_rows(references):
    yield [
        "Código",
        "Designação",
        "Estado",
        "Localização atual",
        "Setor atual",
        "Garrafas por caixa",
        "Stock (garrafas)",
        "Caixas completas",
        "Garrafas soltas",
        "Alerta mínimo (vazio = desligado)",
    ]
    for ref in references.iterator():
        yield [
            ref.code,
            ref.name,
            "Ativa" if ref.active else "Inativa",
            ref.location.name,
            ref.sector.name if ref.sector else None,
            ref.box_capacity,
            ref.current_stock,
            *equivalent(ref.current_stock, ref.box_capacity),
            ref.minimum,
        ]


def export_rows(data, *, allowed, movements):
    kind = data["dataset"]
    if kind in ("stock", "references"):
        refs = _reference_filter(
            Reference.objects.select_related("location", "sector").order_by("code"), data
        )
        if kind == "stock":
            refs = refs.filter(active=True)
        if data["location"]:
            refs = refs.filter(location=data["location"])
        if data["sector"]:
            refs = refs.filter(sector=data["sector"])
        yield from reference_rows(refs)
    elif kind == "locations":
        sectors = Sector.objects.select_related("location").order_by("location_id", "pk")
        locations = Location.objects.all()
        if data["location"]:
            sectors = sectors.filter(location=data["location"])
            locations = locations.filter(pk=data["location"].pk)
        if data["sector"]:
            sectors = sectors.filter(pk=data["sector"].pk)
            locations = locations.filter(pk=data["sector"].location_id)
        if data["q"] or data["state"]:
            refs = _reference_filter(Reference.objects.all(), data)
            if "catalog_manage" not in allowed:
                refs = refs.filter(active=True)
            locations = locations.filter(references__in=refs).distinct()
            sectors = sectors.filter(references__in=refs).distinct()
        yield ["Localização", "Localização ativa", "Setor", "Setor ativo"]
        seen = set()
        for sector in sectors.iterator():
            seen.add(sector.location_id)
            yield [sector.location.name, sector.location.active, sector.name, sector.active]
        if not data["sector"]:
            for loc in locations.exclude(pk__in=seen):
                yield [loc.name, loc.active, None, None]
    elif kind == "history":
        lines = _reference_filter(
            MovementLine.objects.filter(movement__in=movements)
            .select_related(
                "movement__confirmed_by",
                "movement__created_by",
                "movement__person",
                "reference",
                "target_location",
                "target_sector",
            )
            .prefetch_related(
                Prefetch("movement__documents", queryset=Document.objects.only("movement_id", "kind", "metadata")),
                "movement__location_changes__reference",
            )
            .order_by("movement__date", "movement_id", "reference__code"),
            {**data, "q": ""},
            "reference__",
        )
        if data["q"]:
            lines = lines.filter(
                Q(reference_name__icontains=data["q"]) | Q(reference__code__icontains=data["q"])
            )
        if data["location"]:
            lines = lines.filter(target_location=data["location"])
        if data["sector"]:
            lines = lines.filter(target_sector=data["sector"])
        if data["start"]:
            lines = lines.filter(movement__date__gte=data["start"])
        if data["end"]:
            lines = lines.filter(movement__date__lte=data["end"])
        yield [
            "Movimento",
            "Tipo",
            "Data",
            "Instante (quando conhecido)",
            "Responsável",
            "Pessoa",
            "Código",
            "Designação histórica",
            "Capacidade histórica",
            "Caixas introduzidas",
            "Garrafas soltas introduzidas",
            "Contagem física",
            "Variação (garrafas)",
            "Stock anterior",
            "Stock final",
            "Caixas completas finais",
            "Unidades finais",
            "Motivo",
            "Localização na linha",
            "Setor na linha",
            "Correção de",
            "Documento original",
            "Etiqueta original",
            "Lote Excel",
            "Coluna Excel",
        ]
        last_movement, positions = None, {}
        for line in lines.iterator(chunk_size=200):
            mov = line.movement
            if mov.pk != last_movement:
                positions = historical_positions(mov)
                last_movement = mov.pk
            position = positions.get(line.reference.code, {})
            actor = mov.confirmed_by or mov.created_by
            yield [
                mov.pk,
                mov.get_kind_display(),
                mov.date,
                mov.occurred_at.isoformat() if mov.occurred_at else None,
                mov.source_metadata.get("history_responsible") or (actor.username if actor else None),
                mov.person_name or (mov.person.name if mov.person else None),
                line.reference.code,
                line.reference_name or None,
                line.box_capacity,
                line.boxes,
                line.units,
                line.counted_quantity,
                line.quantity,
                line.stock_before,
                line.stock_after,
                *equivalent(line.stock_after, line.box_capacity),
                line.reason or mov.reason or None,
                position_label(position, "location"),
                position_label(position, "sector"),
                mov.correction_of_id,
                mov.document_number or None,
                mov.original_label or None,
                mov.import_batch_id,
                mov.source_column,
            ]
    else:
        visible = Q(movement__in=movements)
        if _standalone_transfers_allowed(allowed):
            visible |= Q(movement__isnull=True)
        changes = _reference_filter(
            LocationChange.objects.filter(visible)
            .select_related("reference", "changed_by")
            .order_by("changed_at", "pk"),
            data,
            "reference__",
        )
        if data["location"]:
            changes = changes.filter(
                Q(location_before=data["location"]) | Q(location_after=data["location"])
            )
        if data["sector"]:
            changes = changes.filter(
                Q(sector_before=data["sector"]) | Q(sector_after=data["sector"])
            )
        if data["start"]:
            changes = changes.filter(changed_at__date__gte=data["start"])
        if data["end"]:
            changes = changes.filter(changed_at__date__lte=data["end"])
        yield [
            "Data",
            "Responsável",
            "Código",
            "Movimento",
            "Localização anterior",
            "Setor anterior",
            "Localização final",
            "Setor final",
            "Motivo",
            "Impacto quantitativo da transferência",
        ]
        for change in changes.iterator():
            yield [
                change.changed_at.isoformat(),
                change.changed_by.username,
                change.reference.code,
                change.movement_id,
                position_label(change.before_snapshot, "location"),
                position_label(change.before_snapshot, "sector"),
                position_label(change.after_snapshot, "location"),
                position_label(change.after_snapshot, "sector"),
                change.reason,
                0,
            ]


def build_workbook(rows):
    book = Workbook(write_only=True)
    sheet = book.create_sheet("Dados")
    for index, row in enumerate(rows):
        if index > 100000:
            raise ValidationError("A exportação excede 100 000 linhas. Restrinja os filtros.")
        sheet.append([text_cell(value) for value in row])
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def _download(actor, dataset, rows, *, filtered=False):
    payload = build_workbook(rows)
    AuditEvent.objects.create(
        actor=actor,
        action="export.created",
        details={"dataset": dataset, **({"scope": "filtered"} if filtered else {})},
    )
    response = HttpResponse(
        payload,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    suffix = "-filtrado" if filtered else ""
    response["Content-Disposition"] = f'attachment; filename="gestao-garrafas-{dataset}{suffix}.xlsx"'
    return response


@require_GET
@transaction.atomic
@permission_required("export")
def stock_export(request):
    form, references = stock_selection(request.user, request.GET)
    if not form.is_valid():
        return HttpResponseBadRequest("Corrija os filtros da consulta de stock antes de exportar.")
    try:
        return _download(request.user, "stock", reference_rows(references), filtered=True)
    except ValidationError as error:
        return HttpResponseBadRequest(" ".join(error.messages))


@require_GET
@transaction.atomic
@permission_required("export")
def history_export(request):
    form, movements = history_selection(request.user, request.GET)
    if not form.is_valid():
        return HttpResponseBadRequest("Corrija os filtros do histórico antes de exportar.")
    reference_id = form.cleaned_data["reference"]

    def rows():
        yield [
            "Movimento", "Estado", "Tipo", "Data", "Instante", "Responsável", "Pessoa",
            "Código", "Designação registada", "Capacidade", "Localização", "Setor",
            "Caixas introduzidas", "Garrafas soltas", "Contagem física", "Variação",
            "Stock anterior", "Stock final", "Motivo", "Documento original", "Correção de",
            "Localização anterior", "Setor anterior",
        ]
        for movement in ledger_details(movements, request.user, reference_id).iterator(chunk_size=200):
            prepare_ledger_entry(movement, reference_id=reference_id)
            actor = movement.confirmed_by or movement.created_by
            prefix = [
                movement.display_number, movement.get_status_display(),
                "Correção" if movement.correction_of_id else movement.get_kind_display(), movement.date,
                movement.occurred_at.isoformat() if movement.occurred_at else None,
                movement.source_metadata.get("history_responsible") or (actor.username if actor else None),
                movement.person_name or movement.draft_person_name or (movement.person.name if movement.person else None),
            ]
            for line in movement.lines.all() or (None,):
                attributes = [
                    line.reference.code, line.reference_name, line.box_capacity,
                    position_label(line.history_position, "location"),
                    position_label(line.history_position, "sector"), line.boxes, line.units,
                    line.counted_quantity, line.quantity if movement.status == "confirmed" else None,
                    line.stock_before, line.stock_after,
                ] if line else [None] * 11
                yield prefix + attributes + [
                    (line.reason if line else "") or movement.reason,
                    movement.document_number,
                    movement.correction_of.display_number if movement.correction_of_id else None,
                    *(
                        "\n".join(position_label(change.before_snapshot, field) for change in line.history_transfers)
                        if line and line.history_transfers else None
                        for field in ("location", "sector")
                    ),
                ]

    try:
        return _download(request.user, "history", rows(), filtered=True)
    except ValidationError as error:
        return HttpResponseBadRequest(" ".join(error.messages))


@require_GET
@transaction.atomic
@permission_required("export")
def export(request):
    allowed = capabilities(request.user)
    datasets = _allowed_datasets(allowed)
    requested = request.GET.getlist("dataset")
    if not datasets or any(key in DATASETS and key not in datasets for key in requested):
        raise PermissionDenied("O seu perfil não permite consultar estes dados.")
    if len(requested) > 1:
        return HttpResponse("Selecione apenas um conjunto de dados.", status=400)
    movements = confirmed_movements(request.user)
    form = ExportForm(request.GET or None, allowed=allowed, datasets=datasets, movements=movements)
    if request.GET and form.is_valid():
        try:
            return _download(
                request.user, form.cleaned_data["dataset"],
                export_rows(form.cleaned_data, allowed=allowed, movements=movements),
            )
        except ValidationError as error:
            form.add_error(None, error)
    return render(
        request,
        "web/export.html",
        {"section": "export", "form": form},
        status=400 if form.is_bound else 200,
    )
