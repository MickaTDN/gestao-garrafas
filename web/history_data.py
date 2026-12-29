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
        Prefetch("location_changes", queryset=LocationChange.objects.select_related("reference")),
    )


def historical_positions(movement):
    positions = {}
    for document in movement.documents.all():
        if document.kind == "pdf":
            for line in document.metadata.get("lines", []):
                if line.get("code") and "location" in line:
                    positions[line["code"]] = {"location": line["location"], "sector": line.get("sector")}
    positions.update(movement.source_metadata.get("history_positions", {}))
    for change in movement.location_changes.all():
        if change.after_snapshot:
            positions.setdefault(change.reference.code, change.after_snapshot)
    return positions


def prepare_ledger_entry(movement, *, reference_id=None):
    positions = historical_positions(movement)
    for line in movement.lines.all():
        position = positions.get(line.reference.code, {})
        line.history_location = position.get("location")
        line.history_sector = position.get("sector")
    movement.history_changes = [
        change for change in movement.location_changes.all()
        if not reference_id or change.reference_id == reference_id
    ]


def prepare_document_links(movement, actor):
    movement.history_has_pdf = False
    for document in movement.documents.all():
        if document.kind == "pdf":
            movement.history_has_pdf = True
            document.allow_regenerate = document.can_reproduce and can_regenerate(actor, document)
