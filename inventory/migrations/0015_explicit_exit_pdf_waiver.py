from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def guards(*, allow_exit_waiver):
    def no_pdf(row, *, inserting=False):
        entry = f"{row}.kind='entry'"
        if not inserting:
            entry += f" AND NOT {row}.report_requested"
        if not allow_exit_waiver:
            return f"({entry})"
        return (
            f"(({entry}) OR ({row}.kind='exit' AND {row}.validation='simple' "
            f"AND NOT {row}.report_requested AND {row}.exit_pdf_waived))"
        )

    return f"""
CREATE OR REPLACE FUNCTION inventory_a2_number_insert_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM 1 FROM inventory_movement m JOIN inventory_reportsequence s ON s.year=NEW.year
  WHERE m.id=NEW.movement_id AND m.status='draft' AND m.kind IN ('entry','exit','inventory')
    AND EXTRACT(YEAR FROM m.date)::integer=NEW.year AND s.last_number>=NEW.number
    AND ((NEW.document_id IS NULL AND {no_pdf('m', inserting=True)}) OR EXISTS (
      SELECT 1 FROM inventory_document d WHERE d.id=NEW.document_id AND d.movement_id=m.id
        AND d.kind='pdf' AND d.metadata->>'presentation'='3'
        AND (d.metadata->>'report_year')::integer=NEW.year
        AND (d.metadata->>'report_sequence')::bigint=NEW.number
        AND d.metadata->>'report_number'=('Mov-' || NEW.number::text || '/' || lpad(mod(NEW.year,100)::text,2,'0'))
    ));
  IF NOT FOUND THEN RAISE EXCEPTION 'Movement number must match allocated year and PDF evidence' USING ERRCODE='23514'; END IF;
  RETURN NEW;
END; $$;
CREATE OR REPLACE FUNCTION inventory_a4_confirmation_number_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.kind IN ('entry','exit','inventory') THEN
    PERFORM 1 FROM inventory_reportnumber n WHERE n.movement_id=NEW.id
      AND n.year=EXTRACT(YEAR FROM NEW.date)::integer
      AND (n.document_id IS NOT NULL OR {no_pdf('NEW')});
    IF NOT FOUND THEN RAISE EXCEPTION 'New confirmed operation requires its immutable annual identity' USING ERRCODE='23514'; END IF;
  END IF;
  RETURN NULL;
END; $$;
CREATE OR REPLACE FUNCTION inventory_a4_number_confirmation_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM 1 FROM inventory_movement m WHERE m.id=NEW.movement_id AND m.status='confirmed'
    AND EXTRACT(YEAR FROM m.date)::integer=NEW.year
    AND (NEW.document_id IS NOT NULL OR {no_pdf('m')});
  IF NOT FOUND THEN RAISE EXCEPTION 'Annual identity may commit only with its confirmed movement' USING ERRCODE='23514'; END IF;
  RETURN NULL;
END; $$;
"""


def install(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(guards(allow_exit_waiver=True), params=None)


def remove(apps, schema_editor):
    numbers = apps.get_model("inventory", "ReportNumber").objects.using(schema_editor.connection.alias)
    if numbers.filter(movement__kind="exit", document__isnull=True).exists():
        raise IrreversibleError("Existem saídas com número anual e dispensa de PDF. Preserve essas identidades.")
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(guards(allow_exit_waiver=False), params=None)


class Migration(migrations.Migration):
    dependencies = [("inventory", "0014_movement_number_without_pdf")]
    operations = [
        migrations.AddField(
            model_name="movement", name="exit_pdf_waived",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.RunPython(install, remove),
    ]
