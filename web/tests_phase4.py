from concurrent.futures import ThreadPoolExecutor
from datetime import date
from io import BytesIO
from threading import Barrier

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from openpyxl import load_workbook

from accounts.models import AccessProfile
from inventory import catalog, operations
from inventory.documents import verified_bytes
from inventory.models import (
    AuditEvent,
    Document,
    Location,
    LocationChange,
    Movement,
    MovementLine,
    OpeningBalance,
    Reference,
    Sector,
)
from inventory.reporting import delete_pdf
from inventory.services import confirm_movement
from tests.document_fixtures import confirmed_operation


def sheet(response):
    book = load_workbook(BytesIO(response.content))
    try:
        return list(book.active.values)
    finally:
        book.close()


class Phase4Tests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_user(username="phase4-admin", role="admin")
        cls.viewer = users.create_user(username="phase4-viewer", role="viewer")
        cls.profile = AccessProfile.objects.create(
            name="Perfil fictício Fase 4", capabilities=["entry", "reports_view", "export", "stock_view"],
        )
        cls.operator = users.create_user(username="phase4-operator", role="custom", access_profile=cls.profile)
        cls.location = Location.objects.create(name="Origem histórica fictícia")
        cls.destination = Location.objects.create(name="Destino histórico fictício")
        cls.sector = Sector.objects.create(location=cls.location, name="Setor histórico fictício")
        cls.reference = Reference.objects.create(
            code="FASE4-001", name="Garrafa histórica fictícia", location=cls.location,
            sector=cls.sector, box_capacity=6, current_stock=10,
        )

    def test_reference_opening_balances_require_full_history_even_after_revocation(self):
        OpeningBalance.objects.bulk_create([
            OpeningBalance(reference=self.reference, date=date(1998, 5, 24), quantity=47,
                           explanation="Contagem histórica fictícia"),
            OpeningBalance(reference=self.reference, date=date(1998, 5, 25), basis="derived_unknown",
                           reconciliation_quantity=53, explanation="Saldo histórico fictício"),
        ])
        url = reverse("web:reference-detail", args=[self.reference.pk])
        markers = ("24/05/1998", "Contagem registada: 47", "Saldo inferido para reconciliação: 53",
                   "Contagem histórica fictícia", "Saldo histórico fictício")
        for actor in (self.admin, self.viewer):
            self.client.force_login(actor)
            response = self.client.get(url)
            for marker in markers:
                self.assertContains(response, marker)

        self.client.force_login(self.operator)
        history = {"stock_view", "history_all", "entry", "export"}
        self.profile.capabilities = sorted(history)
        self.profile.save(update_fields=["capabilities"])
        self.assertContains(self.client.get(url), markers[0])
        for permissions in (["stock_view", "entry", "export"], ["stock_view"]):
            self.profile.capabilities = permissions
            self.profile.save(update_fields=["capabilities"])
            for route, params in ((url, {}), (url, {"partial": "stock", "q": self.reference.code}),
                                  (reverse("web:stock"), {"partial": "stock", "q": self.reference.code})):
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(route, params)
                self.assertContains(response, self.reference.name)
                for marker in markers:
                    self.assertNotContains(response, marker)
                self.assertFalse(any("inventory_openingbalance" in query["sql"] for query in queries))
            self.assertEqual(self.client.get(reverse("web:import-list")).status_code, 403)
        self.profile.capabilities = ["history_all"]
        self.profile.save(update_fields=["capabilities"])
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_history_xlsx_includes_transfer_origin_without_counting_a_second_row(self):
        first = confirmed_operation(self.admin, self.reference, kind="entry", units=2, report=False)
        self.reference.refresh_from_db()
        moved = confirmed_operation(self.admin, self.reference, kind="inventory", units=10, location=self.destination)
        catalog.save_location(actor=self.admin, location_id=self.location.pk, data={"name": "Origem atual revista"})
        catalog.save_sector(actor=self.admin, sector_id=self.sector.pk,
                            data={"name": "Setor atual revisto", "location": self.location})
        self.client.force_login(self.viewer)
        filters = {"reference": self.reference.pk, "sort": "oldest"}
        page = self.client.get(reverse("web:history"), filters)
        self.assertContains(page, f"{self.location.name} / {self.sector.name}")
        headers, *rows = sheet(self.client.get(reverse("web:history-export"), {**filters, "page": 2}))
        self.assertEqual([row[0] for row in rows], [first.display_number, moved.display_number])
        location, sector = headers.index("Localização anterior"), headers.index("Setor anterior")
        self.assertEqual((rows[0][location], rows[0][sector]), (None, None))
        self.assertEqual((rows[1][location], rows[1][sector]), (self.location.name, self.sector.name))
        self.assertEqual([row[headers.index("Variação")] for row in rows], [2, -2])
        self.assertEqual(Reference.objects.get(pk=self.reference.pk).current_stock, 10)
        self.assertNotIn("Origem atual revista", rows[1])
        self.assertNotIn("Setor atual revisto", rows[1])
        self.client.force_login(self.operator)
        self.assertEqual(len(sheet(self.client.get(reverse("web:history-export"), filters))), 1)

    def test_missing_historical_position_keys_and_explicit_nulls_have_distinct_labels(self):
        old = Movement.objects.create(kind="inventory", created_by=self.admin)
        MovementLine.objects.create(
            movement=old, reference=self.reference, reference_name=self.reference.name,
            target_location=self.destination, target_sector=None, quantity=0,
        )
        # An old transfer stored the relations without a historical snapshot.
        LocationChange.objects.bulk_create([LocationChange(
            movement=old, reference=self.reference, changed_by=self.admin,
            location_before=self.location, location_after=self.destination, sector_before=self.sector,
        )])
        old.status = "confirmed"
        old.save(update_fields=["status"])
        partial = Movement.objects.create(kind="entry", created_by=self.admin)
        MovementLine.objects.create(movement=partial, reference=self.reference, quantity=2)
        Document.objects.create(
            movement=partial, kind="pdf", storage_key="phase4-review-old-metadata", sha256="f" * 64,
            metadata={"lines": [{"code": self.reference.code, "location": "Posição da fonte fictícia"}]},
        )
        partial.status = "confirmed"
        partial.save(update_fields=["status"])
        known = confirmed_operation(self.admin, self.reference, kind="inventory", units=10, location=self.destination)
        self.client.force_login(self.admin)
        def detail(move):
            return self.client.get(reverse("web:operation-detail", args=[move.pk]))

        self.assertContains(detail(old), "Localização desconhecida / Setor desconhecido")
        self.assertNotContains(detail(old), self.location.name)
        self.assertNotContains(detail(old), self.destination.name)
        self.assertContains(detail(partial), "Posição da fonte fictícia / Setor desconhecido")
        self.assertContains(detail(known), f"{self.destination.name} / Sem setor")
        filters = {"reference": self.reference.pk, "sort": "oldest"}
        headers, *rows = sheet(self.client.get(reverse("web:history-export"), filters))
        locations = [(row[headers.index("Localização")], row[headers.index("Setor")]) for row in rows]
        self.assertEqual(locations, [
            ("Localização desconhecida", "Setor desconhecido"),
            ("Posição da fonte fictícia", "Setor desconhecido"),
            (self.destination.name, "Sem setor"),
        ])
        self.assertEqual((rows[0][headers.index("Localização anterior")], rows[0][headers.index("Setor anterior")]),
                         ("Localização desconhecida", "Setor desconhecido"))
        changes = sheet(self.client.get(reverse("web:export"), {"dataset": "transfers"}))[1:]
        self.assertEqual(changes[0][4:8], (
            "Localização desconhecida", "Setor desconhecido", "Localização desconhecida", "Setor desconhecido",
        ))
        self.assertEqual(changes[1][4:8], (self.location.name, self.sector.name, self.destination.name, "Sem setor"))
        self.assertEqual([row[-1] for row in changes], [0, 0])

    def test_scoped_history_and_xlsx_reconstruct_balances_and_freeze_positions(self):
        entry = confirmed_operation(self.admin, self.reference, kind="entry", units=2, report=False)
        exit_movement = confirmed_operation(self.admin, self.reference, units=3, signed=True)
        self.reference.refresh_from_db()
        inventory = confirmed_operation(self.admin, self.reference, kind="inventory", units=8, location=self.destination)
        self.reference.refresh_from_db()
        correction = operations.create_draft(
            actor=self.admin, kind="inventory", references=[self.reference], correction_of=exit_movement,
            reason="Correção fictícia",
        )
        correction = operations.save_draft(correction.pk, actor=self.admin, revision=0, header={}, rows=[
            {"id": correction.lines.get().pk, "units": 9},
        ])
        correction, _ = operations.review_draft(correction.pk, actor=self.admin, revision=correction.revision)
        correction = confirm_movement(correction.pk, actor=self.admin, review_token=correction.review_token)
        catalog.save_location(actor=self.admin, location_id=self.location.pk, data={"name": "Origem atual fictícia"})
        catalog.save_location(actor=self.admin, location_id=self.destination.pk, data={"name": "Destino atual fictício"})
        catalog.save_reference(actor=self.admin, reference_id=self.reference.pk, data={
            "name": self.reference.name, "box_capacity": 12, "location": self.destination,
        })
        self.client.force_login(self.viewer)
        url = reverse("web:history")
        filters = {"reference": self.reference.pk, "sort": "oldest"}
        page = self.client.get(url, filters)
        self.assertEqual([m.pk for m in page.context["page_obj"]], [entry.pk, exit_movement.pk, inventory.pk, correction.pk])
        self.assertContains(page, self.location.name)
        self.assertContains(page, self.destination.name)
        self.assertContains(page, "Capacidade 6")
        self.assertNotContains(page, "Origem atual fictícia")
        self.assertNotContains(page, "Destino atual fictício")
        self.assertEqual(LocationChange.objects.filter(movement=inventory).count(), 1)
        rows = sheet(self.client.get(reverse("web:history-export"), filters))[1:]
        self.assertEqual([row[0] for row in rows], [m.display_number for m in (entry, exit_movement, inventory, correction)])
        self.assertEqual([row[15] for row in rows], [2, -3, -1, 1])
        self.assertEqual([row[17] for row in rows], [12, 9, 8, 9])
        self.assertEqual(rows[0][9:12], (6, self.location.name, self.sector.name))
        self.assertEqual(rows[2][10], self.destination.name)
        self.assertEqual(Reference.objects.get(pk=self.reference.pk).current_stock, 9)
        for route in ("web:history", "web:reports"):
            page = self.client.get(reverse(route), {"q": entry.display_number})
            self.assertEqual([m.pk for m in page.context["page_obj"]], [entry.pk])
        self.assertEqual(
            [m.pk for m in self.client.get(url, {"kind": "correction"}).context["page_obj"]], [correction.pk],
        )

    def test_history_xlsx_scope_drafts_and_documents_recheck_revocation(self):
        own = confirmed_operation(self.operator, self.reference, kind="entry", report=True)
        other = confirmed_operation(self.admin, self.reference, signed=True)
        draft = operations.create_draft(actor=self.operator, kind="entry", references=[self.reference])
        operations.create_draft(actor=self.admin, kind="entry", references=[self.reference])
        self.client.force_login(self.operator)
        history, export = reverse("web:history"), reverse("web:history-export")
        self.assertEqual([m.pk for m in self.client.get(history, {"status": "draft"}).context["page_obj"]], [draft.pk])
        self.assertEqual(sheet(self.client.get(export, {"status": "draft"}))[1][1], "Rascunho")
        query = {"created_by": self.admin.pk, "reference": self.reference.pk}
        self.assertEqual([row[0] for row in sheet(self.client.get(export, query))[1:]], [own.display_number])
        self.assertEqual(self.client.get(reverse("web:operation-detail", args=[other.pk])).status_code, 404)
        for document in other.documents.all():
            self.assertEqual(self.client.get(reverse("web:document-content", args=[document.pk])).status_code, 404)
        self.assertNotContains(self.client.get(history), "Propostas de entrada")
        self.profile.capabilities = ["stock_view"]
        self.profile.save(update_fields=["capabilities"])
        self.assertEqual(self.client.get(export).status_code, 403)
        self.assertEqual(self.client.get(history).status_code, 403)
        self.assertEqual(self.client.get(reverse("web:reports")).status_code, 403)
        self.assertEqual(self.client.get(reverse("web:document-content", args=[own.report_number.document_id])).status_code, 403)

    def test_paginated_history_export_keeps_all_results_in_list_order(self):
        created = []
        for _ in range(24):
            movement = Movement.objects.create(kind="entry", created_by=self.admin)
            MovementLine.objects.create(
                movement=movement, reference=self.reference, reference_name=self.reference.name,
                quantity=1, box_capacity=6,
            )
            movement.status = "confirmed"
            movement.save(update_fields=["status"])
            created.append(movement.display_number)
        self.client.force_login(self.viewer)
        filters = {"reference": self.reference.pk, "sort": "oldest"}
        history = reverse("web:history")
        for page, expected in ((1, created[:20]), (2, created[20:])):
            response = self.client.get(history, {**filters, "page": page})
            self.assertEqual([row.display_number for row in response.context["page_obj"]], expected)
        exported = self.client.get(reverse("web:history-export"), {**filters, "page": 2})
        self.assertEqual([row[0] for row in sheet(exported)[1:]], created)

    def test_document_statuses_integrity_audit_and_historical_recovery(self):
        self.client.force_login(self.admin)
        waived = confirmed_operation(self.admin, self.reference, report=False)
        signed = confirmed_operation(self.admin, self.reference, signed=True)
        pdf = signed.report_number.document
        signature = signed.documents.get(kind="signature")
        original = (verified_bytes(pdf), pdf.sha256, verified_bytes(signature), signature.sha256, signed.display_number)
        content_url = reverse("web:document-content", args=[pdf.pk])
        reports = reverse("web:reports")
        self.assertContains(self.client.get(reports, {"q": waived.display_number}), "PDF dispensado")
        self.assertContains(self.client.get(reports, {"q": signed.display_number}), "Descarregar assinatura")
        self.assertEqual(self.client.post(content_url + "eliminar/", {"confirm": "yes"}).status_code, 404)
        # Represents a missing file carried forward from an earlier version.
        delete_pdf(actor=self.admin, document_id=pdf.pk)
        self.assertContains(self.client.get(reports, {"q": signed.display_number}), "Ficheiro PDF indisponível")
        self.assertEqual(self.client.get(content_url).status_code, 404)
        self.assertEqual(self.client.post(reverse("web:document-regenerate", args=[pdf.pk])).status_code, 302)
        self.assertEqual((verified_bytes(pdf), pdf.sha256, verified_bytes(signature), signature.sha256, signed.display_number),
                         original)
        from unittest.mock import patch
        with patch("inventory.reporting.document_payload", return_value=b"%PDF synthetic altered bytes"):
            response = self.client.get(content_url + "?download=1")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"%PDF", response.content)
        self.assertTrue(AuditEvent.objects.filter(action="document.integrity_failed", movement=signed).exists())
        self.assertContains(self.client.get(reports, {"q": signed.display_number}), "PDF indisponível por falha de integridade")
        restored = self.client.get(content_url + "?download=1")
        self.assertEqual(b"".join(restored.streaming_content), original[0])

    def test_area_in_use_and_scope_unavailable_via_authorized_forms(self):
        self.client.force_login(self.admin)
        loc_url = reverse("web:location-edit", args=[self.location.pk])
        sector_url = reverse("web:sector-edit", args=[self.sector.pk])
        loc_data = {"name": self.location.name, "active": "0"}
        sector_data = {"name": self.sector.name, "active": "0", "location": self.location.pk}
        draft = operations.create_draft(
            actor=self.admin, kind="inventory", scope_location=self.location, scope_sector=self.sector,
        )
        self.assertContains(self.client.post(loc_url, loc_data), "em utilização", status_code=400)
        self.assertContains(self.client.post(sector_url, sector_data), "em utilização", status_code=400)
        ref_url = reverse("web:reference-edit", args=[self.reference.pk])
        for loc, sector, capacity in ((self.destination, None, 12), (self.location, self.sector, 6), (self.destination, None, 6)):
            self.assertEqual(self.client.post(ref_url, {
                "name": self.reference.name, "location": loc.pk, "sector": sector.pk if sector else "",
                "box_capacity": capacity,
            }).status_code, 302)
        self.assertEqual(Reference.objects.get(pk=self.reference.pk).stock_version, 3)
        plan = operations.inventory_reconciliation(draft.pk, actor=self.admin)
        operations.inventory_reconciliation(draft.pk, actor=self.admin, revision=plan["revision"],
                                          digest=plan["digest"], request_id="phase4-scope")
        draft.refresh_from_db()
        self.assertEqual(self.client.post(sector_url, sector_data).status_code, 302)
        scope_page = reverse("web:inventory-reconcile", args=[draft.pk])
        self.assertContains(self.client.get(scope_page), "deixou de estar disponível", status_code=400)
        self.assertEqual(self.client.post(loc_url, loc_data).status_code, 302)
        with self.assertRaisesMessage(ValidationError, "deixou de estar disponível"):
            operations.review_draft(draft.pk, actor=self.admin, revision=draft.revision)
        self.assertEqual(self.client.post(reverse("web:location-delete", args=[self.location.pk])).status_code, 400)
        self.assertEqual(Reference.objects.get(pk=self.reference.pk).current_stock, 10)
        self.assertFalse(draft.documents.exists())

    def test_administrative_audit_discloses_only_allowed_fields_to_admin(self):
        event = AuditEvent.objects.create(actor=self.admin, action="reference.updated", reference=self.reference, details={
            "before": {"box_capacity": 6, "password": "marcador-ficticio-da-senha"},
            "after": {"box_capacity": 12, "secret": "marcador-ficticio-do-segredo"},
            "token": "marcador-ficticio-do-token",
        })
        url = reverse("web:administrative-audit")
        self.client.force_login(self.operator)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.get(reverse("web:profiles")).status_code, 403)
        self.client.force_login(self.admin)
        response = self.client.get(url)
        self.assertContains(response, "Capacidade por caixa")
        self.assertContains(response, self.admin.username)
        self.assertNotContains(response, "marcador-ficticio")
        self.assertEqual(response.context["page_obj"][0].pk, event.pk)
        with self.assertRaises(ValidationError):
            event.save()


@skipUnlessDBFeature("has_select_for_update")
class Phase4AdministrationConcurrencyTests(TransactionTestCase):
    def test_parallel_area_edits_preserve_a_chain_of_audit_values(self):
        actor = get_user_model().objects.create_user(username="phase4-catalogue-admin", role="admin")
        location = Location.objects.create(name="Designação inicial fictícia")
        barrier = Barrier(2)

        def rename(name):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                catalog.save_location(actor=actor, location_id=location.pk, data={"name": name})
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(rename, ["Alteração fictícia A", "Alteração fictícia B"]))
        history = list(AuditEvent.objects.filter(action="location.updated").order_by("pk"))
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0].details["before"]["name"], "Designação inicial fictícia")
        self.assertEqual(history[1].details["before"], history[0].details["after"])
        self.assertEqual(history[1].details["after"]["name"], Location.objects.get(pk=location.pk).name)
