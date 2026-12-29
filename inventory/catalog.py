"""Administrative catalogue changes. These operations never adjust bottle balances."""

import re

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError

from accounts.permissions import require_access

from .models import AuditEvent, Location, LocationChange, Movement, Reference, Sector


def catalogue_lock():
    """Coordinate catalogue creation and publication of the first import on PostgreSQL."""
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [73194621])


def inventory_scope_key(location_id=None, sector_id=None):
    if sector_id is not None:
        return f"sector:{location_id}:{sector_id}"
    return f"location:{location_id}" if location_id is not None else "full"


def inventory_membership(location_id, sector_id, *, active=True):
    if not active:
        return set()
    keys = {"full", inventory_scope_key(location_id)}
    if sector_id is not None:
        keys.add(inventory_scope_key(location_id, sector_id))
    return keys


def inventory_scope_changes(before, after):
    changed = before ^ after
    return {"inventory_scopes": dict.fromkeys(sorted(changed), True)} if changed else {}


def _name(value):
    value = " ".join(value.split())
    if not value:
        raise ValidationError({"name": "Introduza uma designação."})
    return value


def _name_key(name):
    return " ".join(name.split()).casefold()


def matching_references(name):
    """Match globally without rewriting historical names or folding accents."""
    key = _name_key(name)
    if not key:
        return []
    return [
        reference
        for reference in Reference.objects.select_related("location").order_by("code")
        if _name_key(reference.name) == key
    ]


class DuplicateReferenceError(ValidationError):
    def __init__(self, matches):
        self.matches = matches
        super().__init__(
            {
                "name": "Já existem referências com esta designação. Reveja os registos existentes antes de criar uma nova referência.",
            }
        )


def _reference_state(reference):
    return {
        "code": reference.code,
        "name": reference.name,
        "box_capacity": reference.box_capacity,
        "location_id": reference.location_id,
        "sector_id": reference.sector_id,
        "minimum": reference.minimum,
        "active": reference.active,
    }


def _next_reference_code():
    # The advisory lock serializes writers and the database uniqueness remains
    # the final guard. Existing imported identifiers are retained unchanged.
    greatest = max(
        (
            int(match.group(1))
            for code in Reference.objects.values_list("code", flat=True)
            if (match := re.fullmatch(r"GAR-(\d+)", code))
        ),
        default=0,
    )
    return f"GAR-{greatest + 1:04d}"


@transaction.atomic
def save_reference(*, actor, data, reference_id=None):
    require_access(actor, "catalog_manage")
    catalogue_lock()
    name = _name(data["name"])
    if reference_id is None:
        matches = matching_references(name)
        if matches:
            raise DuplicateReferenceError(matches)
        reference = Reference(code=_next_reference_code(), current_stock=0)
        before = None
    else:
        reference = Reference.objects.select_for_update().get(pk=reference_id)
        before = _reference_state(reference)
        if _name_key(name) != _name_key(reference.name):
            matches = [match for match in matching_references(name) if match.pk != reference.pk]
            if matches:
                raise DuplicateReferenceError(matches)
    location = Location.objects.select_for_update().get(pk=data["location"].pk)
    sector = (
        Sector.objects.select_for_update().get(pk=data["sector"].pk) if data.get("sector") else None
    )
    if not location.active or (sector and not sector.active):
        raise ValidationError("Escolha uma localização e setor ativos.")
    if sector and sector.location_id != location.pk:
        raise ValidationError({"sector": "O setor não pertence à localização escolhida."})
    reference.name = name
    reference.box_capacity = data.get("box_capacity")
    reference.location = location
    reference.sector = sector
    reference.minimum = data.get("minimum") if data.get("alert_enabled") else None
    if data.get("alert_enabled") and reference.minimum is None:
        raise ValidationError({"minimum": "Defina o mínimo para ativar este alerta."})
    reference.full_clean()
    membership = inventory_membership(reference.location_id, reference.sector_id, active=reference.active)
    if before is None:
        reference.save()
        previous_membership = set()
    else:
        relevant = ("box_capacity", "location_id", "sector_id")
        previous_membership = inventory_membership(before["location_id"], before["sector_id"], active=before["active"])
        if any(before[field] != getattr(reference, field) for field in relevant):
            reference.stock_version += 1
        reference.save(update_fields=["name", "box_capacity", "location", "sector", "minimum", "stock_version"])
        if (before["location_id"], before["sector_id"]) != (
            reference.location_id,
            reference.sector_id,
        ):
            LocationChange.objects.create(
                reference=reference,
                location_before_id=before["location_id"],
                location_after=location,
                sector_before_id=before["sector_id"],
                sector_after=sector,
                changed_by=actor,
                reason="Alteração na ficha da referência.",
            )
    AuditEvent.objects.create(
        actor=actor,
        action="reference.created" if before is None else "reference.updated",
        reference=reference,
        details={"before": before, "after": _reference_state(reference), **inventory_scope_changes(previous_membership, membership)},
    )
    return reference


@transaction.atomic
def set_reference_active(*, actor, reference_id, active):
    require_access(actor, "catalog_manage")
    catalogue_lock()
    reference = Reference.objects.select_for_update().get(pk=reference_id)
    if not active and reference.current_stock != 0:
        raise ValidationError(
            "Não é possível desativar esta referência porque ainda existem garrafas em stock."
        )
    if reference.active != active:
        before = reference.active
        reference.active = active
        reference.stock_version += 1
        reference.save(update_fields=["active", "stock_version"])
        membership = inventory_membership(reference.location_id, reference.sector_id)
        AuditEvent.objects.create(
            actor=actor,
            action="reference.state_changed",
            reference=reference,
            details={"before": before, "after": active, **inventory_scope_changes(set(), membership)},
        )
    return reference


@transaction.atomic
def save_location(*, actor, data, location_id=None):
    require_access(actor, "locations_manage")
    catalogue_lock()
    location = (
        Location.objects.select_for_update().get(pk=location_id) if location_id else Location()
    )
    before = {"name": location.name, "active": location.active} if location.pk else None
    name = _name(data["name"])
    if Location.objects.filter(name__iexact=name).exclude(pk=location.pk).exists():
        raise ValidationError({"name": "Já existe uma localização com esta designação."})
    active = location.active if data.get("active") is None else data["active"]
    if location.pk and location.active and not active and (
        Reference.objects.filter(Q(location=location) | Q(sector__location=location)).exists()
        or location.sectors.filter(active=True).exists()
        or location.planned_lines.filter(movement__status="draft").exists()
    ):
        raise ValidationError({"active": "A localização está em utilização. Verifique as referências, setores ativos e operações em curso."})
    location.name = name
    location.active = active
    location.full_clean()
    location.save()
    AuditEvent.objects.create(
        actor=actor,
        action="location.updated" if before else "location.created",
        details={
            "location_id": location.pk, "before": before, "after": {"name": name, "active": active},
            **({"inventory_scopes": {inventory_scope_key(location.pk): True}}
               if before and before["active"] != active else {}),
        },
    )
    return location


@transaction.atomic
def save_sector(*, actor, data, sector_id=None):
    require_access(actor, "locations_manage")
    catalogue_lock()
    sector = Sector.objects.select_for_update().get(pk=sector_id) if sector_id else Sector()
    before = {"name": sector.name, "location_id": sector.location_id, "active": sector.active} if sector.pk else None
    location = Location.objects.select_for_update().get(pk=data["location"].pk)
    active = sector.active if data.get("active") is None else data["active"]
    if active and not location.active:
        raise ValidationError({"location": "Escolha uma localização ativa para um setor ativo."})
    if before and before["active"] and not active and (
        sector.references.exists() or sector.planned_lines.filter(movement__status="draft").exists()
    ):
        raise ValidationError({"active": "O setor está em utilização por referências ou operações em curso."})
    if before and before["location_id"] != location.pk:
        if (sector.references.exists() or sector.changes_from.exists() or sector.changes_to.exists()
                or sector.planned_lines.exists()
                or Movement.objects.filter(source_metadata__inventory_area__sector_id=sector.pk).exists()):
            raise ValidationError(
                {"location": "Não pode mover um setor com referências ou histórico associados."}
            )
    name = _name(data["name"])
    if Sector.objects.filter(location=location, name__iexact=name).exclude(pk=sector.pk).exists():
        raise ValidationError({"name": "Já existe um setor com esta designação na localização."})
    sector.name = name
    sector.location = location
    sector.active = active
    sector.full_clean()
    sector.save()
    AuditEvent.objects.create(
        actor=actor,
        action="sector.updated" if before else "sector.created",
        details={
            "sector_id": sector.pk,
            "before": before,
            "after": {"name": name, "location_id": location.pk, "active": active},
            **inventory_scope_changes(
                {inventory_scope_key(before["location_id"], sector.pk)} if before and before["active"] else set(),
                {inventory_scope_key(location.pk, sector.pk)} if active else set(),
            ),
        },
    )
    return sector


@transaction.atomic
def delete_location(*, actor, location_id):
    require_access(actor, "locations_manage")
    catalogue_lock()
    location = Location.objects.select_for_update().get(pk=location_id)
    if Reference.objects.filter(Q(location=location) | Q(sector__location=location)).exists():
        raise ValidationError(
            "Não pode remover uma localização com referências associadas, mesmo inativas."
        )
    if Movement.objects.filter(source_metadata__inventory_area__location_id=location.pk).exists():
        raise ValidationError("Não pode remover uma localização registada no âmbito de um inventário.")
    before = {"location_id": location.pk, "name": location.name}
    try:
        location.sectors.all().delete()
        location.delete()
    except ProtectedError as exc:
        raise ValidationError(
            "Não pode remover esta localização: existe histórico associado."
        ) from exc
    AuditEvent.objects.create(actor=actor, action="location.deleted", details=before)


@transaction.atomic
def delete_sector(*, actor, sector_id):
    require_access(actor, "locations_manage")
    catalogue_lock()
    sector = Sector.objects.select_for_update().get(pk=sector_id)
    if sector.references.exists():
        raise ValidationError(
            "Não pode remover um setor com referências associadas, mesmo inativas."
        )
    if Movement.objects.filter(source_metadata__inventory_area__sector_id=sector.pk).exists():
        raise ValidationError("Não pode remover um setor registado no âmbito de um inventário.")
    before = {"sector_id": sector.pk, "name": sector.name, "location_id": sector.location_id}
    try:
        sector.delete()
    except ProtectedError as exc:
        raise ValidationError("Não pode remover este setor: existe histórico associado.") from exc
    AuditEvent.objects.create(actor=actor, action="sector.deleted", details=before)
