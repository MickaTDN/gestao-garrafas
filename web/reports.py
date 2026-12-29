import io

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Prefetch
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from accounts.permissions import require_access, visible_movements
from inventory.documents import DocumentIntegrityError, verified_bytes
from inventory.models import AuditEvent, Document, Movement
from inventory.reporting import (
    authorized_document,
    available_filter,
    regenerate_pdf,
)

from .history_data import document_records, prepare_document_links
from .queries import history_selection
from .views import _page


@login_required
@require_GET
def reports(request):
    form, movements = history_selection(request.user, request.GET, documents=True)
    movements = movements.select_related("report_number").prefetch_related(
        Prefetch("documents", queryset=document_records()),
    )
    page_data = _page(request, movements)
    for movement in page_data["page_obj"]:
        prepare_document_links(movement, request.user)
    return render(
        request, "web/reports.html", {"section": "reports", "form": form, **page_data},
        status=200 if form.is_valid() else 400,
    )


@login_required
@require_GET
def content(request, pk):
    require_access(request.user, "reports_view")
    movements = visible_movements(request.user, Movement.objects.filter(status="confirmed"))
    document = get_object_or_404(
        Document.objects.filter(available_filter()),
        pk=pk,
        movement__in=movements,
        kind__in=["pdf", "signature"],
    )
    try:
        payload = verified_bytes(document)
    except DocumentIntegrityError:
        AuditEvent.objects.create(
            actor=request.user,
            action="document.integrity_failed",
            movement_id=document.movement_id,
            details={"document_id": document.pk},
        )
        return HttpResponse(
            "Documento indisponível: a verificação de integridade falhou.",
            status=503,
            content_type="text/plain; charset=utf-8",
        )
    AuditEvent.objects.create(
        actor=request.user,
        action="document.opened",
        movement_id=document.movement_id,
        details={"document_id": document.pk, "download": request.GET.get("download") == "1"},
    )
    suffix = "pdf" if document.kind == "pdf" else "png"
    return FileResponse(
        io.BytesIO(payload),
        content_type=document.content_type,
        filename=f"{document.number.replace('/', '-')}-{document.kind}.{suffix}",
        as_attachment=request.GET.get("download") == "1",
    )


@login_required
@require_POST
def regenerate(request, pk):
    try:
        document = regenerate_pdf(actor=request.user, document_id=pk)
    except (ValidationError, DocumentIntegrityError) as error:
        messages.error(
            request, " ".join(error.messages) if isinstance(error, ValidationError) else str(error)
        )
        document = authorized_document(request.user, pk)
    else:
        messages.success(
            request,
            "Reprodução verificada byte a byte do relatório original. Número, dados e assinatura preservados; operação auditada."
            if getattr(document, "file_was_regenerated", False)
            else "O PDF original já está disponível; não foi necessário regenerar.",
        )
    return redirect("web:operation-detail", pk=document.movement_id)
