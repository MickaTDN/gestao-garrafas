import hashlib
import secrets
import uuid

from django.contrib.auth.hashers import make_password
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from accounts.models import AccessProfile, User
from accounts.permissions import SUBSTITUTE
from inventory.documents import render_pdf, report_snapshot, validate_signature, verified_bytes
from inventory.models import Document, Movement, Reference, ReportFile, ReportNumber, ReportSequence
from inventory.pdf_v3 import asset_key, rendering_assets
from inventory.reporting import regenerate_pdf
from tests.document_fixtures import confirmed_operation, signature_png


class A4MigrationCompatibilityTests(TransactionTestCase):
    @staticmethod
    @transaction.atomic
    def create_signed_a3_report(old, actor, reference):
        movement = old.get_model("inventory", "Movement").objects.create(
            kind="exit", workflow_version=1, validation="signed", report_requested=True,
            created_by_id=actor.pk, confirmed_by_id=actor.pk, occurred_at=timezone.now(),
            person_name="Cliente de saída fictício",
        )
        old.get_model("inventory", "MovementLine").objects.create(
            movement=movement, reference=reference, reference_name=reference.name,
            units=2, quantity=-2, box_capacity=6, stock_before=32, stock_after=30,
            target_location_id=reference.location_id,
        )
        signature = validate_signature(signature_png())
        documents = old.get_model("inventory", "Document").objects
        signature_hash = hashlib.sha256(signature).hexdigest()
        documents.create(
            movement=movement, kind="signature", storage_key=f"{uuid.uuid4()}.png",
            payload=signature, sha256=signature_hash, byte_size=len(signature), content_type="image/png",
        )
        assets = rendering_assets()
        key = asset_key(assets)
        old.get_model("inventory", "ReportTemplate").objects.get_or_create(key=key, defaults={"assets": assets})
        year = movement.date.year
        number = f"Mov-1/{year % 100:02}"
        metadata = report_snapshot(movement, actor=actor)
        metadata.update(
            report_number=number, report_year=year, report_sequence=1,
            template_key=key, signature_sha256=signature_hash,
        )
        original = render_pdf(metadata, signature)
        document = documents.create(
            movement=movement, kind="pdf", storage_key=f"{uuid.uuid4()}.pdf",
            sha256=hashlib.sha256(original).hexdigest(), byte_size=len(original),
            content_type="application/pdf", metadata=metadata,
        )
        file = old.get_model("inventory", "ReportFile").objects.create(document=document, payload=original)
        old.get_model("inventory", "ReportSequence").objects.create(year=year, last_number=1)
        identity = old.get_model("inventory", "ReportNumber").objects.create(
            movement=movement, document=document, year=year, number=1,
        )
        reference.current_stock = 30
        reference.save(update_fields=["current_stock"])
        movement.status = "confirmed"
        movement.save(update_fields=["status"])
        file.payload = None
        file.save(update_fields=["payload"])
        return movement.pk, document.pk, identity.pk, number, original, metadata

    def test_upgrade_keeps_a3_numbers_no_pdf_history_passwords_and_signed_evidence(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        actor = User.objects.create(
            username="a4-old-schema-admin",
            role="admin",
            password=make_password(secrets.token_urlsafe(32)),
        )
        profile, _ = AccessProfile.objects.get_or_create(
            name="Substituto", defaults={"capabilities": SUBSTITUTE}
        )
        sub = User.objects.create(
            username="a4-old-schema-sub",
            role="custom",
            access_profile=profile,
            password=make_password(secrets.token_urlsafe(32)),
            must_change_password=True,
        )
        hashes = (actor.password, sub.password)
        try:
            executor.migrate([("inventory", "0013_protect_a2_evidence_on_reverse")])
            old = executor.loader.project_state(
                [("inventory", "0013_protect_a2_evidence_on_reverse")]
            ).apps
            OldMovement = old.get_model("inventory", "Movement")
            OldLine = old.get_model("inventory", "MovementLine")
            location = old.get_model("inventory", "Location").objects.create(name="Local A3 anterior fictício")
            reference = old.get_model("inventory", "Reference").objects.create(
                code="A4-OLD",
                name="Garrafa histórica A3 fictícia",
                current_stock=32,
                box_capacity=6,
                location=location,
            )
            historical = OldMovement.objects.create(
                kind="entry",
                workflow_version=1,
                created_by_id=actor.pk,
                confirmed_by_id=actor.pk,
                date=timezone.localdate(),
                occurred_at=timezone.now(),
                person_name="Cliente histórico fictício",
            )
            OldLine.objects.create(
                movement_id=historical.pk,
                reference_id=reference.pk,
                quantity=2,
                units=2,
                box_capacity=6,
                reference_name=reference.name,
                stock_before=30,
                stock_after=32,
            )
            historical.status = "confirmed"
            historical.save(update_fields=["status"])
            numbered_id, document_id, identity_id, number, original, metadata = self.create_signed_a3_report(
                old, actor, reference,
            )
            executor = MigrationExecutor(connection)
            executor.migrate(latest)
            self.assertFalse(ReportNumber.objects.filter(movement_id=historical.pk).exists())
            self.assertIn("Identificador técnico", str(Movement.objects.get(pk=historical.pk)))
            identity = ReportNumber.objects.get(movement_id=numbered_id)
            self.assertEqual((identity.pk, str(identity), identity.document_id), (identity_id, number, document_id))
            self.assertEqual(ReportSequence.objects.get().last_number, 1)
            actor.refresh_from_db()
            sub.refresh_from_db()
            self.assertEqual((actor.password, sub.password), hashes)
            self.assertTrue(sub.must_change_password)
            self.assertEqual(sub.access_profile_id, profile.pk)
            self.assertIsNone(ReportFile.objects.get(document_id=document_id).payload)
            regenerate_pdf(actor=actor, document_id=document_id)
            document = Document.objects.get(pk=document_id)
            self.assertEqual(verified_bytes(document), original)
            self.assertEqual(document.metadata, metadata)
            self.assertTrue(document.movement.documents.filter(kind="signature").exists())
            new = confirmed_operation(actor, Reference.objects.get(pk=reference.pk), kind="entry", report=False)
            self.assertEqual(new.report_number.number, 2)
            self.assertIsNone(new.report_number.document_id)
            self.assertEqual(ReportSequence.objects.get().last_number, 2)
            self.assertEqual(Reference.objects.get(pk=reference.pk).current_stock, 32)
            self.assertFalse(ReportNumber.objects.filter(movement_id=historical.pk).exists())
        finally:
            MigrationExecutor(connection).migrate(latest)
