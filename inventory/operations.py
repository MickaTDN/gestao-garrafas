"""Owned drafts, revision checks and explicit review, without quantitative effects."""

import uuid

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from accounts.permissions import require_operation, visible_movements

from .models import AuditEvent, Movement, MovementLine, Reference
from .services import (
    bottle_total,
    inventory_references,
    locked_lines,
    movement_plans,
    owned_draft,
    reference_state,
    resolve_person,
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
            state = reference_state(ref)
            recorded_position = (line.count_basis.get("location"), line.count_basis.get("sector"))
            if total is not None and line.count_basis and line.count_basis != state and not recheck:
                # Ordinary saves, including edits to quantities, cannot acknowledge a stale count.
                if changed or line.pk in check_ids:
                    raise ValidationError(
                        f"{ref.code}: o stock ou configuração mudou. Confira a contagem com o stock atual."
                    )
            if changed or recheck or not line.count_basis:
                # Web supplies a signed snapshot of what the counter actually saw.
                basis = row.get("basis", state)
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
                if total is None or not ref.active or line.count_basis != reference_state(ref):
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
    movement.review_snapshot = {str(pk): reference_state(ref) for pk, ref in references.items()}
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
