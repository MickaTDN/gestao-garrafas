"""Authoritative stock transaction; drafts and reviews live in operations.py."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from .catalog import inventory_membership, inventory_scope_changes, inventory_scope_key
from .models import (
    AuditEvent,
    Location,
    LocationChange,
    Movement,
    Person,
    Reference,
    Sector,
    normalize_person_name,
)


def require_administrator(actor):
    from accounts.permissions import require_access

    require_access(actor, "admin")


def resolve_person(name):
    display = " ".join(name.split())
    if not display or len(display) > 200 or len(normalize_person_name(display)) > 200:
        raise ValidationError("Indique o nome da pessoa (até 200 caracteres).")
    return Person.objects.get_or_create(
        normalized_name=normalize_person_name(display), defaults={"name": display}
    )[0]


def reference_state(reference):
    # Version detects stock or catalogue rules changed and then restored (ABA).
    return {
        "stock": reference.current_stock,
        "version": reference.stock_version,
        "capacity": reference.box_capacity,
        "location": reference.location_id,
        "sector": reference.sector_id,
        "active": reference.active,
        "name": reference.name,
    }


def inventory_count_state(state):
    return {key: value for key, value in state.items() if key != "name"}


def review_reference_state(movement, reference):
    state = reference_state(reference)
    return inventory_count_state(state) if movement.kind == Movement.Kind.INVENTORY else state


def bottle_total(boxes, units, capacity):
    for value in (boxes, units):
        if value is not None and (type(value) is not int or value < 0 or value > 2147483647):
            raise ValidationError("Introduza quantidades inteiras não negativas.")
    if boxes is None and units is None:
        return None
    if boxes and capacity is None:
        raise ValidationError(
            "Capacidade da caixa por definir: introduza apenas garrafas individuais."
        )
    total = (boxes or 0) * (capacity or 0) + (units or 0)
    if total > 2147483647:
        raise ValidationError("Quantidade acima do limite permitido.")
    return total


def owned_draft(movement, actor):
    from accounts.permissions import require_operation

    require_operation(actor)
    if movement.kind not in ("entry", "exit", "inventory"):
        raise ValidationError("O histórico deve ser carregado pela importação reconciliada.")
    require_operation(actor, movement.kind)
    if movement.created_by_id and movement.created_by_id != actor.pk:
        raise PermissionDenied("Só pode alterar os seus próprios rascunhos.")
    if movement.status != Movement.Status.DRAFT:
        raise ValidationError("A operação já foi confirmada ou cancelada.")


def locked_lines(movement):
    lines = list(movement.lines.select_for_update().order_by("reference_id"))
    references = {
        ref.pk: ref
        for ref in Reference.objects.select_for_update()
        .filter(pk__in=[line.reference_id for line in lines])
        .order_by("pk")
    }
    return lines, references


def inventory_references(location_id=None, sector_id=None):
    refs = Reference.objects.filter(active=True)
    if location_id is not None:
        if not Location.objects.filter(pk=location_id, active=True).exists() or (
            sector_id is not None
            and not Sector.objects.filter(pk=sector_id, location_id=location_id, active=True).exists()
        ):
            raise ValidationError("A localização ou setor do inventário deixou de estar disponível.")
        refs = refs.filter(location_id=location_id)
        if sector_id is not None:
            refs = refs.filter(sector_id=sector_id)
    return refs


def validate_inventory_transfer(*, actor, movement, reference, location, sector, reason):
    if (location.pk, sector.pk if sector else None) == (reference.location_id, reference.sector_id):
        return
    from accounts.permissions import require_access

    require_access(actor, "locations_manage")
    if not (reason.strip() or movement.reason.strip()):
        raise ValidationError(f"{reference.code}: indique o motivo da transferência de localização ou setor.")


def inventory_scope_state(movement):
    area = movement.source_metadata.get("inventory_area", {})
    location_id, sector_id = area.get("location_id"), area.get("sector_id")
    expected = inventory_references(location_id, sector_id)
    version = AuditEvent.objects.filter(
        details__inventory_scopes__has_key=inventory_scope_key(location_id, sector_id),
    ).order_by("-pk").values_list("pk", flat=True).first() or 0
    return expected, version


def inventory_scope_changed(movement, version):
    baseline = movement.source_metadata.get("inventory_scope_version")
    if baseline is None:
        # Rascunhos existentes têm um evento de criação, anterior às mudanças posteriores.
        baseline = movement.audit_events.filter(action="movement.created").values_list("pk", flat=True).first() or 0
    return version > baseline


def validate_inventory_scope(movement, reference_ids):
    if movement.fixed_inventory_scope:
        expected, version = inventory_scope_state(movement)
        if inventory_scope_changed(movement, version) or set(expected.values_list("pk", flat=True)) != set(reference_ids):
            raise ValidationError(
                "O âmbito do inventário mudou. Reveja e confirme a reconciliação do âmbito antes de continuar."
            )


def movement_plans(movement, lines, references, *, actor, signed=False):
    """Validate everything before writing. Caller holds locks, including catalogue lock."""
    from .proposals import pending

    validate_inventory_scope(movement, references)
    if not lines and not (movement.kind == "entry" and pending(movement)):
        raise ValidationError("Adicione pelo menos uma referência.")
    if movement.kind in ("entry", "exit") and not movement.person_id:
        raise ValidationError("Indique a pessoa responsável.")
    if movement.validation == Movement.Validation.SIGNED and not signed:
        raise ValidationError("É necessária uma assinatura válida antes da confirmação.")
    if movement.kind == "exit" and movement.validation not in (
        Movement.Validation.SIMPLE,
        Movement.Validation.SIGNED,
    ):
        raise ValidationError("Confirme a conferência da saída antes de validar.")
    if movement.correction_of_id:
        if (
            movement.kind != "inventory"
            or not movement.reason.strip()
            or movement.correction_of.status != "confirmed"
        ):
            raise ValidationError(
                "Uma correção exige um movimento confirmado e um motivo obrigatório."
            )
        allowed = set(movement.correction_of.lines.values_list("reference_id", flat=True))
        if any(line.reference_id not in allowed for line in lines):
            raise ValidationError("A correção só pode abranger referências do movimento original.")
    plans = []
    conflicts = []
    for line in lines:
        ref = references[line.reference_id]
        if not ref.active:
            raise ValidationError(f"{ref.code}: não é possível movimentar uma referência inativa.")
        total = bottle_total(line.boxes, line.units, ref.box_capacity)
        if movement.workflow_version and line.box_capacity != ref.box_capacity:
            raise ValidationError(
                f"{ref.code}: a capacidade mudou. Edite e confira novamente as quantidades."
            )
        if movement.kind == "inventory":
            if total is None or line.counted_quantity is None:
                raise ValidationError(
                    f"{ref.code}: ainda não contado. Um campo vazio nunca significa zero."
                )
            if total != line.counted_quantity:
                raise ValidationError("As caixas e garrafas não correspondem à contagem física.")
            if inventory_count_state(line.count_basis) != review_reference_state(movement, ref):
                conflicts.append(
                    f"{ref.code}: stock na contagem {line.count_basis.get('stock', '—')}, stock atual {ref.current_stock}. Stock ou configuração alterados; volte a conferir explicitamente."
                )
                continue
            quantity = total - ref.current_stock
            if quantity and not (line.reason.strip() or movement.reason.strip()):
                raise ValidationError(f"{ref.code}: indique o motivo da diferença de inventário.")
        else:
            if movement.workflow_version:
                if total is None or total == 0:
                    raise ValidationError(f"{ref.code}: introduza uma quantidade superior a zero.")
                quantity = total if movement.kind == "entry" else -total
                if line.quantity != quantity:
                    raise ValidationError("As caixas e garrafas não correspondem à quantidade.")
            else:
                quantity = line.quantity
                if (
                    quantity is None
                    or (movement.kind == "entry" and quantity <= 0)
                    or (movement.kind == "exit" and quantity >= 0)
                ):
                    raise ValidationError("Quantidade ou sinal do movimento inválido.")
                if total is not None and total != abs(quantity):
                    raise ValidationError(
                        "As caixas e garrafas não correspondem ao total de garrafas."
                    )
        after = ref.current_stock + quantity
        if after < 0 or after > 2147483647:
            raise ValidationError(f"{ref.code}: stock insuficiente ou acima do limite permitido.")
        location, sector = ref.location, ref.sector
        if movement.kind == "inventory":
            if not line.target_location_id:
                raise ValidationError("Escolha a localização principal.")
            location = Location.objects.get(pk=line.target_location_id)
            sector = Sector.objects.get(pk=line.target_sector_id) if line.target_sector_id else None
            if sector and sector.location_id != location.pk:
                raise ValidationError("O setor não pertence à localização escolhida.")
            if not location.active or (sector and not sector.active):
                raise ValidationError("Escolha localizações e setores ativos.")
            validate_inventory_transfer(
                actor=actor, movement=movement, reference=ref, location=location,
                sector=sector, reason=line.reason,
            )
        plans.append(
            {
                "line": line,
                "reference": ref,
                "quantity": quantity,
                "before": ref.current_stock,
                "after": after,
                "location": location,
                "sector": sector,
            }
        )
    if conflicts:
        raise ValidationError(conflicts)
    return plans


@transaction.atomic
def confirm_movement(
    movement_id,
    *,
    actor,
    review_token=None,
    report_requested=None,
    validation=None,
    signature_data=None,
):
    """Lock parent and stock in stable order; confirm exactly once, all lines or none."""
    # Same order as catalogue/import: advisory lock -> movement -> lines -> refs.
    from accounts.permissions import require_operation

    from .catalog import catalogue_lock

    require_operation(actor)
    catalogue_lock()
    movement = Movement.objects.select_for_update().get(pk=movement_id)
    owned_draft(movement, actor)
    now = timezone.now()
    today = timezone.localdate(now)
    if movement.local_entry:
        if movement.review_snapshot.get("__official_date__") != today.isoformat():
            raise ValidationError("A conferência é de outro dia ou está em falta. Confira novamente a entrada.")
    elif movement.workflow_version and (
        movement.date != today or timezone.localtime(movement.created_at).date() != today
    ):
        raise ValidationError(
            "Uma operação de outro dia não pode ser confirmada. Cancele-a ou inicie uma nova operação."
        )
    from .documents import create_confirmation_documents, validate_signature
    from .models import ReportNumber
    from .reporting import allocate_number

    signature = None
    if validation is not None:
        if movement.kind not in ("exit", "inventory") or validation not in ("simple", "signed"):
            raise ValidationError("Método de validação inválido.")
        movement.validation = validation
    if movement.kind == Movement.Kind.EXIT:
        if movement.validation == Movement.Validation.SIGNED and report_requested is False:
            raise ValidationError("Uma saída com assinatura desenhada exige PDF.")
        if movement.workflow_version:
            if movement.validation == Movement.Validation.SIMPLE and type(report_requested) is not bool:
                raise ValidationError("Indique se pretende gerar o PDF desta saída.")
            if report_requested is not None and type(report_requested) is not bool:
                raise ValidationError("Opção de PDF inválida.")
            movement.exit_pdf_waived = (
                movement.validation == Movement.Validation.SIMPLE and report_requested is False
            )
        movement.report_requested = not movement.exit_pdf_waived
    if movement.validation == "signed":
        if movement.kind not in ("exit", "inventory"):
            raise ValidationError("A assinatura só é utilizada nas saídas e inventários.")
        signature = validate_signature(signature_data)
    elif signature_data:
        raise ValidationError("Selecione validação por assinatura para a associar à operação.")
    lines, references = locked_lines(movement)
    plans = movement_plans(movement, lines, references, actor=actor, signed=signature is not None)
    if movement.workflow_version:
        if movement.kind == "entry":
            if type(report_requested) is not bool:
                raise ValidationError("Indique se pretende gerar o PDF desta entrada.")
            movement.report_requested = report_requested
        if not review_token or str(movement.review_token) != str(review_token):
            raise ValidationError("Reveja a operação antes de confirmar.")
        snapshot = {str(pk): review_reference_state(movement, ref) for pk, ref in references.items()}
        if movement.local_entry:
            snapshot["__official_date__"] = today.isoformat()
        from .proposals import materialize
        from .proposals import snapshot as proposal_snapshot

        proposals = proposal_snapshot(movement, actor=actor)
        if proposals:
            snapshot["__proposals__"] = proposals
        recorded = movement.review_snapshot
        if movement.kind == Movement.Kind.INVENTORY:
            recorded = {key: inventory_count_state(state) for key, state in recorded.items()}
        if recorded != snapshot:
            raise ValidationError(
                "O stock ou a configuração mudou desde a conferência. Reveja novamente a operação."
            )
        if proposals:
            materialize(movement, actor=actor)
            lines, references = locked_lines(movement)
            plans = movement_plans(movement, lines, references, actor=actor, signed=signature is not None)
    for plan in plans:
        line, ref = plan["line"], plan["reference"]
        line.quantity, line.stock_before, line.stock_after = (
            plan["quantity"],
            plan["before"],
            plan["after"],
        )
        line.box_capacity, line.reference_name = ref.box_capacity, ref.name
        if movement.kind != "inventory":
            line.target_location, line.target_sector = ref.location, ref.sector
        line.save()
        location, sector = plan["location"], plan["sector"]
        if (ref.location_id, ref.sector_id) != (location.pk, sector.pk if sector else None):
            change = LocationChange.objects.create(
                reference=ref,
                movement=movement,
                location_before_id=ref.location_id,
                sector_before_id=ref.sector_id,
                location_after=location,
                sector_after=sector,
                changed_by=actor,
                reason=line.reason or movement.reason or "Transferência no inventário.",
            )
            AuditEvent.objects.create(
                actor=actor,
                movement=movement,
                reference=ref,
                action="movement.location_changed",
                details={
                    "change_id": change.pk,
                    "before": [ref.location_id, ref.sector_id],
                    "after": [location.pk, sector.pk if sector else None],
                    **inventory_scope_changes(
                        inventory_membership(ref.location_id, ref.sector_id),
                        inventory_membership(location.pk, sector.pk if sector else None),
                    ),
                },
            )
        ref.current_stock = plan["after"]
        ref.stock_version += 1
        ref.location, ref.sector = location, sector
        ref.save(update_fields=["current_stock", "stock_version", "location", "sector"])
    draft_date = movement.date
    # The number guard checks the persisted draft's official year and PDF choice.
    if movement.local_entry:
        movement.date = today
    movement.source_metadata = {
        **movement.source_metadata,
        "history_positions": {
            plan["reference"].code: {
                "location": plan["location"].name,
                "sector": plan["sector"].name if plan["sector"] else None,
            }
            for plan in plans
        },
        "history_responsible": actor.username,
    }
    movement.save(update_fields=["date", "validation", "report_requested", "exit_pdf_waived", "source_metadata"])
    movement.status = Movement.Status.CONFIRMED
    movement.occurred_at = now
    movement.created_by = movement.created_by or actor
    movement.confirmed_by = actor
    movement.person_name = movement.person.name if movement.person_id else ""
    number = allocate_number(movement.date.year)
    document = create_confirmation_documents(
        movement, actor=actor, signature=signature, number=number
    )
    if movement.local_entry and timezone.localdate() != today:
        raise ValidationError("O dia mudou durante a confirmação. Confira novamente a entrada.")
    identity = ReportNumber.objects.create(
        movement=movement, document=document, year=movement.date.year, number=number
    )
    movement.save(
        update_fields=[
            "status",
            "occurred_at",
            "created_by",
            "confirmed_by",
            "person_name",
            "validation",
            "report_requested",
        ]
    )
    AuditEvent.objects.create(
        actor=actor,
        action="movement.confirmed",
        movement=movement,
        details={
            "kind": movement.kind,
            "line_count": len(lines),
            "correction_of": movement.correction_of_id,
            "number": str(identity),
            **({"draft_date": draft_date.isoformat(), "official_date": today.isoformat()} if movement.local_entry else {}),
        },
    )
    return movement
