from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import AccessProfile
from inventory import operations
from inventory.documents import verified_bytes
from inventory.models import AuditEvent, Location, Movement, Person, Reference, Sector
from inventory.services import confirm_movement
from tests.document_fixtures import signature_png


class OperationWebTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_user(username="webops-admin", role="admin")
        cls.other = get_user_model().objects.create_user(username="webops-other", role="admin")
        cls.viewer = get_user_model().objects.create_user(username="webops-viewer")
        cls.location = Location.objects.create(name="Local web sintético")
        cls.destination = Location.objects.create(name="Destino web sintético")
        cls.sector = Sector.objects.create(name="Setor web", location=cls.destination)
        cls.ref = Reference.objects.create(
            code="WEBOP-1",
            name="Garrafa web sintética",
            box_capacity=6,
            current_stock=10,
            location=cls.location,
        )
        cls.unknown = Reference.objects.create(
            code="WEBOP-2", name="Sem capacidade sintética", location=cls.location
        )
        cls.inactive = Reference.objects.create(
            code="WEBOP-3", name="Inativa sintética", active=False, location=cls.location
        )

    def setUp(self):
        self.client.force_login(self.admin)

    def draft(self, kind="entry", **kwargs):
        return operations.create_draft(actor=self.admin, kind=kind, references=[self.ref], **kwargs)

    @staticmethod
    def payload(response):
        context = response.context
        initial = context["header"].initial
        data = {
            "revision": initial["revision"],
            "date": initial["date"].isoformat(),
            "person_name": "Pessoa web sintética",
            "reason": initial["reason"],
            "action": "save",
            "search_q": "sintética",
        }
        fs = context["formset"]
        data.update(
            {
                "form-TOTAL_FORMS": len(fs),
                "form-INITIAL_FORMS": len(fs),
                "form-MIN_NUM_FORMS": 0,
                "form-MAX_NUM_FORMS": 30,
            }
        )
        for index, form in enumerate(fs):
            for key, value in form.initial.items():
                data[f"form-{index}-{key}"] = "" if value is None else value
        return data

    def post_edit(self, draft, **changes):
        url = reverse("web:operation-edit", args=[draft.pk])
        data = self.payload(self.client.get(url))
        data.update(changes)
        return self.client.post(url, data)

    def reviewed(self, kind="entry"):
        draft = self.draft(kind)
        response = self.post_edit(draft, **{"form-0-units": 2, "action": "review"})
        self.assertRedirects(response, reverse("web:operation-review", args=[draft.pk]))
        draft.refresh_from_db()
        return draft

    def test_start_all_three_types_and_drafts_owned_only(self):
        for name in ("entry", "exit", "inventory"):
            url = reverse(f"web:{name}")
            data = self.payload(self.client.get(url))
            self.assertEqual(self.client.post(url, data).status_code, 302)
        foreign = operations.create_draft(actor=self.other, kind="entry")
        response = self.client.get(reverse("web:drafts"))
        self.assertEqual(response.context["page_obj"].paginator.count, 3)
        self.assertNotContains(response, reverse("web:operation-edit", args=[foreign.pk]))

    def test_quantity_fields_initially_blank_and_draft_reopens_preserving_blanks(self):
        draft = self.draft()
        response = self.client.get(reverse("web:operation-edit", args=[draft.pk]))
        self.assertContains(response, 'name="form-0-boxes"')
        self.assertNotContains(response, 'name="form-0-boxes" value="0"')
        self.assertNotContains(response, 'name="form-0-units" value="0"')
        self.post_edit(draft, **{"form-0-boxes": "", "form-0-units": "0"})
        line = draft.lines.get()
        self.assertEqual((line.boxes, line.units, line.quantity), (None, 0, 0))
        self.ref.refresh_from_db()
        self.assertEqual(self.ref.current_stock, 10)

    def test_entry_review_requires_explicit_report_choice_and_confirmation(self):
        draft = self.reviewed()
        url = reverse("web:operation-review", args=[draft.pk])
        self.assertEqual(
            self.client.post(url, {"token": draft.review_token, "confirm": "on"}).status_code, 400
        )
        self.assertEqual(
            self.client.post(
                url, {"token": draft.review_token, "report_requested": "yes"}
            ).status_code,
            400,
        )
        response = self.client.post(
            url, {"token": draft.review_token, "confirm": "on", "report_requested": "yes"}
        )
        self.assertRedirects(response, reverse("web:operation-detail", args=[draft.pk]))
        draft.refresh_from_db()
        self.ref.refresh_from_db()
        self.assertTrue(draft.report_requested)
        self.assertEqual(self.ref.current_stock, 12)
        self.assertEqual(
            self.client.post(
                url, {"token": draft.review_token, "confirm": "on", "report_requested": "yes"}
            ).status_code,
            302,
        )
        self.ref.refresh_from_db()
        self.assertEqual(self.ref.current_stock, 12)

    def test_resume_entry_after_midnight_rechecks_permissions_and_uses_new_day(self):
        profile = AccessProfile.objects.create(name="Entrada com retoma fictícia", capabilities=["entry"])
        actor = get_user_model().objects.create_user(username="phase2-resume", role="custom", access_profile=profile)
        before = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
        with patch("django.utils.timezone.now", return_value=before):
            self.client.force_login(actor)
            draft = operations.create_draft(actor=actor, kind="entry", references=[self.ref])
            self.post_edit(draft, **{"form-0-units": 2, "action": "review"})
            draft.refresh_from_db()
            old_token = draft.review_token
        edit = reverse("web:operation-edit", args=[draft.pk])
        review = reverse("web:operation-review", args=[draft.pk])
        details = reverse("web:operation-detail", args=[draft.pk])
        with patch("django.utils.timezone.now", return_value=before + timedelta(minutes=2)):
            self.assertContains(self.client.get(edit), "Rascunho de 31/12/2026")
            self.assertContains(self.client.post(review, {
                "token": old_token, "confirm": "on", "report_requested": "no",
            }), "de outro dia", status_code=400)
            self.assertRedirects(self.post_edit(draft, action="review"), review)
            draft.refresh_from_db()
            body = {"token": draft.review_token, "confirm": "on", "report_requested": "no"}
            self.assertNotEqual(draft.review_token, old_token)
            profile.capabilities = ["stock_view"]
            profile.save(update_fields=["capabilities"])
            self.assertEqual(self.client.post(review, body).status_code, 403)
            self.assertEqual(Reference.objects.get(pk=self.ref.pk).current_stock, 10)
            profile.capabilities = ["entry"]
            profile.save(update_fields=["capabilities"])
            self.assertRedirects(self.client.post(review, body), details)
            self.assertContains(self.client.get(details), "Registar nova entrada")
        draft.refresh_from_db()
        self.assertEqual(draft.created_at, before)
        self.assertEqual(draft.date.isoformat(), "2027-01-01")
        self.assertEqual(str(draft.report_number), "Mov-1/27")

    def test_exit_simple_and_signed_choices_require_valid_signature(self):
        draft = self.reviewed("exit")
        response = self.client.get(reverse("web:operation-review", args=[draft.pk]))
        self.assertContains(response, 'value="signed"')
        rejected = self.client.post(
            reverse("web:operation-review", args=[draft.pk]),
            {
                "token": draft.review_token,
                "confirm": "on",
                "validation": "signed",
                "report_requested": "no",
            },
        )
        self.assertEqual(rejected.status_code, 400)
        self.client.post(
            reverse("web:operation-review", args=[draft.pk]),
            {"token": draft.review_token, "confirm": "on", "validation": "simple", "report_requested": "yes"},
        )
        draft.refresh_from_db()
        self.assertEqual(draft.validation, "simple")
        self.assertTrue(draft.report_requested)
        self.assertTrue(draft.documents.filter(kind="pdf").exists())

    def test_exit_waiver_is_explicit_and_replay_cannot_change_it(self):
        draft = self.reviewed("exit")
        url = reverse("web:operation-review", args=[draft.pk])
        detail = reverse("web:operation-detail", args=[draft.pk])
        base = {"token": draft.review_token, "confirm": "on", "validation": "simple"}
        for forged in ({}, {"report_requested": "0"}, {"report_requested": "no", "validation": "import"},
                       {"report_requested": "no", "validation": "signed", "signature_data": signature_png()},
                       {"report_requested": "no", "signature_data": signature_png()}):
            self.assertEqual(self.client.post(url, {**base, **forged}).status_code, 400)
        self.assertEqual(Reference.objects.get(pk=self.ref.pk).current_stock, 10)
        result = self.client.post(url, {**base, "report_requested": "no", "exit_pdf_waived": "false"})
        self.assertRedirects(result, detail)
        self.assertRedirects(self.client.post(url, {**base, "report_requested": "yes"}), detail)
        draft.refresh_from_db()
        self.assertTrue(draft.exit_pdf_waived)
        self.assertIsNone(draft.report_number.document_id)
        self.assertContains(self.client.get(detail), "PDF dispensado na confirmação.")
        self.assertEqual(Reference.objects.get(pk=self.ref.pk).current_stock, 8)

    def test_exit_insufficient_quantity_keeps_other_line_and_can_be_corrected(self):
        draft = self.draft("exit")
        self.post_edit(draft, add_reference=self.unknown.pk)
        ref_line = draft.lines.get(reference=self.ref)
        unknown_line = draft.lines.get(reference=self.unknown)
        count = {f"form-{i}-units": 1 for i in range(2)}
        self.post_edit(draft, **count)
        draft.refresh_from_db()
        bad = self.post_edit(draft, **{"form-0-units": 11, "action": f"check:{ref_line.pk}"})
        self.assertContains(bad, "Stock insuficiente", status_code=400)
        unknown_line.refresh_from_db()
        self.assertEqual(unknown_line.units, 1)
        ok = self.post_edit(draft, **{"form-0-units": 3, "action": f"check:{ref_line.pk}"})
        self.assertEqual(ok.status_code, 302)
        ref_line.refresh_from_db()
        self.assertTrue(ref_line.quantity_checked)
        self.assertEqual(ref_line.units, 3)

    def test_existing_entry_selection_links_back_and_proposal_cancel_creates_nothing(self):
        draft = self.draft()
        edit = reverse("web:operation-edit", args=[draft.pk])
        result = self.client.get(edit, {"q": self.ref.code, "partial": "references"})
        self.assertContains(result, "Ir para a linha existente")
        self.assertContains(result, f'data-open-line="{draft.lines.get().pk}"')
        self.assertNotContains(result, f'value="add:{self.ref.pk}"')
        data = self.payload(self.client.get(edit))
        self.client.post(edit, {**data, "add_reference": self.ref.pk})
        self.assertEqual(draft.lines.count(), 1)
        draft.refresh_from_db()
        proposal = reverse("web:operation-reference", args=[draft.pk])
        response = self.client.post(proposal, {
            "name": "Proposta sintética cancelada", "location": self.location.pk,
            "box_capacity": 6, "revision": draft.revision, "units": 2,
        })
        self.assertRedirects(response, edit)
        draft.refresh_from_db()
        cancel = reverse("web:operation-cancel", args=[draft.pk])
        self.client.post(cancel, {"revision": draft.revision, "confirm": "yes"})
        self.assertFalse(Reference.objects.filter(name="Proposta sintética cancelada").exists())
        self.assertEqual(Reference.objects.get(pk=self.ref.pk).current_stock, 10)

    def test_forged_stock_quantity_status_kind_actor_and_line_totals_ignored(self):
        draft = self.draft()
        self.post_edit(
            draft,
            **{
                "form-0-boxes": 1,
                "form-0-units": 2,
                "form-0-quantity": 999,
                "current_stock": 999,
                "status": "confirmed",
                "kind": "exit",
                "created_by": self.other.pk,
                "validation": "signed",
                "workflow_version": 0,
            },
        )
        draft.refresh_from_db()
        self.ref.refresh_from_db()
        self.assertEqual(
            (draft.kind, draft.status, draft.created_by_id, draft.workflow_version),
            ("entry", "draft", self.admin.pk, 1),
        )
        self.assertEqual(
            (draft.lines.get().quantity, self.ref.current_stock, draft.validation), (8, 10, "")
        )

    def test_forged_row_id_or_basis_token_or_formset_truncation_rejected(self):
        for changes in (
            {"form-0-id": 99999},
            {"form-0-basis_token": "forged"},
            {"form-TOTAL_FORMS": 0},
            {"form-TOTAL_FORMS": 100000},
        ):
            with self.subTest(changes=changes):
                draft = self.draft()
                response = self.post_edit(draft, **changes)
                self.assertEqual(response.status_code, 400)
                self.assertIsNone(draft.lines.get().quantity)
                self.assertEqual(draft.audit_events.count(), 1)

    def test_negative_fractional_and_capacity_unknown_boxes_rejected(self):
        for value in (-2, "0.5"):
            with self.subTest(value=value):
                response = self.post_edit(self.draft(), **{"form-0-units": value})
                self.assertEqual(response.status_code, 400)
        draft = operations.create_draft(actor=self.admin, kind="entry", references=[self.unknown])
        self.assertContains(
            self.post_edit(draft, **{"form-0-boxes": 1}), "Capacidade", status_code=400
        )

    def test_search_add_multiple_refs_and_remove_before_review(self):
        draft = operations.create_draft(actor=self.admin, kind="entry")
        self.post_edit(draft, add_reference=[self.ref.pk, self.unknown.pk])
        self.assertEqual(draft.lines.count(), 2)
        self.post_edit(draft, **{"form-0-remove": "on", "form-1-units": 2})
        self.assertEqual(draft.lines.count(), 1)
        self.assertEqual(draft.lines.get().reference_id, self.unknown.pk)

    def test_inactive_search_warning_and_explicit_reactivation_keeps_original(self):
        draft = self.draft()
        url = reverse("web:operation-edit", args=[draft.pk])
        response = self.client.get(url, {"q": "Inativa sintética"})
        self.assertContains(response, "Esta referência já existe e está inativa")
        self.assertContains(response, self.inactive.code)
        self.assertContains(response, self.location.name)
        activation = reverse("web:operation-reactivate", args=[draft.pk, self.inactive.pk])
        self.assertEqual(self.client.get(activation).status_code, 200)
        self.inactive.refresh_from_db()
        self.assertFalse(self.inactive.active)
        self.assertEqual(self.client.post(activation).status_code, 400)
        self.client.post(activation, {"confirm": "yes"})
        self.inactive.refresh_from_db()
        self.assertTrue(self.inactive.active)
        self.assertEqual(self.inactive.code, "WEBOP-3")
        self.assertEqual(Reference.objects.count(), 3)

    def test_inactive_search_and_selection_require_catalogue_access_on_every_request(self):
        profile = AccessProfile.objects.create(
            name="Operador de pesquisa sintético", capabilities=["entry", "exit", "inventory", "catalog_manage"],
        )
        actor = get_user_model().objects.create_user(
            username="webops-search", role="custom", access_profile=profile,
        )
        draft = operations.create_draft(actor=actor, kind="entry")
        self.client.force_login(actor)
        entry = reverse("web:entry")
        edit = reverse("web:operation-edit", args=[draft.pk])
        for url in (entry, edit):
            self.assertContains(self.client.get(url, {"q": "Inativa", "partial": "references"}), self.inactive.name)

        profile.capabilities = ["entry", "exit", "inventory"]
        profile.save(update_fields=["capabilities"])
        for url in (entry, edit, reverse("web:exit"), reverse("web:inventory")):
            for partial in ("", "references"):
                result = self.client.get(url, {"q": "Inativa", "partial": partial, "state": "all"})
                self.assertNotContains(result, self.inactive.name)
                self.assertNotContains(result, self.inactive.code)
                self.assertFalse(result.context["refs_page"].object_list)
        for url in (entry, edit):
            result = self.client.get(url, {"q": "sintética", "partial": "references"})
            self.assertContains(result, self.ref.name)
            self.assertNotContains(result, self.inactive.name)
            data = self.payload(self.client.get(url))
            for selection in (
                {"add_reference": self.inactive.pk},
                {"action": f"add:{self.inactive.pk}"},
                {"action": f"reactivate:{self.inactive.pk}"},
            ):
                result = self.client.post(url, {**data, **selection})
                self.assertNotContains(result, self.inactive.name, status_code=400)
                self.assertNotContains(result, self.inactive.code, status_code=400)
        activation = reverse("web:operation-reactivate", args=[draft.pk, self.inactive.pk])
        self.assertEqual(self.client.get(activation).status_code, 403)
        self.assertEqual(self.client.post(activation, {"confirm": "yes"}).status_code, 403)
        proposal = reverse("web:operation-reference", args=[draft.pk])
        result = self.client.post(proposal, {"name": self.inactive.name, "location": self.location.pk})
        self.assertNotContains(result, self.inactive.code, status_code=403)
        draft.refresh_from_db()
        self.inactive.refresh_from_db()
        self.assertFalse(self.inactive.active)
        self.assertEqual((draft.revision, Movement.objects.count(), draft.lines.count()), (0, 1, 0))

    def test_entry_draft_keeps_deactivated_lines_private_and_can_still_be_cancelled(self):
        profile = AccessProfile.objects.create(name="Entrada sintética", capabilities=["entry"])
        actor = get_user_model().objects.create_user(
            username="webops-draft", role="custom", access_profile=profile,
        )
        self.client.force_login(actor)
        draft = operations.create_draft(actor=actor, kind="entry", references=[self.ref])
        edit = reverse("web:operation-edit", args=[draft.pk])
        data = self.payload(self.client.get(edit))
        self.client.post(edit, {**data, "form-0-units": 2, "action": "review"})
        draft.refresh_from_db()
        self.assertIsNotNone(draft.review_token)
        Reference.objects.filter(pk=self.ref.pk).update(active=False)
        review = reverse("web:operation-review", args=[draft.pk])
        for result in (
            self.client.get(edit),
            self.client.post(edit, {**data, "revision": draft.revision}),
            self.client.get(review),
            self.client.post(review, {"token": draft.review_token}),
        ):
            self.assertNotContains(result, self.ref.name, status_code=403)
            self.assertNotContains(result, self.ref.code, status_code=403)
        self.assertEqual(draft.lines.count(), 1)
        self.assertEqual(Reference.objects.get(pk=self.ref.pk).current_stock, 10)
        cancel = reverse("web:operation-cancel", args=[draft.pk])
        self.assertRedirects(
            self.client.post(cancel, {"confirm": "yes", "revision": draft.revision}), reverse("web:entry"),
        )

    def test_save_before_new_reference_and_duplicate_guard_across_locations(self):
        draft = self.draft()
        response = self.post_edit(draft, **{"form-0-units": 3, "action": "new-reference"})
        url = reverse("web:operation-reference", args=[draft.pk])
        self.assertRedirects(response, url)
        self.assertEqual(draft.lines.get().units, 3)
        response = self.client.post(
            url, {"name": "  INATIVA   SINTÉTICA ", "location": self.destination.pk}
        )
        self.assertContains(response, self.inactive.code, status_code=400)
        self.assertContains(response, "Rever reativação", status_code=400)
        self.assertEqual(Reference.objects.count(), 3)
        response = self.client.post(
            url,
            {
                "name": "Nova garrafa sintética",
                "location": self.location.pk,
                "box_capacity": 6,
                "current_stock": 888,
                "revision": Movement.objects.get(pk=draft.pk).revision,
                "units": 2,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Reference.objects.filter(name="Nova garrafa sintética").exists())
        draft.refresh_from_db()
        self.assertEqual(draft.source_metadata["reference_proposals"][0]["units"], 2)
        self.assertEqual(draft.lines.get().units, 3)

    def test_exit_inventory_cannot_create_or_reactivate_references_even_forged_requests(self):
        for kind in ("exit", "inventory"):
            with self.subTest(kind=kind):
                draft = self.draft(kind)
                self.assertNotContains(
                    self.client.get(reverse("web:operation-edit", args=[draft.pk])),
                    "Guardar e criar nova referência",
                )
                self.assertEqual(
                    self.client.get(
                        reverse("web:operation-reference", args=[draft.pk])
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    self.client.post(
                        reverse("web:operation-reactivate", args=[draft.pk, self.inactive.pk]),
                        {"confirm": "yes"},
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    self.post_edit(draft, add_reference=self.inactive.pk).status_code, 400
                )
                self.assertEqual(self.post_edit(draft, action="new-reference").status_code, 400)

    def test_incomplete_or_zero_entry_cannot_reach_review(self):
        for value in ("", 0):
            draft = self.draft()
            response = self.post_edit(draft, **{"form-0-units": value, "action": "review"})
            self.assertEqual(response.status_code, 302)
            draft.refresh_from_db()
            self.assertIsNone(draft.review_token)
            self.assertEqual(draft.status, "draft")
            self.assertEqual(
                self.client.get(reverse("web:operation-review", args=[draft.pk])).status_code, 302
            )

    def test_cancel_requires_explicit_post_and_preserves_lines(self):
        draft = self.draft()
        url = reverse("web:operation-cancel", args=[draft.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.post(url, {"revision": draft.revision}).status_code, 400)
        self.client.post(url, {"revision": draft.revision, "confirm": "yes"})
        draft.refresh_from_db()
        self.assertEqual((draft.status, draft.lines.count()), ("cancelled", 1))
        self.assertEqual(
            self.client.get(reverse("web:operation-edit", args=[draft.pk])).status_code, 404
        )

    def test_inventory_explicit_zero_and_location_change_atomic_confirmation(self):
        draft = self.draft("inventory")
        response = self.post_edit(
            draft,
            **{
                "form-0-boxes": "",
                "form-0-units": 0,
                "form-0-reason": "Contagem zero sintética",
                "form-0-target_location": self.destination.pk,
                "form-0-target_sector": self.sector.pk,
                "action": "review",
            },
        )
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db()
        self.assertIsNotNone(draft.review_token)
        response = self.client.post(
            reverse("web:operation-review", args=[draft.pk]),
            {"token": draft.review_token, "confirm": "on"},
        )
        self.assertRedirects(response, reverse("web:operation-detail", args=[draft.pk]))
        self.ref.refresh_from_db()
        self.assertEqual(
            (self.ref.current_stock, self.ref.location_id, self.ref.sector_id),
            (0, self.destination.pk, self.sector.pk),
        )
        self.assertEqual((draft.lines.get().counted_quantity, draft.lines.get().quantity), (0, -10))

    def test_full_inventory_scope_filters_and_pagination_preserve_uncounted(self):
        Reference.objects.bulk_create(
            [
                Reference(
                    code=f"W-PAGE-{i:03}", name=f"Página sintética {i}", location=self.destination
                )
                for i in range(65)
            ]
        )
        start_url = reverse("web:inventory") + f"?location={self.destination.pk}"
        data = self.payload(self.client.get(start_url))
        data["inventory_scope"] = "full"
        response = self.client.post(start_url, data)
        self.assertEqual(response.status_code, 302)
        draft = Movement.objects.get(inventory_scope="full")
        self.assertEqual(draft.lines.count(), 67)
        self.assertEqual(draft.lines.filter(counted_quantity__isnull=True).count(), 67)
        self.assertTrue(draft.lines.filter(reference=self.ref).exists())
        self.assertTrue(draft.lines.filter(reference=self.unknown).exists())
        url = reverse("web:operation-edit", args=[draft.pk])
        response = self.client.get(url, {"page": 2})
        self.assertEqual(len(response.context["pairs"]), 30)
        self.assertContains(response, "0 / 67 referências contadas")
        data = self.payload(response)
        data["form-0-units"] = 0
        self.assertEqual(self.client.post(url + "?page=2", data).status_code, 302)
        self.assertEqual(draft.lines.filter(counted_quantity=0).count(), 1)
        self.assertEqual(draft.lines.filter(counted_quantity__isnull=True).count(), 66)

    def test_stock_conflict_during_count_post_and_after_review_requires_new_conference(self):
        draft = self.draft("inventory")
        url = reverse("web:operation-edit", args=[draft.pk])
        data = self.payload(self.client.get(url))
        data["form-0-units"] = 10
        Reference.objects.filter(pk=self.ref.pk).update(current_stock=11, stock_version=1)
        self.assertContains(self.client.post(url, data), "mudou enquanto contava", status_code=400)
        self.assertIsNone(draft.lines.get().counted_quantity)
        self.post_edit(
            draft, **{"form-0-units": 10, "form-0-reason": "Diferença", "action": "review"}
        )
        draft.refresh_from_db()
        Reference.objects.filter(pk=self.ref.pk).update(current_stock=12, stock_version=2)
        response = self.client.post(
            reverse("web:operation-review", args=[draft.pk]),
            {"token": draft.review_token, "confirm": "on"},
        )
        self.assertContains(response, "stock na contagem 11, stock atual 12", status_code=400)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "draft")
        self.assertEqual(self.ref.__class__.objects.get(pk=self.ref.pk).current_stock, 12)

    def test_person_names_are_searchable_and_normalized_without_duplicates(self):
        Person.objects.create(name="Pessoa web sintética")
        draft = self.draft()
        self.assertContains(
            self.client.get(reverse("web:operation-edit", args=[draft.pk])),
            '<option value="Pessoa web sintética">',
        )
        self.post_edit(draft, person_name="  PESSOA   WEB SINTÉTICA ")
        self.assertEqual(Person.objects.count(), 1)

    def test_viewer_read_confirmed_history_but_no_operational_writes_or_drafts(self):
        draft = self.reviewed()
        confirmed = confirm_movement(
            draft.pk, actor=self.admin, review_token=draft.review_token, report_requested=False
        )
        other_draft = self.draft()
        self.client.force_login(self.viewer)
        self.assertContains(
            self.client.get(reverse("web:operation-detail", args=[confirmed.pk])),
            "Stock antes / após",
        )
        self.assertContains(
            self.client.get(reverse("web:history")), "Caixas / garrafas introduzidas"
        )
        for name, args in (
            ("drafts", []),
            ("operation-edit", [other_draft.pk]),
            ("operation-review", [other_draft.pk]),
            ("operation-cancel", [other_draft.pk]),
            ("operation-reference", [other_draft.pk]),
            ("operation-correction", [confirmed.pk]),
        ):
            for method in (self.client.get, self.client.post):
                with self.subTest(name=name, method=method.__name__):
                    self.assertEqual(method(reverse(f"web:{name}", args=args)).status_code, 403)
        self.assertNotContains(
            self.client.get(reverse("web:operation-detail", args=[confirmed.pk])),
            "Registar correção relacionada",
        )
        self.assertEqual(
            self.client.get(reverse("web:operation-detail", args=[other_draft.pk])).status_code, 404
        )

    def test_other_admin_cannot_access_or_write_own_drafts(self):
        draft = self.draft()
        self.client.force_login(self.other)
        for name in (
            "operation-edit",
            "operation-review",
            "operation-cancel",
            "operation-reference",
        ):
            self.assertEqual(
                self.client.get(reverse(f"web:{name}", args=[draft.pk])).status_code, 404
            )
            self.assertEqual(
                self.client.post(reverse(f"web:{name}", args=[draft.pk])).status_code, 404
            )

    def test_csrf_is_enforced_for_all_mutations(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(client.post(reverse("web:entry")).status_code, 403)
        draft = self.draft()
        self.assertEqual(
            client.post(reverse("web:operation-edit", args=[draft.pk])).status_code, 403
        )
        self.assertEqual(
            client.post(reverse("web:operation-review", args=[draft.pk])).status_code, 403
        )
        self.assertEqual(
            client.post(reverse("web:operation-cancel", args=[draft.pk])).status_code, 403
        )
        self.assertEqual(AuditEvent.objects.filter(action="movement.confirmed").count(), 0)

    def test_direct_forms_get_is_side_effect_free_and_navigation_hides_drafts(self):
        for kind in ("entry", "exit", "inventory"):
            with self.subTest(kind=kind):
                response = self.client.get(reverse(f"web:{kind}"))
                self.assertContains(response, 'id="operation-form"')
                self.assertContains(response, 'id="reference-results"')
                self.assertContains(response, 'name="date"')
                self.assertNotContains(response, "Criar rascunho")
                self.assertNotContains(response, "Os meus rascunhos")
                self.assertNotContains(response, reverse("web:drafts"))
                self.assertNotContains(response, "Motivo da correção")
        self.assertFalse(Movement.objects.exists())
        self.assertFalse(AuditEvent.objects.exists())
        self.ref.refresh_from_db()
        self.assertEqual(self.ref.current_stock, 10)

    def test_first_selection_creates_only_internal_draft_and_audit(self):
        for kind in ("entry", "exit", "inventory"):
            with self.subTest(kind=kind):
                url = reverse(f"web:{kind}")
                data = self.payload(self.client.get(url))
                data.update(add_reference=[self.ref.pk, self.unknown.pk])
                response = self.client.post(url, data)
                self.assertEqual(response.status_code, 302)
                draft = Movement.objects.latest("pk")
                self.assertEqual(
                    (draft.kind, draft.status, draft.lines.count()), (kind, "draft", 2)
                )
                self.assertFalse(draft.lines.exclude(quantity=None).exists())
                self.assertTrue(draft.audit_events.exists())
                self.ref.refresh_from_db()
                self.assertEqual(self.ref.current_stock, 10)

    def test_invalid_first_post_rolls_back_draft_person_and_audit(self):
        for changes in (
            {"add_reference": "forged"},
            {"add_reference": self.inactive.pk},
            {"revision": 9},
            {"action": "confirm"},
            {"action": "new-reference"},
        ):
            url = reverse("web:exit")
            data = self.payload(self.client.get(url))
            data.update(changes)
            self.assertEqual(self.client.post(url, data).status_code, 400)
            self.assertFalse(Movement.objects.exists())
            self.assertFalse(Person.objects.exists())
            self.assertFalse(AuditEvent.objects.exists())

        # The inactive entry candidate is visible, so failure occurs inside save_draft,
        # after create_draft has written its internal record and audit event.
        url = reverse("web:entry")
        data = self.payload(self.client.get(url))
        data["add_reference"] = self.inactive.pk
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertFalse(Movement.objects.exists())
        self.assertFalse(AuditEvent.objects.exists())
        self.assertFalse(Person.objects.exists())

    def test_entry_exit_search_by_name_or_code_ignores_forged_location_and_sector_filters(self):
        for kind in ("entry", "exit"):
            url = reverse(f"web:{kind}")
            response = self.client.get(
                url, {"q": "garrafa WEB", "location": self.destination.pk, "sector": self.sector.pk}
            )
            self.assertEqual(list(response.context["refs_page"]), [self.ref])
            self.assertNotContains(response, 'name="location"')
            self.assertNotContains(response, 'name="sector"')
            self.assertNotContains(response, self.ref.code)
            self.assertEqual(
                self.client.get(url, {"q": self.ref.code}).context["refs_page"].paginator.count, 1
            )

    def test_form_order_and_normal_observations_correction_reason_separate(self):
        for kind in ("entry", "exit", "inventory"):
            response = self.client.get(reverse("web:operation-edit", args=[self.draft(kind).pk]))
            html = response.content.decode()
            self.assertLess(
                html.index('aria-label="Pesquisar referências"'),
                html.index('id="reference-results"'),
            )
            self.assertLess(
                html.index('id="reference-results"'), html.index('id="operation-lines"')
            )
            self.assertLess(html.index('id="operation-lines"'), html.index('name="date"'))
            self.assertLess(html.index('name="date"'), html.index('name="reason"'))
            self.assertNotIn("Motivo da correção", html)
            if kind == "entry":
                self.assertLess(
                    html.index('id="operation-lines"'), html.index('value="new-reference"')
                )
                self.assertLess(html.index('value="new-reference"'), html.index('name="date"'))
        original = self.reviewed()
        confirm_movement(
            original.pk,
            actor=self.admin,
            review_token=original.review_token,
            report_requested=False,
        )
        url = reverse("web:operation-correction", args=[original.pk])
        self.assertContains(self.client.get(url), "Motivo da correção")
        self.client.post(url, {"reason": ""})
        self.assertFalse(Movement.objects.filter(correction_of=original).exists())

    def test_operation_review_shows_previous_stock_and_box_breakdown_matches_pdf(self):
        import io

        from pypdf import PdfReader

        for kind, boxes, units, final in (
            ("entry", 1, 8, "4 caixas"),
            ("exit", 1, 4, "0 garrafas"),
        ):
            with self.subTest(kind=kind):
                self.ref.refresh_from_db()
                draft = self.draft(kind)
                self.post_edit(
                    draft,
                    **{
                        "form-0-boxes": boxes,
                        "form-0-units": units,
                        "reason": "Observação sintética",
                        "action": "review",
                    },
                )
                draft.refresh_from_db()
                response = self.client.get(reverse("web:operation-review", args=[draft.pk]))
                self.assertContains(response, "Referência</th>")
                self.assertContains(
                    response, "Quantidade a entrar" if kind == "entry" else "Quantidade a sair"
                )
                self.assertContains(response, "1 caixa + " + str(units) + " garrafas")
                self.assertContains(response, final)
                self.assertContains(response, "Stock anterior</th>")
                for hidden in ("Variação", "Capacidade", self.ref.code):
                    self.assertNotContains(response, hidden)
                confirmed = confirm_movement(
                    draft.pk,
                    actor=self.admin,
                    review_token=draft.review_token,
                    report_requested=True,
                )
                document = confirmed.documents.get(kind="pdf")
                text = "\n".join(
                    page.extract_text()
                    for page in PdfReader(io.BytesIO(verified_bytes(document))).pages
                )
                for shown in (
                    "Quantidade movimentada",
                    "1 caixa + " + str(units) + " garrafas",
                    final,
                    "Observação sintética",
                    "Gestão Vertente Aveludada",
                ):
                    self.assertIn(shown, text)
                for hidden in ("Stock antes", "Variação", "capacidade", self.ref.code):
                    self.assertNotIn(hidden, text)
                self.assertEqual(document.metadata["lines"][0]["boxes"], boxes)
                self.assertEqual(document.metadata["lines"][0]["before"], 10)
                # Separate scenarios, restoring only this synthetic fixture.
                if kind == "entry":
                    Reference.objects.filter(pk=self.ref.pk).update(current_stock=10)

    def test_changed_stock_review_never_displays_stale_final_quantity(self):
        draft = self.reviewed("exit")
        Reference.objects.filter(pk=self.ref.pk).update(current_stock=9, stock_version=1)
        response = self.client.get(reverse("web:operation-review", args=[draft.pk]))
        self.assertContains(response, "Requer nova conferência")
        self.assertContains(response, " disabled>Confirmar saída")
        self.assertNotContains(response, "1 caixa + 2 garrafas")

    def test_catalogue_and_inventory_reject_foreign_sector(self):
        create = self.client.post(
            reverse("web:reference-create"),
            {"name": "Outra fictícia", "location": self.location.pk, "sector": self.sector.pk},
        )
        self.assertContains(create, "O setor não pertence", status_code=400)
        edit = self.client.post(
            reverse("web:reference-edit", args=[self.ref.pk]),
            {"name": self.ref.name, "location": self.location.pk, "sector": self.sector.pk},
        )
        self.assertContains(edit, "O setor não pertence", status_code=400)
        response = self.post_edit(
            self.draft("inventory"),
            **{"form-0-target_location": self.location.pk, "form-0-target_sector": self.sector.pk},
        )
        self.assertEqual(response.status_code, 400)
        self.ref.refresh_from_db()
        self.assertEqual(
            (self.ref.location_id, self.ref.sector_id, self.ref.current_stock),
            (self.location.pk, None, 10),
        )

    def test_pending_operations_only_own_kind_cancel_keeps_stock_and_history(self):
        own = self.draft("entry")
        other_kind = self.draft("exit")
        foreign = operations.create_draft(actor=self.other, kind="entry")
        response = self.client.get(reverse("web:entry"))
        self.assertContains(response, reverse("web:operation-edit", args=[own.pk]))
        for hidden in (other_kind, foreign):
            self.assertNotContains(response, reverse("web:operation-edit", args=[hidden.pk]))
        self.assertRedirects(
            self.client.post(
                reverse("web:operation-cancel", args=[own.pk]), {"confirm": "yes", "revision": 0}
            ),
            reverse("web:entry"),
        )
        self.assertEqual(own.lines.count(), 1)
        self.assertTrue(own.audit_events.filter(action="movement.cancelled").exists())
        self.ref.refresh_from_db()
        self.assertEqual(self.ref.current_stock, 10)

    def test_inventory_type_preserved_during_scope_search(self):
        response = self.client.get(
            reverse("web:inventory"), {"inventory_scope": "full", "location": self.location.pk}
        )
        self.assertEqual(response.context["scope_form"]["inventory_scope"].value(), "full")
        self.assertFalse(Movement.objects.exists())
