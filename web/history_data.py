"""Presentation of the ledger using immutable movement and document evidence."""

from django.db.models import CharField, OuterRef, Prefetch, Subquery
from django.db.models.fields.json import KT
from django.db.models.functions import Cast

from inventory.models import AuditEvent, Document, LocationChange
from inventory.reporting import can_regenerate, with_file_status

from .queries import history_lines


def document_records():
    checks = (
        AuditEvent.objects.filter(
            movement_id=OuterRef("movement_id"),
            action__in=("document.integrity_failed", "document.opened", "document.file_regenerated"),
        )
        .alias(document_key=KT("details__document_id"))
        .filter(document_key=Cast(OuterRef("pk"), CharField()))
        .order_by("-pk")
    )
    return with_file_status(Document.objects.filter(kind__in=("pdf", "signature"))).annotate(
        last_check=Subquery(checks.values("action")[:1]),
    )


def ledger_details(query, actor, reference_id=None):
    lines = history_lines(actor).select_related("reference").prefetch_related("sources").order_by("pk")
    if reference_id:
        lines = lines.filter(reference_id=reference_id)
    return query.select_related("person", "created_by", "confirmed_by", "correction_of", "report_number").prefetch_related(
        Prefetch("lines", queryset=lines),
        Prefetch("documents", queryset=document_records()),
        Prefetch("location_changes", queryset=LocationChange.objects.select_related("reference").order_by("changed_at", "pk")),
    )


def historical_positions(movement):
    positions = {}
    for document in movement.documents.all():
        if document.kind == "pdf":
            for line in document.metadata.get("lines", []):
                if not line.get("code"):
                    continue
                position = {field: line[field] for field in ("location", "sector") if line.get(field)}
                # The old PDF renderer also wrote nulls when the source had no place.
                # Only a recorded location makes its explicit null sector unambiguous.
                if position.get("location") and "sector" in line and line["sector"] is None:
                    position["sector"] = None
                positions[line["code"]] = position
    for code, position in movement.source_metadata.get("history_positions", {}).items():
        positions[code] = {**positions.get(code, {}), **position}
    last_positions = {}
    for change in movement.location_changes.all():
        code = change.reference.code
        order = (change.changed_at, change.pk)
        if code not in last_positions or order > last_positions[code][0]:
            last_positions[code] = (order, change.after_snapshot)
    for code, (_, snapshot) in last_positions.items():
        positions[code] = {**snapshot, **positions.get(code, {})}
    return positions


def position_label(snapshot, field):
    value = snapshot.get(field)
    if isinstance(value, str) and value.strip():
        return value
    if field in snapshot and value is None:
        return "Sem localização" if field == "location" else "Sem setor"
    return "Localização desconhecida" if field == "location" else "Setor desconhecido"


def prepare_ledger_entry(movement, *, reference_id=None):
    positions = historical_positions(movement)
    transfers = {}
    movement.history_changes = [
        change for change in movement.location_changes.all()
        if not reference_id or change.reference_id == reference_id
    ]
    for change in movement.history_changes:
        transfers.setdefault(change.reference_id, []).append(change)
    for line in movement.lines.all():
        line.history_position = positions.get(line.reference.code, {})
        line.history_transfers = transfers.get(line.reference_id, [])


def prepare_document_links(movement, actor):
    movement.history_has_pdf = False
    for document in movement.documents.all():
        if document.kind == "pdf":
            movement.history_has_pdf = True
            document.allow_regenerate = document.can_reproduce and can_regenerate(actor, document)
