"""Owned drafts, revision checks and explicit review, without quantitative effects."""

import hashlib
import json
import uuid

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from accounts.permissions import require_operation, visible_movements

from .models import AuditEvent, Movement, MovementLine, Reference
from .services import (
    bottle_total,
    inventory_count_state,
    inventory_references,
    inventory_scope_changed,
    inventory_scope_state,
    locked_lines,
    movement_plans,
    owned_draft,
    resolve_person,
    review_reference_state,
    validate_inventory_transfer,
)


def _lock():
    from .catalog import catalogue_lock

    catalogue_lock()


def _revision(movement, revision):
    if type(revision) is not int or movement.revision != revision:
        raise ValidationError("O rascunho foi alterado noutra janela. Reabra-o antes de guardar.")


def _invalidate(movement):
    movement.revision += 1
    movement.review_token = None
    movement.review_snapshot = {}
    movement.save()


@transaction.atomic
def create_draft(
    *, actor, kind, inventory_scope="partial", references=None, correction_of=None, reason="",
    scope_location=None, scope_sector=None,
):
    require_operation(actor, kind)
    _lock()
    if kind not in ("entry", "exit", "inventory") or inventory_scope not in ("partial", "full"):
        raise ValidationError("Tipo de operação inválido.")
    if correction_of and (
        kind != "inventory" or correction_of.status != "confirmed" or not reason.strip()
    ):
        raise ValidationError("A correção exige um movimento confirmado e um motivo.")
    if (
        correction_of
        and not visible_movements(actor, Movement.objects.filter(pk=correction_of.pk)).exists()
    ):
        raise PermissionDenied("O movimento a corrigir não está autorizado para o seu perfil.")
    area = {}
    if scope_location is not None or scope_sector is not None:
        if kind != "inventory" or inventory_scope != "partial" or scope_location is None or correction_of:
            raise ValidationError("Âmbito de localização inválido.")
        area = {
            "location_id": scope_location.pk,
            "location": scope_location.name,
            "sector_id": scope_sector.pk if scope_sector else None,
            "sector": scope_sector.name if scope_sector else None,
        }
        references = inventory_references(area["location_id"], area["sector_id"])
    elif kind == "inventory" and inventory_scope == "full":
        references = inventory_references()
    if (area or kind == "inventory" and inventory_scope == "full") and not references.exists():
        raise ValidationError("O âmbito escolhido não tem referências ativas para contar.")
    movement = Movement.objects.create(
        kind=kind,
        created_by=actor,
        created_at=timezone.now(),
        workflow_version=1,
        inventory_scope=inventory_scope,
        correction_of=correction_of,
        reason=reason.strip(),
        report_requested=kind == "exit",
        source_metadata={"inventory_area": area} if area else {},
    )
    for ref in references or []:
        if not ref.active:
            raise ValidationError("Não é possível selecionar referências inativas.")
        if correction_of and not correction_of.lines.filter(reference=ref).exists():
            raise ValidationError("Referência fora do movimento a corrigir.")
        MovementLine.objects.create(
            movement=movement,
            reference=ref,
            box_capacity=ref.box_capacity,
            target_location=ref.location,
            target_sector=ref.sector,
        )
    AuditEvent.objects.create(
        actor=actor,
        movement=movement,
        action="movement.created",
        details={
            "kind": kind,
            "scope": inventory_scope,
            **({"inventory_area": area} if area else {}),
            "correction_of": correction_of.pk if correction_of else None,
        },
    )
    return movement


@transaction.atomic
def save_draft(
    movement_id,
    *,
    actor,
    revision,
    header,
    rows=(),
    add_ids=(),
    remove_ids=(),
    recheck=False,
    check_ids=(),
):
    require_operation(actor)
    _lock()
    movement = Movement.objects.select_for_update().get(pk=movement_id)
    owned_draft(movement, actor)
    _revision(movement, revision)
    movement.draft_person_name = " ".join(
        header.get("person_name", movement.draft_person_name).split()
    )
    if len(movement.draft_person_name) > 200:
        raise ValidationError("Nome demasiado longo.")
    movement.person = (
        resolve_person(movement.draft_person_name) if movement.draft_person_name else None
    )
    if not movement.local_entry:
        movement.date = header.get("date") or movement.date or timezone.localdate()
    movement.reason = header.get("reason", movement.reason).strip()
    movement.report_requested = movement.kind == "exit" or bool(header.get("report_requested"))
    # Validation cannot be selected/forged by an edit request. Only review enables simple confirmation.
    movement.validation = ""
    if movement.correction_of_id and not movement.reason:
        raise ValidationError("A correção exige um motivo obrigatório.")
    lines, references = locked_lines(movement)
    by_id = {line.pk: line for line in lines}
    if len({row["id"] for row in rows}) != len(rows):
        raise ValidationError("Linhas repetidas no pedido.")
    if not set(check_ids).issubset({row["id"] for row in rows}) or set(check_ids) & set(remove_ids):
        raise ValidationError("Linha inválida para confirmar quantidade.")
    for row in rows:
        if row["id"] not in by_id:
            raise ValidationError("Linha não pertence a este rascunho.")
        line = by_id[row["id"]]
        ref = references[line.reference_id]
        boxes, units = row.get("boxes"), row.get("units")
        total = bottle_total(boxes, units, ref.box_capacity)
        changed = (boxes, units, line.box_capacity) != (line.boxes, line.units, ref.box_capacity)
        if changed:
            line.quantity_checked = False
        if line.pk in check_ids and movement.kind != "inventory":
            if (
                movement.kind not in ("entry", "exit")
                or total is None
                or total <= 0
                or not ref.active
            ):
                raise ValidationError("Confirme uma quantidade positiva numa referência ativa.")
            if movement.kind == "exit" and total > ref.current_stock:
                raise ValidationError("Stock insuficiente para confirmar esta quantidade.")
            line.quantity_checked = True
        if movement.kind == "inventory":
            state = review_reference_state(movement, ref)
            recorded = inventory_count_state(line.count_basis)
            recorded_position = (recorded.get("location"), recorded.get("sector"))
            if total is not None and recorded and recorded != state and not recheck:
                # Ordinary saves, including edits to quantities, cannot acknowledge a stale count.
                if changed or line.pk in check_ids:
                    raise ValidationError(
                        f"{ref.code}: o stock ou configuração mudou. Confira a contagem com o stock atual."
                    )
            if changed or recheck or not line.count_basis:
                # Web supplies a signed snapshot of what the counter actually saw.
                basis = inventory_count_state(row.get("basis", state))
                if total is not None and basis != state:
                    raise ValidationError(
                        f"{ref.code}: stock ou configuração mudou enquanto contava. Confira os valores atuais."
                    )
                line.count_basis = basis if total is not None else {}
            line.counted_quantity = total
            line.quantity = None  # Never treat a physical count as an adjustment.
            supplied_position = row.get("target_location") or row.get("target_sector")
            if supplied_position:
                target = row.get("target_location") or line.target_location or ref.location
                sector = row.get("target_sector")
            elif recorded_position == (None, None) and not line.reason:
                target, sector = ref.location, ref.sector
            else:
                target, sector = line.target_location or ref.location, line.target_sector
            if recheck and (
                not supplied_position
                or (target.pk, sector.pk if sector else None) == recorded_position
            ):
                target, sector = ref.location, ref.sector
            validate_inventory_transfer(
                actor=actor, movement=movement, reference=ref, location=target, sector=sector,
                reason=row.get("reason", ""),
            )
            if (target.pk, sector.pk if sector else None, row.get("reason", "").strip()) != (
                line.target_location_id,
                line.target_sector_id,
                line.reason,
            ) or recheck:
                line.quantity_checked = False
            line.target_location, line.target_sector = target, sector
            if line.target_sector and line.target_sector.location_id != line.target_location_id:
                raise ValidationError("O setor não pertence à localização escolhida.")
            if line.pk in check_ids:
                if total is None or not ref.active or inventory_count_state(line.count_basis) != state:
                    raise ValidationError(
                        "Confirme uma contagem física, incluindo zero, numa referência ativa e com stock conferido."
                    )
                if total != ref.current_stock and not (
                    row.get("reason", "").strip() or movement.reason
                ):
                    raise ValidationError("Indique um motivo para a diferença de inventário.")
                line.quantity_checked = True
        else:
            line.quantity = (
                None if total is None else total * (1 if movement.kind == "entry" else -1)
            )
        line.boxes, line.units, line.box_capacity = boxes, units, ref.box_capacity
        line.reason = row.get("reason", "").strip()
        line.save()
    remove_ids = set(remove_ids)
    if not remove_ids.issubset(by_id):
        raise ValidationError("Linha inválida para remoção.")
    if remove_ids and movement.fixed_inventory_scope:
        raise ValidationError("Um inventário de âmbito fixo deve contar todas as referências abrangidas.")
    movement.lines.filter(pk__in=remove_ids).delete()
    add_ids = set(add_ids)
    refs = list(Reference.objects.filter(pk__in=add_ids).order_by("pk"))
    if len(refs) != len(add_ids) or any(not ref.active for ref in refs):
        raise ValidationError("Selecione apenas referências ativas existentes.")
    if movement.fixed_inventory_scope and add_ids:
        raise ValidationError("O âmbito do inventário foi fixado na criação.")
    for ref in refs:
        if (
            movement.correction_of_id
            and not movement.correction_of.lines.filter(reference=ref).exists()
        ):
            raise ValidationError("Referência fora do movimento original.")
        movement.lines.get_or_create(
            reference=ref,
            defaults={
                "box_capacity": ref.box_capacity,
                "target_location": ref.location,
                "target_sector": ref.sector,
            },
        )
    _invalidate(movement)
    AuditEvent.objects.create(
        actor=actor,
        movement=movement,
        action="movement.draft_saved",
        details={
            "revision": movement.revision,
            "rechecked": bool(recheck),
            "quantity_checked": list(check_ids),
        },
    )
    return movement


@transaction.atomic
def inventory_reconciliation(movement_id, *, actor, revision=None, digest=None, request_id=None):
    """Preview or apply the same scope change under the normal inventory locks."""
    require_operation(actor, "inventory")
    _lock()
    movement = Movement.objects.select_for_update().get(pk=movement_id)
    owned_draft(movement, actor)
    if not movement.fixed_inventory_scope:
        raise ValidationError("A reconciliação aplica-se a inventários com âmbito fixo.")
    today = timezone.localdate()
    if movement.date != today or timezone.localtime(movement.created_at).date() != today:
        raise ValidationError("Só pode reconciliar um inventário no próprio dia operacional.")
    if request_id is not None:
        previous = movement.audit_events.filter(
            action="movement.inventory_reconciled", actor=actor, details__request_id=request_id,
        ).first()
        if previous:
            return previous.details["summary"]
        _revision(movement, revision)

    lines, refs = locked_lines(movement)
    expected, version = inventory_scope_state(movement)
    current = expected.in_bulk()
    added = sorted(current.keys() - refs.keys())
    removed = [line for line in lines if line.reference_id not in current]
    if not (added or removed or inventory_scope_changed(movement, version)):
        raise ValidationError("O âmbito permanece inalterado.")
    counted = [
        line for line in lines if line.reference_id in current and line.counted_quantity is not None
    ]
    invalidated = [
        line for line in counted
        if inventory_count_state(line.count_basis) != review_reference_state(movement, current[line.reference_id])
    ]
    invalid_ids = {line.pk for line in invalidated}
    preserved = [line.reference_id for line in counted if line.pk not in invalid_ids]
    summary = {
        "preserved": len(preserved), "invalidated": len(invalidated),
        "added": len(added), "removed": len(removed),
        "pending": len(current) - len(preserved),
    }
    fingerprint = hashlib.sha256(json.dumps({
        "scope_version": version, "revision": movement.revision,
        "current": {pk: review_reference_state(movement, ref) for pk, ref in current.items()},
    }, sort_keys=True).encode()).hexdigest()
    if request_id is None:
        return {
            "movement": movement, "revision": movement.revision, "digest": fingerprint,
            "summary": summary, "removed": [refs[line.reference_id] for line in removed],
        }
    if digest != fingerprint:
        raise ValidationError("O stock ou o catálogo mudou desde a pré-visualização. Reveja a reconciliação.")

    def evidence(line):
        return {
            "line_id": line.pk, "reference_id": line.reference_id, "code": refs[line.reference_id].code,
            "name": refs[line.reference_id].name, "counted_quantity": line.counted_quantity,
            "boxes": line.boxes, "units": line.units, "box_capacity": line.box_capacity,
            "count_basis": line.count_basis, "quantity_checked": line.quantity_checked, "reason": line.reason,
            "target_location_id": line.target_location_id, "target_sector_id": line.target_sector_id,
        }

    AuditEvent.objects.create(
        actor=actor, movement=movement, action="movement.inventory_reconciled",
        details={
            "request_id": request_id, "revision": movement.revision, "scope_version": version,
            "summary": summary, "preserved_reference_ids": preserved, "added_reference_ids": added,
            "invalidated": [evidence(line) for line in invalidated], "removed": [evidence(line) for line in removed],
        },
    )
    movement.lines.filter(pk__in=[line.pk for line in removed]).delete()
    for line in invalidated:
        ref = current[line.reference_id]
        line.boxes = line.units = line.counted_quantity = line.quantity = None
        line.box_capacity = ref.box_capacity
        line.count_basis = {}
        line.reason = ""
        line.quantity_checked = False
        line.target_location_id, line.target_sector_id = ref.location_id, ref.sector_id
    MovementLine.objects.bulk_update(invalidated, [
        "boxes", "units", "counted_quantity", "quantity", "box_capacity", "count_basis", "reason",
        "quantity_checked", "target_location", "target_sector",
    ])
    MovementLine.objects.bulk_create([
        MovementLine(
            movement=movement, reference=current[pk], box_capacity=current[pk].box_capacity,
            target_location_id=current[pk].location_id, target_sector_id=current[pk].sector_id,
        )
        for pk in added
    ])
    if timezone.localdate() != today:
        raise ValidationError("O dia mudou durante a reconciliação. O rascunho foi preservado.")
    movement.source_metadata = {**movement.source_metadata, "inventory_scope_version": version}
    _invalidate(movement)
    return summary


@transaction.atomic
def review_draft(movement_id, *, actor, revision):
    require_operation(actor)
    _lock()
    movement = Movement.objects.select_for_update().get(pk=movement_id)
    owned_draft(movement, actor)
    _revision(movement, revision)
    if movement.kind in ("exit", "inventory"):
        movement.validation = Movement.Validation.SIMPLE
    lines, references = locked_lines(movement)
    plans = movement_plans(movement, lines, references, actor=actor)
    movement.review_token = uuid.uuid4()
    movement.review_snapshot = {str(pk): review_reference_state(movement, ref) for pk, ref in references.items()}
    review_day = timezone.localdate()
    if movement.local_entry:
        movement.review_snapshot["__official_date__"] = review_day.isoformat()
    from .proposals import snapshot

    proposals = snapshot(movement, actor=actor)
    if proposals:
        movement.review_snapshot["__proposals__"] = proposals
    movement.save()
    if movement.local_entry and (
        movement.date != review_day or timezone.localtime(movement.created_at).date() != review_day
    ):
        AuditEvent.objects.create(
            actor=actor, movement=movement, action="movement.entry_resumed",
            details={
                "draft_date": movement.date.isoformat(),
                "created_at": movement.created_at.isoformat(),
                "review_date": review_day.isoformat(),
                "revision": revision,
            },
        )
    AuditEvent.objects.create(
        actor=actor, movement=movement, action="movement.reviewed", details={"revision": revision}
    )
    return movement, plans


@transaction.atomic
def cancel_draft(movement_id, *, actor, revision):
    require_operation(actor)
    _lock()
    movement = Movement.objects.select_for_update().get(pk=movement_id)
    owned_draft(movement, actor)
    _revision(movement, revision)
    movement.status = Movement.Status.CANCELLED
    movement.review_token = None
    movement.review_snapshot = {}
    movement.save()
    AuditEvent.objects.create(
        actor=actor, movement=movement, action="movement.cancelled", details={"revision": revision}
    )
    return movement
