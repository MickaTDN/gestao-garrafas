from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature

from inventory import operations
from inventory.documents import verified_bytes
from inventory.models import Document, Location, Movement, Reference, ReportNumber, ReportSequence
from inventory.reporting import allocate_number
from inventory.services import confirm_movement
from tests.document_fixtures import confirmed_operation


class ResumedEntryTests(TestCase):
    def test_midnight_during_pdf_render_rolls_back_until_a_new_day_review(self):
        from inventory.documents import render_pdf

        actor = get_user_model().objects.create_user(username="phase2-render-admin", role="admin")
        reference = Reference.objects.create(
            name="Lote fictício com PDF", code="PHASE2-PDF", location=Location.objects.create(name="Local fictício de PDF"),
        )
        now = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)

        def render_at_midnight(*args, **kwargs):
            nonlocal now
            now += timedelta(minutes=2)
            return render_pdf(*args, **kwargs)

        with patch("django.utils.timezone.now", side_effect=lambda: now):
            draft = operations.create_draft(actor=actor, kind="entry", references=[reference])
            draft = operations.save_draft(
                draft.pk, actor=actor, revision=0, header={"person_name": "Pessoa fictícia"},
                rows=[{"id": draft.lines.get().pk, "units": 2}],
            )
            reviewed, _ = operations.review_draft(draft.pk, actor=actor, revision=draft.revision)
            with patch("inventory.documents.render_pdf", side_effect=render_at_midnight):
                with self.assertRaisesMessage(ValidationError, "O dia mudou"):
                    confirm_movement(draft.pk, actor=actor, review_token=reviewed.review_token, report_requested=True)
            self.assertFalse(ReportSequence.objects.exists())
            self.assertFalse(ReportNumber.objects.exists())
            self.assertFalse(Document.objects.exists())
            self.assertEqual(Reference.objects.get(pk=reference.pk).current_stock, 0)
            renewed, _ = operations.review_draft(draft.pk, actor=actor, revision=draft.revision)
            confirmed = confirm_movement(draft.pk, actor=actor, review_token=renewed.review_token, report_requested=True)
        self.assertEqual(str(confirmed.report_number), "Mov-1/27")

    def test_previous_day_rules_and_revalidation_remain_bound_to_local_entry(self):
        actor = get_user_model().objects.create_user(username="phase2-day-admin", role="admin")
        reference = Reference.objects.create(
            name="Lote fictício", code="PHASE2-DAY", location=Location.objects.create(name="Local fictício"),
            current_stock=12, box_capacity=6,
        )
        earlier = datetime(2026, 8, 20, 22, 59, tzinfo=UTC)
        later = earlier + timedelta(minutes=2)
        with patch("django.utils.timezone.now", return_value=earlier):
            drafts = []
            for kind in ("entry", "exit", "inventory", "entry"):
                draft = operations.create_draft(actor=actor, kind=kind, references=[reference])
                draft = operations.save_draft(
                    draft.pk, actor=actor, revision=0, header={"person_name": "Pessoa fictícia"},
                    rows=[{"id": draft.lines.get().pk, "units": 12 if kind == "inventory" else 2}],
                )
                if drafts and kind == "entry":
                    draft.source_metadata = {"pending_sheet_id": "synthetic", "physical_date": "2026-08-19"}
                    draft.save(update_fields=["source_metadata"])
                drafts.append(operations.review_draft(draft.pk, actor=actor, revision=draft.revision)[0])
        with patch("django.utils.timezone.now", return_value=later):
            for draft in drafts:
                with self.assertRaisesMessage(ValidationError, "outro dia"):
                    confirm_movement(draft.pk, actor=actor, review_token=draft.review_token, report_requested=False)
            entry = drafts[0]
            Reference.objects.filter(pk=reference.pk).update(box_capacity=12)
            with self.assertRaisesMessage(ValidationError, "capacidade mudou"):
                operations.review_draft(entry.pk, actor=actor, revision=entry.revision)
            entry = operations.save_draft(
                entry.pk, actor=actor, revision=entry.revision, header={},
                rows=[{"id": entry.lines.get().pk, "units": 2}],
            )
            renewed, _ = operations.review_draft(entry.pk, actor=actor, revision=entry.revision)
            Reference.objects.filter(pk=reference.pk).update(active=False)
            with self.assertRaisesMessage(ValidationError, "referência inativa"):
                confirm_movement(entry.pk, actor=actor, review_token=renewed.review_token, report_requested=False)
        self.assertEqual(Movement.objects.filter(status="confirmed").count(), 0)
        self.assertFalse(ReportNumber.objects.exists())
        self.assertFalse(Document.objects.exists())
        self.assertEqual(Reference.objects.get(pk=reference.pk).current_stock, 12)


@skipUnlessDBFeature("has_select_for_update")
class ExitWaiverDatabaseTests(TransactionTestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_user(username="phase2-sql-admin", role="admin")

    def allocate_without_pdf(self, draft):
        return ReportNumber.objects.create(
            movement=draft, year=draft.date.year, number=allocate_number(draft.date.year),
        )

    def test_sql_requires_explicit_waiver_and_enforces_final_validation_mode(self):
        for kind, validation, waived in (("exit", "simple", False), ("exit", "signed", True), ("inventory", "simple", True)):
            with self.subTest(kind=kind, validation=validation), self.assertRaises(IntegrityError), transaction.atomic():
                draft = Movement.objects.create(
                    kind=kind, validation=validation, workflow_version=1, created_by=self.actor,
                    exit_pdf_waived=waived, report_requested=False,
                )
                self.allocate_without_pdf(draft)
        with self.assertRaises(IntegrityError), transaction.atomic():
            draft = Movement.objects.create(
                kind="exit", validation="simple", workflow_version=1, created_by=self.actor, exit_pdf_waived=True,
            )
            self.allocate_without_pdf(draft)
            Movement.objects.filter(pk=draft.pk).update(status="confirmed", validation="signed")
        self.assertFalse(ReportNumber.objects.exists())

    def test_forward_migration_preserves_existing_pdf_identity_and_signature(self):
        ref = Reference.objects.create(
            name="Lote histórico fictício", code="PHASE2-HIST", current_stock=12, box_capacity=6,
            location=Location.objects.create(name="Local histórico fictício"),
        )
        historic = confirmed_operation(self.actor, ref, signed=True)
        number = historic.report_number
        pdf = number.document
        evidence = (number.pk, number.year, number.number, pdf.pk, pdf.sha256, verified_bytes(pdf))
        signature = historic.documents.get(kind="signature")
        old = [("inventory", "0014_movement_number_without_pdf")]
        new = [("inventory", "0015_explicit_exit_pdf_waiver")]
        try:
            executor = MigrationExecutor(connection)
            executor.migrate(old)
            old_apps = executor.loader.project_state(old).apps
            self.assertEqual(old_apps.get_model("inventory", "ReportNumber").objects.get(pk=number.pk).document_id, pdf.pk)
        finally:
            MigrationExecutor(connection).migrate(new)
        persisted = ReportNumber.objects.get(movement=historic)
        self.assertEqual((persisted.pk, persisted.year, persisted.number, persisted.document_id,
                          persisted.document.sha256, verified_bytes(persisted.document)), evidence)
        self.assertEqual(Document.objects.get(pk=signature.pk).sha256, signature.sha256)
        newer = confirmed_operation(self.actor, ref, report=False)
        self.assertEqual(newer.report_number.number, number.number + 1)
        self.assertIsNone(newer.report_number.document_id)
        with self.assertRaises(IrreversibleError):
            MigrationExecutor(connection).migrate(old)
