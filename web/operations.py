"""Server-rendered operational screens. All writes delegate to domain services."""

from urllib.parse import urlencode
from uuid import uuid4

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods

from accounts.permissions import capabilities, require_access, require_operation, visible_movements
from inventory import catalog, operations
from inventory.models import Movement, Person, Reference
from inventory.ordering import inventory_order
from inventory.presentation import entered_quantity, stock_quantity
from inventory.reporting import can_regenerate, issued_filter, with_file_status
from inventory.services import (
    confirm_movement,
    inventory_count_state,
    owned_draft,
    reference_state,
    review_reference_state,
    validate_inventory_scope,
)

from .catalog import _errors
from .operation_forms import (
    EntryReferenceForm,
    HeaderForm,
    InventorySearchForm,
    LineFormSet,
    OperationSearchForm,
    ReviewForm,
    StartForm,
)
from .views import _page, operation_required, permission_required


def _own(request, pk):
    movement = get_object_or_404(Movement, pk=pk, created_by=request.user, workflow_version=1)
    if movement.status != "draft":
        raise Http404
    owned_draft(movement, request.user)
    return movement


def _expired(movement):
    if movement.local_entry:
        return bool(
            movement.review_token
            and movement.review_snapshot.get("__official_date__") != timezone.localdate().isoformat()
        )
    return bool(
        movement.pk
        and (
            movement.date != timezone.localdate()
            or timezone.localtime(movement.created_at).date() != timezone.localdate()
        )
    )


def _require_entry_draft_visibility(request, movement):
    if (
        movement.kind == "entry"
        and "catalog_manage" not in capabilities(request.user)
        and movement.lines.filter(reference__active=False).exists()
    ):
        raise PermissionDenied("Cancele o rascunho ou contacte um administrador para o rever.")


def _catalogue(request, kind, *, for_counts=False):
    name_only = kind != "inventory"
    search = (
        {"q": request.POST.get("search_q", request.GET.get("q", ""))}
        if request.method == "POST" and not for_counts
        else request.GET
    )
    form = (
        OperationSearchForm(search)
        if name_only
        else InventorySearchForm({**request.GET.dict(), "q": search.get("q", "")})
    )
    refs = Reference.objects.select_related("location", "sector").order_by("name", "pk")
    # Full inventory counts are restricted to their existing lines by the caller.
    if not for_counts and (kind != "entry" or "catalog_manage" not in capabilities(request.user)):
        refs = refs.filter(active=True)
    if form.is_valid():
        data = form.cleaned_data
        if name_only and not data["q"]:
            refs = refs.none()
        if term := data["q"]:
            match = Q(name__icontains=term)
            refs = refs.filter(match | Q(code__icontains=term) if name_only else match)
        if data.get("location"):
            refs = refs.filter(location=data["location"])
        if data.get("sector"):
            refs = refs.filter(sector=data["sector"])
    else:
        refs = refs.none()
    return form, refs if name_only else inventory_order(refs)


def _pending(request, kind):
    return Paginator(
        Movement.objects.filter(
            created_by=request.user, status="draft", workflow_version=1, kind=kind
        ).order_by("-pk"),
        10,
    ).get_page(request.GET.get("pending_page"))


def _search_results(request, movement, refs_page, filter_form):
    params = request.GET.copy()
    for key in ("partial", "ref_page"):
        params.pop(key, None)
    return render(
        request,
        "web/operations/results.html",
        {
            "movement": movement,
            "refs_page": refs_page,
            "searched": bool(filter_form.is_valid() and filter_form.cleaned_data.get("q")),
            "ref_params": params.urlencode(),
            **_inventory_list_context(request, movement, refs_page, filter_form),
        },
    )


def _inventory_edit_url(request, movement, line_id=None, page=1, *, focus_search=False, count_reference=None):
    params = request.GET.copy()
    for key in ("partial", "focus", "page", "inventory_scope", "focus_search"):
        params.pop(key, None)
    if page > 1:
        params["page"] = page
    if line_id:
        params["focus"] = line_id
    if focus_search:
        params["focus_search"] = "1"
    if count_reference is not None:
        params.clear()
        params.update({"count_reference": count_reference, "focus": line_id})
    url = reverse("web:operation-edit", args=[movement.pk])
    if params:
        url += "?" + params.urlencode()
    return url + (f"#inventory-line-{line_id}" if line_id else "")


def _inventory_list_context(request, movement, refs_page, form):
    if movement.kind != "inventory":
        return {}
    location = form.cleaned_data.get("location") if form.is_valid() else None
    context = {"filter_location_id": location.pk if location else None}
    if not movement.pk:
        return context
    rows = inventory_order(movement.lines.all(), "reference__").values(
        "pk",
        "reference_id",
        "boxes",
        "units",
        "counted_quantity",
        "box_capacity",
        "quantity_checked",
        "count_basis",
    )
    selected = {row["reference_id"]: (index // 30 + 1, row) for index, row in enumerate(rows)}
    for reference in refs_page:
        if reference.pk not in selected:
            continue
        page, row = selected[reference.pk]
        reference.count_line_id = row["pk"]
        reference.count_url = _inventory_edit_url(
            request, movement, row["pk"], page,
            count_reference=reference.pk if movement.fixed_inventory_scope else None,
        )
        reference.count_status = (
            "Ainda não contado"
            if row["counted_quantity"] is None
            else entered_quantity(
                row["boxes"], row["units"], row["counted_quantity"], row["box_capacity"]
            )
        )
        reference.count_has_value = row["counted_quantity"] is not None
        reference.count_stale = reference.count_has_value and (
            inventory_count_state(row["count_basis"]) != review_reference_state(movement, reference)
        )
        reference.count_checked = row["quantity_checked"] and not reference.count_stale
    return context


def _new_movement(request, kind):
    """Render a complete, unsaved form on GET; persist only an explicit valid POST."""
    movement = Movement(kind=kind, created_by=request.user, workflow_version=1)
    header = HeaderForm(
        request.POST if request.method == "POST" else None,
        initial={"revision": 0, "date": movement.date, "person_name": "", "reason": ""},
    )
    header.fields["reason"].label = "Observações (opcional)"
    header.fields["person_name"].label = (
        "Pessoa que entregou" if kind == "entry" else "Pessoa que levantou"
    )
    scope_form = None
    if kind == "inventory":
        header.fields.pop("person_name")
        scope_form = StartForm(
            request.POST if request.method == "POST" else None,
            initial={
                "inventory_scope": request.GET.get("inventory_scope", "partial"),
            },
        )
        scope_form.fields.pop("reason")
        for field in scope_form.fields.values():
            field.widget.attrs["form"] = "operation-form"
    formset = LineFormSet(request.POST if request.method == "POST" else None, initial=[])
    filter_form, refs = _catalogue(request, kind)
    refs_page = Paginator(refs, 20).get_page(request.GET.get("ref_page"))
    if request.method == "GET" and request.GET.get("partial") == "references":
        return _search_results(request, movement, refs_page, filter_form)
    if (
        request.method == "POST"
        and header.is_valid()
        and formset.is_valid()
        and (scope_form is None or scope_form.is_valid())
    ):
        try:
            if header.cleaned_data["revision"] != 0 or len(formset) != 0:
                raise ValidationError("Selecione as referências antes de introduzir quantidades.")
            add_ids = [int(value) for value in request.POST.getlist("add_reference")]
            if request.POST.get("action", "").startswith("add:"):
                add_ids = [int(request.POST["action"].split(":", 1)[1])]
            if not set(add_ids).issubset({ref.pk for ref in refs_page}):
                raise ValidationError("Seleção fora dos resultados apresentados.")
            action = request.POST.get("action", "save")
            if action.startswith("add:"):
                action = "save"
            if action == "new-reference":
                require_access(request.user, "catalog_manage")
            reactivate_id = None
            if action.startswith("reactivate:"):
                reactivate_id = int(action.split(":", 1)[1])
                if kind != "entry" or not any(
                    ref.pk == reactivate_id and not ref.active for ref in refs_page
                ):
                    raise ValidationError("Reativação inválida.")
                require_access(request.user, "catalog_manage")
                action = "reactivate"
            if action not in ("save", "new-reference", "reactivate") or (
                action == "new-reference" and kind != "entry"
            ):
                raise ValidationError("Ação inválida.")
            scope = (
                (scope_form.cleaned_data.get("inventory_scope") or "partial")
                if scope_form
                else "partial"
            )
            if scope in {"full", "location"} and add_ids:
                raise ValidationError("Prepare o âmbito fixo antes de contar as referências.")
            with transaction.atomic():
                saved = operations.create_draft(
                    actor=request.user,
                    kind=kind,
                    inventory_scope="full" if scope == "full" else "partial",
                    scope_location=scope_form.cleaned_data["scope_location"] if scope == "location" else None,
                    scope_sector=scope_form.cleaned_data["scope_sector"] if scope == "location" else None,
                )
                operations.save_draft(
                    saved.pk,
                    actor=request.user,
                    revision=0,
                    header=header.cleaned_data,
                    add_ids=add_ids,
                )
            if action == "new-reference":
                return redirect("web:operation-reference", pk=saved.pk)
            if action == "reactivate":
                return redirect("web:operation-reactivate", pk=saved.pk, reference_pk=reactivate_id)
            if kind == "inventory":
                line = (
                    saved.lines.filter(reference_id=add_ids[-1]).first()
                    if add_ids
                    else None
                )
                return redirect(_inventory_edit_url(request, saved, line.pk if line else None))
            return redirect("web:operation-edit", pk=saved.pk)
        except (ValidationError, ValueError) as error:
            _errors(
                header,
                error
                if isinstance(error, ValidationError)
                else ValidationError("Seleção inválida."),
            )
    params = request.GET.copy()
    params.pop("ref_page", None)
    return render(
        request,
        "web/operations/edit.html",
        {
            "section": kind,
            "movement": movement,
            "header": header,
            "formset": formset,
            "pairs": [],
            "refs_page": refs_page,
            "ref_params": params.urlencode(),
            "filter_form": filter_form,
            "searched": bool(filter_form.is_valid() and filter_form.cleaned_data.get("q")),
            "people": Person.objects.filter(active=True).order_by("name"),
            "pending_page": _pending(request, kind),
            "scope_form": scope_form,
            **_inventory_list_context(request, movement, refs_page, filter_form),
        },
        status=400 if request.method == "POST" else 200,
    )


@operation_required
@require_http_methods(["GET", "POST"])
def start(request, kind):
    require_operation(request.user, kind)
    return _new_movement(request, kind)


@operation_required
@require_GET
def drafts(request):
    require_operation(request.user)
    return render(
        request,
        "web/operations/drafts.html",
        {
            "section": "drafts",
            **_page(
                request,
                visible_movements(
                    request.user,
                    Movement.objects.filter(
                        created_by=request.user, status="draft", workflow_version=1
                    ),
                ).prefetch_related("lines"),
            ),
        },
    )


def _initial(movement, lines):
    initial = []
    for line in lines:
        target = (line.target_location_id, line.target_sector_id)
        if movement.kind == "inventory" and (
            target == (line.count_basis.get("location"), line.count_basis.get("sector"))
            or not line.count_basis and not line.reason
        ):
            target = (line.reference.location_id, line.reference.sector_id)
        initial.append({
            "id": line.pk,
            "boxes": line.boxes,
            "units": line.units,
            "reason": line.reason,
            "target_location": target[0],
            "target_sector": target[1],
            "basis_token": signing.dumps(
                {
                    "movement": movement.pk,
                    "revision": movement.revision,
                    "line": line.pk,
                    "state": reference_state(line.reference),
                },
                salt="count-basis",
            ),
        })
    return initial


def _saved_summary(movement, lines):
    if movement.kind == "inventory":
        return []
    entries = [
        (name, abs(quantity) if quantity is not None else None, capacity)
        for name, quantity, capacity in lines.values_list("reference__name", "quantity", "box_capacity")
    ]
    for proposal in movement.source_metadata.get("reference_proposals", []):
        capacity = proposal["box_capacity"]
        total = (proposal["boxes"] or 0) * (capacity or 0) + (proposal["units"] or 0)
        entries.append((proposal["proposal"]["name"], total, capacity))
    return entries


@operation_required
@require_http_methods(["GET", "POST"])
def edit(request, pk):
    try:
        movement = _own(request, pk)
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
        return redirect("web:drafts")
    line_query = movement.lines.select_related(
        "reference__location", "reference__sector", "target_location", "target_sector"
    ).order_by("reference__name", "pk")
    if movement.kind == "inventory":
        line_query = inventory_order(line_query, "reference__")
        if movement.fixed_inventory_scope:
            _, filtered_refs = _catalogue(request, movement.kind, for_counts=True)
            line_query = line_query.filter(reference__in=filtered_refs)
            if count_reference := request.GET.get("count_reference"):
                if (
                    not count_reference.isascii() or not count_reference.isdigit()
                    or len(count_reference) > 19 or int(count_reference) > 2**63 - 1
                ):
                    raise Http404
                line_query = line_query.filter(reference_id=int(count_reference))
    lines_page = Paginator(line_query, 30).get_page(request.GET.get("page"))
    lines = list(lines_page.object_list)
    _require_entry_draft_visibility(request, movement)
    header = HeaderForm(
        request.POST if request.method == "POST" else None,
        initial={
            "revision": movement.revision,
            "date": movement.date,
            "person_name": movement.draft_person_name,
            "reason": movement.reason,
        },
    )
    if movement.kind == "inventory":
        header.fields.pop("person_name")
    else:
        header.fields["person_name"].label = (
            "Pessoa que entregou" if movement.kind == "entry" else "Pessoa que levantou"
        )
    header.fields["reason"].label = (
        "Motivo da correção" if movement.correction_of_id else "Observações (opcional)"
    )
    can_transfer = movement.kind == "inventory" and "locations_manage" in capabilities(request.user)
    formset = LineFormSet(
        request.POST if request.method == "POST" else None,
        initial=_initial(movement, lines),
        form_kwargs={"inventory": movement.kind == "inventory", "can_transfer": can_transfer},
    )
    filter_form, refs = _catalogue(
        request, movement.kind, for_counts=movement.fixed_inventory_scope and request.method == "GET",
    )
    if movement.fixed_inventory_scope:
        refs = refs.filter(movement_lines__movement_id=movement.pk)
    if movement.correction_of_id:
        refs = refs.filter(movement_lines__movement_id=movement.correction_of_id).distinct()
    refs_page = Paginator(refs, 20).get_page(request.GET.get("ref_page"))
    if movement.kind != "inventory":
        choices = {ref.pk: ref for ref in refs_page}
        for index, (reference_id, line_id) in enumerate(line_query.values_list("reference_id", "pk")):
            if ref := choices.get(reference_id):
                ref.operation_line_id = line_id
                ref.operation_line_url = (
                    reverse("web:operation-edit", args=[pk])
                    + f"?page={index // 30 + 1}&focus={line_id}#inventory-line-{line_id}"
                )
    if request.method == "GET" and request.GET.get("focus_search") == "1":
        filter_form.fields["q"].widget.attrs["autofocus"] = True
    if request.method == "GET" and request.GET.get("partial") == "references":
        return _search_results(request, movement, refs_page, filter_form)
    if request.method == "POST" and header.is_valid() and formset.is_valid():
        try:
            rows = []
            remove = []
            posted_ids = [form.cleaned_data["id"] for form in formset]
            if set(posted_ids) != {line.pk for line in lines} or len(posted_ids) != len(lines):
                raise ValidationError("O pedido deve conter exatamente as linhas desta página.")
            for form in formset:
                data = form.cleaned_data.copy()
                basis = data.pop("basis_token")
                if (basis["movement"], basis["revision"], basis["line"]) != (
                    movement.pk,
                    header.cleaned_data["revision"],
                    data["id"],
                ):
                    raise ValidationError("Conferência inválida para esta linha.")
                data["basis"] = basis["state"]
                if data.pop("remove"):
                    remove.append(data["id"])
                rows.append(data)
            add_ids = [int(value) for value in request.POST.getlist("add_reference")]
            # Do not accept forged selections outside the displayed search page.
            if not set(add_ids).issubset({ref.pk for ref in refs_page}):
                raise ValidationError("Seleção fora dos resultados apresentados.")
            action = request.POST.get("action", "save")
            check_ids = []
            if action.startswith("add:"):
                add_ids = [int(action.split(":", 1)[1])]
                if not set(add_ids).issubset({ref.pk for ref in refs_page}):
                    raise ValidationError("Seleção fora dos resultados apresentados.")
                action = "save"
            if action.startswith("check:"):
                check_ids = [int(action.split(":", 1)[1])]
                action = "save"
            if action.startswith("clear:"):
                if movement.kind != "inventory" or int(action.split(":", 1)[1]) not in posted_ids:
                    raise ValidationError("Linha inválida para limpar contagem.")
                action = "save"
            if action.startswith("remove:"):
                remove.append(int(action.split(":", 1)[1]))
                action = "save"
            if action == "new-reference":
                require_access(request.user, "catalog_manage")
            reactivate_id = None
            if action.startswith("reactivate:"):
                reactivate_id = int(action.split(":", 1)[1])
                if movement.kind != "entry" or not any(
                    ref.pk == reactivate_id and not ref.active for ref in refs_page
                ):
                    raise ValidationError("Reativação inválida.")
                require_access(request.user, "catalog_manage")
                action = "reactivate"
            if action not in ("save", "review", "new-reference", "recheck", "reactivate"):
                raise ValidationError("Ação inválida.")
            if action == "new-reference" and movement.kind != "entry":
                raise ValidationError("Só pode criar referências numa entrada.")
            if (
                movement.kind == "inventory"
                and movement.lines.filter(reference_id__in=add_ids).exists()
            ):
                raise ValidationError(
                    "Esta referência já está selecionada. Abra a contagem existente na lista."
                )
            movement = operations.save_draft(
                pk,
                actor=request.user,
                revision=header.cleaned_data["revision"],
                header=header.cleaned_data,
                rows=rows,
                add_ids=add_ids,
                remove_ids=remove,
                recheck=action == "recheck",
                check_ids=check_ids,
            )
            if action == "reactivate":
                return redirect("web:operation-reactivate", pk=pk, reference_pk=reactivate_id)
            if action == "new-reference":
                return redirect("web:operation-reference", pk=pk)
            if action == "review":
                # Review is a separate POST, so refreshing its GET never accepts new stock silently.
                operations.review_draft(pk, actor=request.user, revision=movement.revision)
                return redirect("web:operation-review", pk=pk)
            messages.success(request, "Operação guardada. O stock permanece inalterado.")
            if check_ids and movement.kind != "inventory":
                return redirect(reverse("web:operation-edit", args=[pk]) + f"?page={lines_page.number}&focus_search=1")
            if add_ids:
                # Bring the newly selected reference into view even beyond page 1.
                selected = movement.lines.order_by("reference__name", "pk")
                if movement.kind == "inventory":
                    selected = inventory_order(selected, "reference__")
                order = list(selected.values_list("reference_id", flat=True))
                page = order.index(add_ids[-1]) // 30 + 1
                if movement.kind == "inventory":
                    line_id = movement.lines.get(reference_id=add_ids[-1]).pk
                    return redirect(_inventory_edit_url(request, movement, line_id, page))
                url = reverse("web:operation-edit", args=[pk])
                return redirect(url + ("?" + urlencode({"page": page}) if page > 1 else ""))
            if movement.kind == "inventory":
                if check_ids:
                    return redirect(_inventory_edit_url(request, movement, page=lines_page.number, focus_search=True))
                return redirect(_inventory_edit_url(request, movement, page=lines_page.number))
            return redirect(request.get_full_path())
        except (ValidationError, ValueError) as error:
            _require_entry_draft_visibility(request, movement)
            _errors(
                header,
                error
                if isinstance(error, ValidationError)
                else ValidationError("Seleção inválida."),
            )
            # Save may have succeeded before review failed; force reopening to refresh revision.
            movement.refresh_from_db()
            if movement.revision != header.cleaned_data["revision"]:
                messages.error(request, " ".join(error.messages))
                return redirect(request.get_full_path())
    for line in lines:
        if movement.kind == "inventory":
            line.count_stale = line.counted_quantity is not None and (
                inventory_count_state(line.count_basis) != review_reference_state(movement, line.reference)
            )
        line.entered_display = entered_quantity(
            line.boxes,
            line.units,
            (line.counted_quantity if movement.kind == "inventory" else line.quantity) or 0,
            line.box_capacity,
        )
    pairs = list(zip(lines, formset, strict=False))
    params = request.GET.copy()
    params.pop("page", None)
    ref_params = request.GET.copy()
    ref_params.pop("ref_page", None)
    summary = _saved_summary(movement, line_query)
    return render(
        request,
        "web/operations/edit.html",
        {
            "section": movement.kind,
            "movement": movement,
            "expired": _expired(movement),
            "resuming_entry": movement.local_entry and movement.date != timezone.localdate(),
            "saved_summary": summary,
            "saved_total": sum(quantity or 0 for _, quantity, _ in summary),
            "can_transfer": can_transfer,
            "scope_error": _inventory_scope_error(movement, movement.lines.values_list("reference_id", flat=True)),
            "header": header,
            "formset": formset,
            "pairs": pairs,
            "lines_page": lines_page,
            "line_params": params.urlencode(),
            "ref_params": ref_params.urlencode(),
            "refs_page": refs_page,
            "filter_form": filter_form,
            "searched": bool(filter_form.is_valid() and filter_form.cleaned_data.get("q")),
            "people": Person.objects.filter(active=True).order_by("name"),
            "counted": movement.lines.filter(counted_quantity__isnull=False).count(),
            "total_lines": movement.lines.count(),
            "focus_line_id": int(request.GET.get("focus", "0"))
            if request.GET.get("focus", "0").isdigit() and len(request.GET.get("focus", "0")) < 19
            else None,
            **_inventory_list_context(request, movement, refs_page, filter_form),
        },
        status=400 if request.method == "POST" else 200,
    )


def _confirmed_retry(request, pk):
    if request.method != "POST" or request.POST.get("confirm") != "on":
        return None
    movement = Movement.objects.filter(
        pk=pk, created_by=request.user, workflow_version=1, status="confirmed",
    ).first()
    if movement and movement.review_token and str(movement.review_token) == request.POST.get("token"):
        require_operation(request.user, movement.kind)
        return redirect("web:operation-detail", pk=pk)
    return None


def _inventory_scope_error(movement, reference_ids):
    try:
        validate_inventory_scope(movement, reference_ids)
    except ValidationError as error:
        return error.messages[0]
    return None


@operation_required
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("preview")
def reconcile_inventory(request, pk):
    movement = _own(request, pk)
    salt = "inventory-scope-reconciliation"
    error = None
    binding = {"movement": pk, "actor": request.user.pk}
    if request.method == "POST":
        try:
            if request.POST.get("confirm") != "yes":
                raise ValidationError("Confirme explicitamente a reconciliação do âmbito.")
            approval = signing.loads(request.POST.get("preview", ""), salt=salt, max_age=3600)
            if any(approval.get(key) != value for key, value in binding.items()):
                raise ValidationError("A pré-visualização pertence a outra operação ou utilizador.")
            summary = operations.inventory_reconciliation(
                pk, actor=request.user, revision=approval["revision"],
                digest=approval["digest"], request_id=approval["request"],
            )
        except signing.BadSignature:
            error = "A pré-visualização é inválida ou expirou. Reveja o âmbito e volte a confirmar."
        except ValidationError as exc:
            error = " ".join(exc.messages)
        else:
            messages.success(
                request,
                f"Âmbito reconciliado. Preservadas: {summary['preserved']}; invalidadas: {summary['invalidated']}; "
                f"acrescentadas: {summary['added']}; retiradas: {summary['removed']}. Faça uma nova conferência.",
            )
            return redirect("web:operation-edit", pk=pk)
    try:
        plan = operations.inventory_reconciliation(pk, actor=request.user)
    except ValidationError as exc:
        plan, token = None, None
        error = error or " ".join(exc.messages)
    else:
        token = signing.dumps({
            **binding, "request": uuid4().hex, "revision": plan["revision"], "digest": plan["digest"],
        }, salt=salt)
    return render(request, "web/operations/reconcile_inventory.html", {
        "movement": movement, "plan": plan, "preview": token, "error": error, "section": "inventory",
    }, status=400 if error else 200)


@operation_required
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("signature_data")
def review(request, pk):
    try:
        movement = _own(request, pk)
    except Http404:
        if response := _confirmed_retry(request, pk):
            return response
        raise
    except ValidationError:
        return redirect("web:drafts")
    if not movement.review_token:
        messages.error(request, "Guarde e reveja o rascunho antes de confirmar.")
        return redirect("web:operation-edit", pk=pk)
    lines = list(movement.lines.select_related(
        "reference", "target_location", "target_sector"
    ).order_by("reference__name", "pk"))
    _require_entry_draft_visibility(request, movement)
    form = ReviewForm(
        request.POST if request.method == "POST" else None,
        initial={"token": movement.review_token}, kind=movement.kind,
    )
    if request.method == "POST" and form.is_valid():
        try:
            confirmed = confirm_movement(
                pk,
                actor=request.user,
                review_token=form.cleaned_data["token"],
                report_requested=form.cleaned_data.get("report_requested"),
                validation=(form.cleaned_data.get("validation") or None)
                if movement.kind == "inventory"
                else form.cleaned_data.get("validation"),
                signature_data=form.cleaned_data.get("signature_data"),
            )
        except ValidationError as error:
            if response := _confirmed_retry(request, pk):
                return response
            _require_entry_draft_visibility(request, movement)
            _errors(form, error)
        else:
            messages.success(
                request,
                f"Operação confirmada · {confirmed.display_number}. "
                + (
                    "Relatório PDF guardado."
                    if confirmed.report_number.document_id
                    else "Sem relatório PDF, conforme escolhido."
                ),
            )
            return redirect("web:operation-detail", pk=pk)
    # Show exactly what was reviewed, not silently refreshed quantities.
    plans = []
    stale_review = False
    for line in lines:
        snapshot = movement.review_snapshot.get(str(line.reference_id), {})
        if movement.kind == "inventory":
            snapshot = inventory_count_state(snapshot)
        changed = snapshot != review_reference_state(movement, line.reference)
        stale_review = stale_review or changed
        before = snapshot.get("stock", 0)
        quantity = line.counted_quantity - before if movement.kind == "inventory" else line.quantity
        plans.append(
            {
                "line": line,
                "before": before,
                "quantity": quantity,
                "after": before + quantity,
                "entered_display": entered_quantity(
                    line.boxes, line.units, quantity, line.box_capacity
                ),
                "after_display": "Requer nova conferência"
                if changed
                else stock_quantity(before + quantity, line.box_capacity),
            }
        )
    proposals = movement.review_snapshot.get("__proposals__", [])
    scope_error = _inventory_scope_error(movement, (line.reference_id for line in lines))
    return render(
        request,
        "web/operations/review.html",
        {
            "section": movement.kind,
            "movement": movement,
            "expired": _expired(movement),
            "official_date": timezone.localdate() if movement.local_entry else movement.date,
            "form": form,
            "plans": plans,
            "stale_review": stale_review,
            "scope_error": scope_error,
            "reference_proposals": proposals,
            "total_references": len(plans) + len(proposals),
            "inventory_differences": sum(bool(plan["quantity"]) for plan in plans),
            "inventory_transfers": sum(
                (line.target_location_id, line.target_sector_id)
                != (line.reference.location_id, line.reference.sector_id)
                for line in lines
            ) if movement.kind == "inventory" else 0,
            "total_bottles": sum(abs(plan["quantity"]) for plan in plans if plan["quantity"] is not None)
            + sum(proposal["total"] for proposal in proposals),
        },
        status=400 if request.method == "POST" else 200,
    )


@operation_required
@require_http_methods(["GET", "POST"])
def cancel(request, pk):
    try:
        movement = _own(request, pk)
    except ValidationError:
        return redirect("web:drafts")
    error = None
    if request.method == "POST":
        try:
            if request.POST.get("confirm") != "yes":
                raise ValidationError("Confirme o cancelamento.")
            operations.cancel_draft(
                pk, actor=request.user, revision=int(request.POST.get("revision", "-1"))
            )
        except (ValidationError, ValueError) as exc:
            error = (
                " ".join(exc.messages) if isinstance(exc, ValidationError) else "Revisão inválida."
            )
        else:
            messages.success(
                request, "Operação cancelada sem alterar stock. Dados e auditoria preservados."
            )
            return redirect(f"web:{movement.kind}")
    return render(
        request,
        "web/operations/cancel.html",
        {"section": movement.kind, "movement": movement, "error": error},
        status=400 if error else 200,
    )


@permission_required("catalog_manage")
@require_http_methods(["GET", "POST"])
def new_reference(request, pk):
    movement = _own(request, pk)
    if movement.kind != "entry":
        raise PermissionDenied
    identity = request.GET.get("proposal_id", "")
    prior = next(
        (
            p
            for p in movement.source_metadata.get("reference_proposals", [])
            if p["reference_id"] == identity
        ),
        None,
    )
    initial = {"revision": movement.revision}
    if prior:
        initial.update(
            name=prior["proposal"]["name"],
            location=prior["proposal"]["location_id"],
            sector=prior["proposal"]["sector_id"],
            box_capacity=prior["box_capacity"],
            boxes=prior["boxes"],
            units=prior["units"],
            proposal_id=identity,
        )
        initial.update(
            alert_enabled=prior["proposal"].get("alert_enabled", False),
            minimum=prior["proposal"].get("minimum"),
        )
    form = EntryReferenceForm(request.POST if request.method == "POST" else None, initial=initial)
    matches = (
        catalog.matching_references(request.POST.get("name", ""))
        if request.method == "POST"
        else []
    )
    if request.method == "POST" and request.POST.get("action") == "remove-proposal":
        from inventory.proposals import remove_from_entry

        try:
            remove_from_entry(
                pk,
                actor=request.user,
                revision=int(request.POST.get("revision", "-1")),
                identity=request.POST.get("proposal_id"),
            )
        except (ValidationError, ValueError):
            form.add_error(
                None, "Não foi possível retirar a proposta. Reabra a entrada e tente novamente."
            )
        else:
            return redirect("web:operation-edit", pk=pk)
    if (
        request.method == "POST"
        and request.POST.get("action") != "remove-proposal"
        and form.is_valid()
    ):
        try:
            from inventory.proposals import add_to_entry

            add_to_entry(
                pk,
                actor=request.user,
                revision=form.cleaned_data["revision"],
                data=form.cleaned_data,
            )
        except ValidationError as error:
            _errors(form, error)
            if isinstance(error, catalog.DuplicateReferenceError):
                matches = error.matches
        else:
            messages.success(
                request,
                "Proposta e quantidades adicionadas à entrada. A referência oficial só será criada na confirmação.",
            )
            return redirect("web:operation-edit", pk=pk)
    return render(
        request,
        "web/operations/reference.html",
        {"section": "entry", "movement": movement, "form": form, "matches": matches},
        status=400 if request.method == "POST" else 200,
    )


@operation_required
@require_http_methods(["GET", "POST"])
def correction(request, pk):
    require_operation(request.user, "inventory")
    original = get_object_or_404(
        visible_movements(request.user, Movement.objects.all()), pk=pk, status="confirmed"
    )
    form = StartForm(request.POST if request.method == "POST" else None)
    for field in ("inventory_scope", "scope_location", "scope_sector"):
        form.fields.pop(field)
    form.fields["reason"].required = True
    if request.method == "POST" and form.is_valid():
        try:
            movement = operations.create_draft(
                actor=request.user,
                kind="inventory",
                correction_of=original,
                reason=form.cleaned_data["reason"],
                references=Reference.objects.filter(movement_lines__movement=original, active=True),
            )
        except ValidationError as error:
            _errors(form, error)
        else:
            return redirect("web:operation-edit", pk=movement.pk)
    return render(
        request,
        "web/operations/start.html",
        {"section": "inventory", "title": f"Correção de {original}", "form": form},
    )


# Confirmed details are visible to both authenticated profiles.


@login_required
@require_GET
def detail(request, pk):
    movement = get_object_or_404(
        visible_movements(
            request.user,
            Movement.objects.select_related(
                "person", "created_by", "confirmed_by", "correction_of", "report_number"
            ),
        ).prefetch_related(
            "lines__sources",
            "location_changes__location_before",
            "location_changes__location_after",
            "location_changes__sector_before",
            "location_changes__sector_after",
            "corrections",
            "audit_events__actor",
        ),
        pk=pk,
        status="confirmed",
    )
    pdfs = list(with_file_status(movement.documents.filter(issued_filter(), kind="pdf")))
    for pdf in pdfs:
        pdf.allow_regenerate = can_regenerate(request.user, pdf)
    return render(
        request,
        "web/operations/detail.html",
        {
            "section": "history",
            "movement": movement,
            "pdfs": pdfs,
        },
    )


@permission_required("catalog_manage")
@require_http_methods(["GET", "POST"])
def reactivate(request, pk, reference_pk):
    movement = _own(request, pk)
    if movement.kind != "entry":
        raise PermissionDenied
    reference = get_object_or_404(Reference.objects.select_related("location"), pk=reference_pk)
    error = None
    if request.method == "POST":
        if request.POST.get("confirm") != "yes":
            error = "Confirme explicitamente a reativação da referência original."
        else:
            catalog.set_reference_active(actor=request.user, reference_id=reference_pk, active=True)
            messages.success(
                request,
                "Referência original reativada; código e histórico preservados. Adicione-a à entrada.",
            )
            return redirect("web:operation-edit", pk=pk)
    return render(
        request,
        "web/operations/reactivate.html",
        {"section": "entry", "movement": movement, "reference": reference, "error": error},
        status=400 if error else 200,
    )
