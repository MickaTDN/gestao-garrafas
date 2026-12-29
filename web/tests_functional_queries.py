import io
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from accounts.models import AccessProfile, User
from inventory.models import (
    AuditEvent,
    Location,
    LocationChange,
    Movement,
    MovementLine,
    Reference,
    Sector,
)
from tests.document_fixtures import confirmed_operation


def rows(response):
    book = load_workbook(io.BytesIO(response.content))
    try:
        return list(book["Dados"].values)
    finally:
        book.close()


class FunctionalQueriesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(username="functional-admin", role=User.Role.ADMIN)
        cls.viewer = User.objects.create_user(username="functional-viewer", role=User.Role.VIEWER)
        cls.location = Location.objects.create(name="Armazém sintético")
        cls.other_location = Location.objects.create(name="Outro armazém sintético")
        cls.sector = Sector.objects.create(location=cls.location, name="Setor Azul")
        cls.other_sector = Sector.objects.create(location=cls.other_location, name="Setor Vermelho")
        cls.inactive = Reference.objects.create(
            name="Lote histórico reservado", code="FASE1-OLD", location=cls.location, active=False,
        )
        cls.active = Reference.objects.create(
            name="Vinho fictício 2026", code="FASE1-001", location=cls.location,
            sector=cls.sector, box_capacity=6, current_stock=12, minimum=36,
        )

    def custom(self, username, permissions):
        profile = AccessProfile.objects.create(name=username, capabilities=permissions)
        return User.objects.create_user(username=username, role=User.Role.CUSTOM, access_profile=profile)

    def request_export(self, dataset, **params):
        return self.client.get(reverse("web:export"), {"dataset": dataset, **params})

    def history_fixture(self, actor, reference, *, kind="entry", instant=None, status="confirmed", extra=None):
        movement = Movement.objects.create(kind=kind, created_by=actor, occurred_at=instant)
        for ref in (reference, extra) if extra else (reference,):
            MovementLine.objects.create(
                movement=movement, reference=ref, reference_name=ref.name, quantity=2,
                target_location=ref.location, target_sector=ref.sector,
            )
        movement.status = status
        movement.save(update_fields=["status"])
        return movement

    def test_each_export_dataset_requires_read_permission_and_filters_cannot_expand_it(self):
        actor = self.custom("export-only", ["export"])
        self.client.force_login(actor)
        datasets = ("stock", "references", "locations", "history", "transfers")
        for dataset in datasets:
            with self.subTest(dataset=dataset):
                self.assertEqual(self.request_export(dataset).status_code, 403)
        self.assertEqual(self.client.get(reverse("web:stock-export")).status_code, 403)
        self.assertFalse(AuditEvent.objects.filter(action="export.created").exists())

        actor.access_profile.capabilities = ["export", "stock_view"]
        actor.access_profile.save(update_fields=["capabilities"])
        allowed = self.request_export("stock")
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual([row[0] for row in rows(allowed)[1:]], [self.active.code])
        for dataset in datasets[1:]:
            self.assertEqual(self.request_export(dataset).status_code, 403)
        self.assertEqual(self.client.get(reverse("web:export") + "?dataset=history&dataset=stock").status_code, 403)
        self.assertEqual(self.client.get(reverse("web:vertente-export")).status_code, 403)

        actor.access_profile.capabilities = ["export", "locations_manage"]
        actor.access_profile.save(update_fields=["capabilities"])
        self.assertEqual(self.request_export("locations").status_code, 200)
        self.assertEqual(self.request_export("locations", q=self.inactive.code).status_code, 403)
        self.assertEqual(self.request_export("locations", state="inactive").status_code, 403)
        form = self.client.get(reverse("web:export")).context["form"]
        self.assertEqual(list(dict(form.fields["dataset"].choices)), ["locations"])

    def test_history_export_respects_owner_kind_revocation_and_inactive_historical_lines(self):
        actor = self.custom("entry-export", ["export", "entry", "stock_view"])
        own = self.history_fixture(actor, self.inactive)
        other = self.history_fixture(self.admin, self.active)
        self.history_fixture(actor, self.active, kind="exit")
        self.history_fixture(actor, self.active, status="draft")
        self.client.force_login(actor)
        result = self.request_export("history", actor=self.admin.pk, created_by=self.admin.pk)
        self.assertEqual(result.status_code, 200)
        self.assertEqual([row[0] for row in rows(result)[1:]], [own.pk])
        self.assertEqual(rows(result)[1][6], self.inactive.code)
        self.assertEqual(self.client.get(reverse("web:operation-detail", args=[own.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("web:operation-detail", args=[other.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("web:reference-detail", args=[self.inactive.pk])).status_code, 404)
        self.assertEqual(self.request_export("history", state="inactive").status_code, 403)

        actor.access_profile.capabilities = ["export", "stock_view"]
        actor.access_profile.save(update_fields=["capabilities"])
        self.assertEqual(self.request_export("history").status_code, 403)
        actor.access_profile.active = False
        actor.access_profile.save(update_fields=["active"])
        self.assertEqual(self.request_export("stock").status_code, 403)

    def test_transfers_follow_confirmed_movement_scope_and_standalone_catalogue_permission(self):
        actor = self.custom("inventory-export", ["export", "inventory", "locations_manage"])
        own = confirmed_operation(
            actor, self.active, kind="inventory", units=12, location=self.other_location,
        )
        other = confirmed_operation(
            self.admin, self.active, kind="inventory", units=12, location=self.location,
        )
        LocationChange.objects.create(
            reference=self.active, changed_by=self.admin, location_before=self.location,
            location_after=self.other_location, reason="Alteração fictícia do catálogo.",
        )
        self.client.force_login(actor)
        own_export = self.request_export("transfers", location=self.other_location.pk)
        self.assertEqual(own_export.status_code, 200)
        self.assertEqual([row[3] for row in rows(own_export)[1:]], [own.pk])
        self.client.force_login(self.viewer)
        self.assertEqual([row[3] for row in rows(self.request_export("transfers"))[1:]], [own.pk, other.pk])
        self.assertEqual(self.request_export("references").status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual([row[3] for row in rows(self.request_export("transfers"))[1:]], [own.pk, other.pk, None])

    def test_standalone_transfers_require_integral_history_even_with_catalogue_and_locations(self):
        catalogue = ["catalog_manage", "locations_manage"]
        actor = self.custom("standalone-transfers", ["export", "history_all", "inventory", *catalogue])
        own = confirmed_operation(actor, self.active, kind="inventory", units=12, location=self.other_location)
        other = confirmed_operation(self.admin, self.active, kind="inventory", units=12, location=self.location)
        LocationChange.objects.create(
            reference=self.inactive, changed_by=self.admin, location_before=self.location,
            location_after=self.other_location, reason="Motivo sintético reservado.",
        )
        self.client.force_login(actor)
        filters = {"q": self.inactive.code, "location": self.location.pk, "scope": "all", "movement": "null"}
        allowed = rows(self.request_export("transfers", **filters))
        self.assertEqual(len(allowed), 2)
        self.assertEqual(allowed[1][1:4], (self.admin.username, self.inactive.code, None))
        self.assertEqual(allowed[1][8], "Motivo sintético reservado.")
        self.assertTrue(allowed[1][0])

        profile = actor.access_profile
        profile.capabilities = ["export", *catalogue]
        profile.save(update_fields=["capabilities"])
        self.assertEqual(self.request_export("transfers", **filters).status_code, 403)
        form = self.client.get(reverse("web:export")).context["form"]
        self.assertNotIn("transfers", dict(form.fields["dataset"].choices))
        mixed = self.client.get(reverse("web:export") + "?dataset=transfers&dataset=locations")
        self.assertEqual(mixed.status_code, 403)

        profile.capabilities.append("inventory")
        profile.save(update_fields=["capabilities"])
        self.assertEqual(rows(self.request_export("transfers", **filters)), allowed[:1])
        scoped = rows(self.request_export("transfers", actor=self.admin.pk, scope="all", state="active"))
        self.assertEqual([row[3] for row in scoped[1:]], [own.pk])
        self.assertNotIn(other.pk, [row[3] for row in scoped[1:]])

        profile.capabilities = ["history_all", *catalogue]
        profile.save(update_fields=["capabilities"])
        self.assertEqual(self.request_export("transfers", **filters).status_code, 403)

    def test_reference_history_button_follows_the_endpoint_permission(self):
        actor = self.custom("detail-without-history", ["stock_view"])
        self.client.force_login(actor)
        detail = reverse("web:reference-detail", args=[self.active.pk])
        history = reverse("web:history") + f"?reference={self.active.pk}"
        self.assertNotContains(self.client.get(detail), "Consultar histórico")
        self.assertEqual(self.client.get(history).status_code, 403)
        for actor in (self.custom("detail-with-own-history", ["stock_view", "entry"]), self.viewer):
            self.client.force_login(actor)
            self.assertContains(self.client.get(detail), f'href="{history}">Consultar histórico')
            self.assertEqual(self.client.get(history).status_code, 200)

    def test_inactive_lookup_is_denied_on_list_and_download_even_with_repeated_state(self):
        self.client.force_login(self.viewer)
        for endpoint in ("stock", "stock-export"):
            url = reverse(f"web:{endpoint}")
            self.assertEqual(self.client.get(url + "?state=inactive").status_code, 403)
            self.assertEqual(self.client.get(url + "?state=all").status_code, 403)
            self.assertEqual(self.client.get(url + "?state=inactive&state=active").status_code, 403)
            filtered = self.client.get(url + "?q=FASE1-OLD")
            self.assertEqual(filtered.status_code, 200)
            if endpoint == "stock-export":
                self.assertEqual(len(rows(filtered)), 1)
            else:
                self.assertNotContains(filtered, self.inactive.name)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("web:reference-detail", args=[self.inactive.pk])), self.inactive.name)
        filtered = self.client.get(reverse("web:stock-export"), {"state": "inactive"})
        self.assertEqual([row[0] for row in rows(filtered)[1:]], [self.inactive.code])

    def test_stock_combined_filters_have_exact_order_totals_and_excel_across_pages(self):
        Reference.objects.bulk_create([
            Reference(
                name=f"Vinho fictício 2026 – lote {i:02}", code=f"FASE1-B{i:02}",
                location=self.location, sector=self.sector, current_stock=i,
            ) for i in range(1, 44)
        ])
        Reference.objects.create(
            name="Vinho fictício 2026 – outro local", code="FASE1-OUTRO",
            location=self.other_location, sector=self.other_sector, current_stock=50,
        )
        self.client.force_login(self.viewer)
        filters = {
            "q": "2026", "location": self.location.pk, "sector": self.sector.pk,
            "state": "active", "availability": "with", "sort": "quantity",
        }
        pages = [self.client.get(reverse("web:stock"), {**filters, "page": number}) for number in (1, 2)]
        displayed = [ref for page in pages for ref in page.context["page_obj"]]
        self.assertEqual(len(displayed), 44)
        self.assertEqual([ref.current_stock for ref in displayed], sorted(
            [12, *range(1, 44)], reverse=True,
        ))
        for page in pages:
            self.assertEqual(page.context["page_obj"].paginator.count, 44)
            self.assertEqual(page.context["total_bottles"], 12 + sum(range(1, 44)))
            self.assertContains(page, 'data-stock-export')
        download = self.client.get(reverse("web:stock-export"), {**filters, "page": 2})
        exported = rows(download)[1:]
        self.assertEqual([row[0] for row in exported], [ref.code for ref in displayed])
        self.assertEqual(sum(row[6] for row in exported), pages[-1].context["total_bottles"])
        self.assertIsNone(exported[0][5])
        self.assertEqual(exported[0][7:9], (None, None))
        code = self.client.get(reverse("web:stock"), {"q": self.active.code})
        self.assertEqual(list(code.context["page_obj"]), [self.active])
        malformed = self.client.get(reverse("web:stock-export"), {**filters, "sector": self.other_sector.pk})
        self.assertEqual(malformed.status_code, 400)

    def test_default_stock_includes_zero_and_alerts_prioritize_zero_then_shortfall(self):
        zeros = [
            Reference.objects.create(
                location=self.location, sector=self.sector, name=name, code=code, minimum=minimum,
            )
            for name, code, minimum in (
                ("Zeta sem garrafas", "FASE1-Z", 2),
                ("Alfa sem garrafas", "FASE1-A", 0),
                ("Sem garrafas e alerta desligado", "FASE1-OFF", None),
            )
        ]
        self.client.force_login(self.viewer)
        url = reverse("web:stock")
        for availability in ("", "without"):
            page = self.client.get(url, {"availability": availability})
            self.assertTrue(set(zeros) <= set(page.context["page_obj"]))
        low = self.client.get(url, {"availability": "low"})
        self.assertCountEqual(low.context["page_obj"], [*zeros[:2], self.active])
        dashboard = self.client.get(reverse("web:home"))
        self.assertEqual(list(dashboard.context["alerts"]), [*zeros[:2], self.active])
        self.assertEqual(dashboard.context["alert_count"], 3)
        self.assertContains(dashboard, "Setor Azul")
        self.assertContains(dashboard, "Ver todos os alertas")

    def test_dashboard_counts_confirmed_operations_at_lisbon_day_boundaries_and_by_profile(self):
        worker = self.custom("daily-entry", ["entry"])
        start = datetime(2026, 7, 3, 23, tzinfo=UTC)  # 00:00 in Lisbon on 4 July.
        end = start + timedelta(days=1)
        self.history_fixture(worker, self.active, instant=start, extra=self.inactive)
        self.history_fixture(self.admin, self.active, kind="exit", instant=end - timedelta(seconds=1))
        for instant in (start - timedelta(seconds=1), end, None):
            self.history_fixture(self.admin, self.active, instant=instant)
        self.history_fixture(worker, self.active, instant=start, status="draft")
        self.history_fixture(self.admin, self.active, instant=start, status="cancelled")
        self.client.force_login(self.admin)
        with patch("django.utils.timezone.now", return_value=start + timedelta(hours=12)):
            dashboard = self.client.get(reverse("web:home"))
            self.assertEqual(dashboard.context["confirmed_counts"], {"entry": 1, "exit": 1})
            self.assertEqual(dashboard.context["pending_counts"], {"entry": 0, "exit": 0})
        self.client.force_login(worker)
        with patch("django.utils.timezone.now", return_value=start + timedelta(hours=12)):
            dashboard = self.client.get(reverse("web:home"))
        self.assertEqual(dashboard.context["confirmed_counts"], {"entry": 1})
        self.assertNotContains(dashboard, "Saídas confirmadas")
        self.assertNotContains(dashboard, "Propostas de Fábio e Daniel")
        self.assertNotContains(dashboard, "Ainda não existem referências")
        self.assertContains(dashboard, "Os meus rascunhos")

    def test_edit_refuses_new_name_collision_and_preserves_existing_homonyms_and_history(self):
        self.client.force_login(self.admin)
        history = self.history_fixture(self.admin, self.active)
        url = reverse("web:reference-edit", args=[self.active.pk])
        payload = {"name": "  LOTE  HISTÓRICO RESERVADO  ", "location": self.location.pk, "box_capacity": 6}
        response = self.client.post(url, payload)
        self.assertContains(response, "Já existem referências com esta designação.", status_code=400)
        self.active.refresh_from_db()
        self.assertEqual((self.active.name, self.active.code, self.active.current_stock), (
            "Vinho fictício 2026", "FASE1-001", 12,
        ))
        self.assertFalse(AuditEvent.objects.filter(action="reference.updated").exists())

        homonym = Reference.objects.create(
            name=self.active.name.upper(), code="FASE1-LEGADO", location=self.other_location,
        )
        response = self.client.post(url, {**payload, "name": self.active.name, "box_capacity": 12})
        self.assertEqual(response.status_code, 302)
        self.active.refresh_from_db()
        self.assertEqual((self.active.box_capacity, self.active.current_stock), (12, 12))
        self.assertTrue(Reference.objects.filter(pk=homonym.pk, code="FASE1-LEGADO").exists())
        line = history.lines.get()
        self.assertEqual((line.reference_id, line.reference_name, line.quantity), (
            self.active.pk, "Vinho fictício 2026", 2,
        ))
