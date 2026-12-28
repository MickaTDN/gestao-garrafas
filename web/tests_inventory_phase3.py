from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import AccessProfile
from inventory import catalog, operations
from inventory.documents import verified_bytes
from inventory.models import (
    AuditEvent,
    Document,
    Location,
    LocationChange,
    Movement,
    Reference,
    ReportFile,
    ReportNumber,
    ReportSequence,
    Sector,
)
from inventory.services import confirm_movement

from . import tests_operations


class InventoryPhase3Tests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_user(username="inventory-phase3-admin", role="admin")
        cls.profile = AccessProfile.objects.create(name="Contagem fictícia", capabilities=["inventory"])
        cls.operator = get_user_model().objects.create_user(
            username="inventory-phase3-operator", role="custom", access_profile=cls.profile,
        )
        cls.location = Location.objects.create(name="Armazém fictício")
        cls.destination = Location.objects.create(name="Armazém destino fictício")
        cls.sector = Sector.objects.create(location=cls.location, name="Setor fictício")
        cls.other_sector = Sector.objects.create(location=cls.destination, name="Setor externo fictício")
        cls.ref = Reference.objects.create(
            name="Garrafa fictícia", code="INV-TEST-1", location=cls.location, sector=cls.sector,
            box_capacity=6, current_stock=12,
        )
        cls.zero = Reference.objects.create(
            name="Garrafa zero fictícia", code="INV-TEST-0", location=cls.location, sector=cls.sector,
        )
        cls.outside = Reference.objects.create(
            name="Garrafa fora do âmbito", code="INV-TEST-2", location=cls.destination,
        )
        cls.inactive = Reference.objects.create(
            name="Garrafa inativa", code="INV-TEST-OLD", location=cls.location, sector=cls.sector, active=False,
        )

    def prepare(self, actor, **scope):
        return operations.create_draft(actor=actor, kind="inventory", **scope)

    def save(self, actor, draft, rows, **kwargs):
        return operations.save_draft(
            draft.pk, actor=actor, revision=draft.revision, header={}, rows=rows, **kwargs,
        )

    def review(self, actor, draft):
        return operations.review_draft(draft.pk, actor=actor, revision=draft.revision)[0]

    def confirm(self, actor, draft):
        return confirm_movement(draft.pk, actor=actor, review_token=draft.review_token, report_requested=False)

    def update_reference(self, reference, **changes):
        reference.refresh_from_db()
        return catalog.save_reference(actor=self.admin, reference_id=reference.pk, data={
            "name": reference.name, "box_capacity": reference.box_capacity,
            "location": reference.location, "sector": reference.sector, **changes,
        })

    def count_everything(self, actor, draft):
        return self.save(actor, draft, [
            {"id": line.pk, "units": line.reference.current_stock}
            for line in draft.lines.select_related("reference").order_by("pk")
        ])

    def test_catalogue_aba_for_capacity_location_and_active_state_invalidates_review(self):
        draft = self.review(self.admin, self.count_everything(self.admin, self.prepare(
            self.admin, references=[self.ref, self.zero],
        )))
        for label, reference, changes in (
            ("capacidade", self.ref, lambda: [
                self.update_reference(self.ref, box_capacity=8), self.update_reference(self.ref, box_capacity=6),
            ]),
            ("localização", self.ref, lambda: [
                self.update_reference(self.ref, location=self.destination, sector=self.other_sector),
                self.update_reference(self.ref, location=self.location, sector=self.sector),
            ]),
            ("estado", self.zero, lambda: [
                catalog.set_reference_active(actor=self.admin, reference_id=self.zero.pk, active=False),
                catalog.set_reference_active(actor=self.admin, reference_id=self.zero.pk, active=True),
            ]),
        ):
            with self.subTest(configuracao=label):
                reference.refresh_from_db()
                before = reference.stock_version, reference.current_stock
                changes()
                reference.refresh_from_db()
                self.assertEqual((reference.stock_version, reference.current_stock), (before[0] + 2, before[1]))
                with self.assertRaisesMessage(ValidationError, "configuração alterados"):
                    self.confirm(self.admin, draft)
                self.assertFalse(ReportNumber.objects.exists())
                lines = draft.lines.select_related("reference")
                draft = self.save(self.admin, draft, [
                    {"id": line.pk, "units": line.reference.current_stock} for line in lines
                ], recheck=True)
                draft = self.review(self.admin, draft)
        name_version = Reference.objects.get(pk=self.ref.pk).stock_version
        renamed = self.update_reference(self.ref, name="Designação fictícia revista", alert_enabled=True, minimum=4)
        self.assertEqual(renamed.stock_version, name_version)
        result = self.confirm(self.admin, draft)
        self.assertEqual(result.status, "confirmed")
        self.assertEqual(result.lines.get(reference=self.ref).reference_name, renamed.name)

    def test_reconciling_addition_preserves_460_counts_and_replay_stays_idempotent(self):
        Reference.objects.bulk_create([
            Reference(code=f"INV-MASS-{i:03}", name=f"Lote fictício {i:03}", location=self.destination)
            for i in range(457)
        ])
        self.client.force_login(self.admin)
        draft = self.review(self.admin, self.count_everything(
            self.admin, self.prepare(self.admin, inventory_scope="full"),
        ))
        recorded = dict(draft.lines.values_list("pk", "counted_quantity"))
        self.assertEqual(len(recorded), 460)
        new = catalog.save_reference(actor=self.admin, data={"name": "Nova garrafa obrigatória", "location": self.location})
        url = reverse("web:inventory-reconcile", args=[draft.pk])
        review_url = reverse("web:operation-review", args=[draft.pk])
        self.assertContains(self.client.get(review_url), "Rever reconciliação do âmbito")
        old_token = draft.review_token
        response = self.client.get(url)
        self.assertEqual(response.context["plan"]["summary"], {
            "preserved": 460, "invalidated": 0, "added": 1, "removed": 0, "pending": 1,
        })
        payload = {"preview": response.context["preview"], "confirm": "yes"}
        self.assertEqual(self.client.post(url, {"preview": payload["preview"]}).status_code, 400)
        self.assertEqual(self.client.post(url, {**payload, "preview": payload["preview"] + "x"}).status_code, 400)
        edit = reverse("web:operation-edit", args=[draft.pk])
        self.assertRedirects(self.client.post(url, payload), edit)
        self.assertRedirects(self.client.post(url, payload), edit)
        draft.refresh_from_db()
        self.assertEqual(draft.audit_events.filter(action="movement.inventory_reconciled").count(), 1)
        self.assertEqual(dict(draft.lines.exclude(reference=new).values_list("pk", "counted_quantity")), recorded)
        self.assertIsNone(draft.lines.get(reference=new).counted_quantity)
        self.assertIsNone(draft.review_token)
        self.assertFalse(Document.objects.exists())
        self.assertEqual(Reference.objects.get(pk=self.ref.pk).current_stock, 12)
        draft = self.save(self.admin, draft, [{"id": draft.lines.get(reference=new).pk, "units": 0}])
        self.assertNotEqual(self.review(self.admin, draft).review_token, old_token)

    def test_reconciliation_preserves_removed_evidence_and_resets_stale_counts(self):
        self.client.force_login(self.operator)
        draft = self.review(self.operator, self.count_everything(self.operator, self.prepare(
            self.operator, scope_location=self.location, scope_sector=self.sector,
        )))
        self.update_reference(self.ref, location=self.destination, sector=self.other_sector)
        self.update_reference(self.zero, box_capacity=6)
        url = reverse("web:inventory-reconcile", args=[draft.pk])
        response = self.client.get(url)
        self.assertContains(response, self.ref.code)
        self.assertEqual(response.context["plan"]["summary"], {
            "preserved": 0, "invalidated": 1, "added": 0, "removed": 1, "pending": 1,
        })
        payload = {"preview": response.context["preview"], "confirm": "yes"}
        self.profile.capabilities = ["stock_view"]
        self.profile.save(update_fields=["capabilities"])
        self.assertEqual(self.client.post(url, payload).status_code, 403)
        self.profile.capabilities = ["inventory"]
        self.profile.save(update_fields=["capabilities"])
        next_day = timezone.now() + timedelta(days=1)
        with patch("django.utils.timezone.now", return_value=next_day):
            with self.assertRaisesMessage(ValidationError, "próprio dia"):
                operations.inventory_reconciliation(draft.pk, actor=self.operator)
        self.assertFalse(draft.audit_events.filter(action="movement.inventory_reconciled").exists())
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        recorded = draft.audit_events.get(action="movement.inventory_reconciled").details
        self.assertEqual(recorded["removed"][0]["counted_quantity"], 12)
        self.assertEqual(recorded["removed"][0]["reference_id"], self.ref.pk)
        self.assertEqual(recorded["invalidated"][0]["counted_quantity"], 0)
        remaining = draft.lines.get()
        self.assertEqual((remaining.reference_id, remaining.counted_quantity, remaining.count_basis), (self.zero.pk, None, {}))
        self.assertEqual(Reference.objects.get(pk=self.ref.pk).current_stock, 12)

    def test_scope_aba_invalidates_review_without_invalidating_unchanged_counts(self):
        draft = self.review(self.admin, self.count_everything(self.admin, self.prepare(
            self.admin, scope_location=self.location,
        )))
        self.update_reference(self.outside, location=self.location)
        self.update_reference(self.outside, location=self.destination)
        with self.assertRaisesMessage(ValidationError, "âmbito do inventário mudou"):
            self.confirm(self.admin, draft)
        plan = operations.inventory_reconciliation(draft.pk, actor=self.admin)
        self.assertEqual(plan["summary"], {
            "preserved": 2, "invalidated": 0, "added": 0, "removed": 0, "pending": 0,
        })

    def test_pdf_persistence_failure_rolls_back_document_stock_transfer_number_and_audit(self):
        draft = self.prepare(self.admin, references=[self.ref])
        draft = self.review(self.admin, self.save(self.admin, draft, [{
            "id": draft.lines.get().pk, "units": 10, "target_location": self.destination, "reason": "Ajuste fictício",
        }]))
        before = AuditEvent.objects.count()
        persist = ReportFile.objects.create

        def persist_corrupted_pdf(**kwargs):
            self.assertTrue(Document.objects.filter(movement=draft, kind="pdf").exists())
            return persist(**{**kwargs, "payload": b"PDF adulterado para teste"})

        with patch("inventory.documents.ReportFile.objects.create", side_effect=persist_corrupted_pdf):
            with self.assertRaisesMessage(IntegrityError, "Restored PDF must equal original evidence"):
                self.confirm(self.admin, draft)
        self.ref.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual((draft.status, self.ref.location_id, self.ref.current_stock), ("draft", self.location.pk, 12))
        self.assertFalse(LocationChange.objects.exists())
        self.assertFalse(Document.objects.exists())
        self.assertFalse(ReportFile.objects.exists())
        self.assertFalse(ReportSequence.objects.exists())
        self.assertFalse(ReportNumber.objects.exists())
        self.assertEqual(AuditEvent.objects.count(), before)
        self.assertEqual(self.confirm(self.admin, draft).report_number.number, 1)

    def test_location_scope_uses_explicit_area_and_includes_active_zero_independently_of_search(self):
        self.client.force_login(self.admin)
        url = reverse("web:inventory") + f"?q={self.outside.code}&location={self.destination.pk}&ref_page=99"
        data = tests_operations.OperationWebTests.payload(self.client.get(url))
        data.update(inventory_scope="location", scope_location=self.location.pk, scope_sector=self.other_sector.pk)
        self.assertContains(self.client.post(url, data), "O setor não pertence", status_code=400)
        self.assertFalse(Movement.objects.exists())
        data["scope_sector"] = self.sector.pk
        self.assertEqual(self.client.post(url, data).status_code, 302)
        draft = Movement.objects.get()
        self.assertTrue(draft.fixed_inventory_scope)
        self.assertEqual(set(draft.lines.values_list("reference_id", flat=True)), {self.zero.pk, self.ref.pk})
        self.assertEqual(draft.audit_events.get(action="movement.created").details["inventory_area"]["sector_id"], self.sector.pk)
        with self.assertRaisesMessage(ValidationError, "âmbito"):
            self.save(self.admin, draft, [], add_ids=[self.outside.pk])
        with self.assertRaisesMessage(ValidationError, "âmbito"):
            self.save(self.admin, draft, [], remove_ids=[draft.lines.get(reference=self.zero).pk])
        draft = self.save(self.admin, draft, [{"id": draft.lines.get(reference=self.ref).pk, "units": 12}])
        with self.assertRaisesMessage(ValidationError, "ainda não contado"):
            self.review(self.admin, draft)
        draft = self.save(self.admin, draft, [{"id": draft.lines.get(reference=self.zero).pk, "units": 0}])
        result = self.confirm(self.admin, self.review(self.admin, draft))
        self.assertTrue(verified_bytes(result.report_number.document).startswith(b"%PDF"))
        self.assertEqual(result.lines.get(reference=self.zero).quantity, 0)

    def test_full_scope_rechecked_when_new_reference_appears_after_review(self):
        draft = self.prepare(self.admin, inventory_scope="full")
        self.assertEqual(set(draft.lines.values_list("reference_id", flat=True)), {self.ref.pk, self.zero.pk, self.outside.pk})
        draft = self.save(self.admin, draft, [
            {"id": line.pk, "units": line.reference.current_stock} for line in draft.lines.select_related("reference")
        ])
        draft = self.review(self.admin, draft)
        Reference.objects.create(name="Nova referência fictícia", code="INV-NEW", location=self.location)
        with self.assertRaisesMessage(ValidationError, "âmbito do inventário mudou"):
            self.confirm(self.admin, draft)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "draft")
        self.assertFalse(Document.objects.exists())

    def test_transfer_requires_permission_at_save_and_after_review_and_does_not_change_stock(self):
        draft = self.prepare(self.operator, references=[self.ref])
        row = {"id": draft.lines.get().pk, "units": 12, "target_location": self.destination}
        self.client.force_login(self.operator)
        edit = reverse("web:operation-edit", args=[draft.pk])
        form = self.client.get(edit)
        self.assertNotContains(form, 'name="form-0-target_location"')
        payload = tests_operations.OperationWebTests.payload(form)
        payload.update({"form-0-units": 12, "form-0-target_location": self.destination.pk, "form-0-target_sector": ""})
        self.assertEqual(self.client.post(edit, payload).status_code, 403)
        with self.assertRaises(PermissionDenied):
            self.save(self.operator, draft, [row])
        self.profile.capabilities = ["inventory", "locations_manage"]
        self.profile.save(update_fields=["capabilities"])
        with self.assertRaisesMessage(ValidationError, "motivo da transferência"):
            self.save(self.operator, draft, [row])
        draft = self.save(self.operator, draft, [{**row, "reason": "Transferência fictícia conferida"}])
        draft = self.review(self.operator, draft)
        self.profile.capabilities = ["inventory"]
        self.profile.save(update_fields=["capabilities"])
        with self.assertRaises(PermissionDenied):
            self.confirm(self.operator, draft)
        self.assertFalse(LocationChange.objects.exists())
        self.profile.capabilities.append("locations_manage")
        self.profile.save(update_fields=["capabilities"])
        result = self.confirm(self.operator, draft)
        self.ref.refresh_from_db()
        self.assertEqual((self.ref.location_id, self.ref.current_stock), (self.destination.pk, 12))
        change = result.location_changes.get()
        self.assertEqual(
            (change.location_before_id, change.location_after_id, change.reference_id, change.changed_by_id),
            (self.location.pk, self.destination.pk, self.ref.pk, self.operator.pk),
        )
        self.assertTrue(result.audit_events.filter(action="movement.location_changed", actor=self.operator).exists())
        self.assertEqual(result.lines.get().quantity, 0)

    def test_failed_inventory_pdf_rolls_back_stock_transfer_number_and_audit(self):
        draft = self.prepare(self.admin, references=[self.ref])
        draft = self.save(self.admin, draft, [{
            "id": draft.lines.get().pk, "units": 10, "target_location": self.destination, "reason": "Ajuste fictício",
        }])
        draft = self.review(self.admin, draft)
        before = AuditEvent.objects.count()
        with patch("inventory.documents.render_pdf", side_effect=RuntimeError("Falha de PDF fictícia")):
            with self.assertRaises(RuntimeError):
                self.confirm(self.admin, draft)
        self.ref.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual((draft.status, self.ref.location_id, self.ref.current_stock), ("draft", self.location.pk, 12))
        self.assertFalse(LocationChange.objects.exists())
        self.assertFalse(Document.objects.exists())
        self.assertFalse(ReportSequence.objects.exists())
        self.assertEqual(AuditEvent.objects.count(), before)
        self.assertEqual(self.confirm(self.admin, draft).report_number.number, 1)

    def test_capacity_change_requires_explicit_recheck_and_inactive_reference_blocks_final_confirmation(self):
        draft = self.prepare(self.admin, references=[self.ref])
        row = {"id": draft.lines.get().pk, "boxes": 2, "reason": "Contagem fictícia"}
        draft = self.save(self.admin, draft, [row])
        Reference.objects.filter(pk=self.ref.pk).update(box_capacity=5)
        with self.assertRaisesMessage(ValidationError, "Confira a contagem"):
            self.save(self.admin, draft, [row])
        self.assertEqual(draft.lines.get().counted_quantity, 12)
        draft = self.save(self.admin, draft, [row], recheck=True)
        self.assertEqual(draft.lines.get().counted_quantity, 10)
        draft = self.review(self.admin, draft)
        Reference.objects.filter(pk=self.ref.pk).update(active=False)
        with self.assertRaisesMessage(ValidationError, "referência inativa"):
            self.confirm(self.admin, draft)
        self.assertEqual(Reference.objects.get(pk=self.ref.pk).current_stock, 12)

    def test_old_inventory_stays_blocked_and_confirmation_retry_returns_existing_pdf(self):
        self.client.force_login(self.admin)
        draft = self.prepare(self.admin, references=[self.ref])
        draft = self.save(self.admin, draft, [{"id": draft.lines.get().pk, "units": 12}])
        draft = self.review(self.admin, draft)
        url = reverse("web:operation-review", args=[draft.pk])
        data = {"token": draft.review_token, "confirm": "on"}
        now = timezone.now()
        with patch("django.utils.timezone.now", return_value=now + timedelta(days=1)):
            self.client.force_login(self.admin)
            self.assertContains(self.client.post(url, data), "outro dia", status_code=400)
        self.assertFalse(Document.objects.exists())
        self.client.force_login(self.admin)
        detail = reverse("web:operation-detail", args=[draft.pk])
        self.assertRedirects(self.client.post(url, data), detail)
        self.assertRedirects(self.client.post(url, data), detail)
        self.assertEqual(Document.objects.filter(movement=draft, kind="pdf").count(), 1)

    def test_location_change_requires_recheck_without_transferring_back_to_old_default(self):
        draft = self.prepare(self.admin, references=[self.ref])
        row = {
            "id": draft.lines.get().pk, "units": 12,
            "target_location": self.location, "target_sector": self.sector,
        }
        draft = self.save(self.admin, draft, [row])
        moved = self.review(self.admin, draft)
        Reference.objects.filter(pk=self.ref.pk).update(location=self.destination, sector=self.other_sector)
        with self.assertRaisesMessage(ValidationError, "configuração alterados"):
            self.confirm(self.admin, moved)
        draft = self.save(self.admin, moved, [row], recheck=True)
        result = self.confirm(self.admin, self.review(self.admin, draft))
        self.assertFalse(result.location_changes.exists())
        self.ref.refresh_from_db()
        self.assertEqual((self.ref.location_id, self.ref.sector_id, self.ref.current_stock),
                         (self.destination.pk, self.other_sector.pk, 12))
