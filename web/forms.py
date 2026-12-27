from django import forms

from inventory.models import Location, Sector

from .catalog_forms import SectorSelect


class StockFilterForm(forms.Form):
    q = forms.CharField(required=False, max_length=200, label="Designação ou código")
    location = forms.ModelChoiceField(
        required=False,
        queryset=Location.objects.filter(active=True).order_by("name"),
        empty_label="Todas as localizações",
        label="Localização",
    )
    sector = forms.ModelChoiceField(
        required=False,
        queryset=Sector.objects.filter(active=True).select_related("location").order_by("location__name", "name"),
        empty_label="Todos os setores",
        label="Setor",
    )

    def clean(self):
        data = super().clean()
        location, sector = data.get("location"), data.get("sector")
        if location and sector and sector.location_id != location.pk:
            self.add_error("sector", "O setor não pertence à localização escolhida.")
        return data


class StockListForm(StockFilterForm):
    q = forms.CharField(required=False, max_length=200, label="Designação, ano ou código")
    state = forms.ChoiceField(required=False, label="Estado da referência")
    availability = forms.ChoiceField(
        required=False,
        label="Estado do stock",
        choices=[("", "Todos"), ("with", "Com stock"), ("without", "Sem stock"), ("low", "Stock baixo")],
    )
    sort = forms.ChoiceField(
        required=False,
        label="Ordenação",
        choices=[("", "A–Z"), ("location", "Localização e setor"), ("quantity", "Mais garrafas primeiro")],
    )

    def __init__(self, *args, include_inactive, **kwargs):
        kwargs.setdefault("label_suffix", "")
        super().__init__(*args, **kwargs)
        states = [("active", "Ativas")]
        sectors = self.fields["sector"].queryset
        if include_inactive:
            states += [("inactive", "Inativas"), ("all", "Ativas e inativas")]
            self.fields["location"].queryset = Location.objects.order_by("name")
            sectors = Sector.objects.select_related("location").order_by("location__name", "name")
        self.fields["sector"].widget = SectorSelect()
        self.fields["sector"].queryset = sectors
        self.fields["state"].choices = states


class HistoryFilterForm(forms.Form):
    q = forms.CharField(required=False, max_length=200, label="Referência, pessoa, documento ou etiqueta original")
    start = forms.DateField(required=False, label="De", widget=forms.DateInput(attrs={"type": "date"}))
    end = forms.DateField(required=False, label="Até", widget=forms.DateInput(attrs={"type": "date"}))

    def clean(self):
        data = super().clean()
        if data.get("start") and data.get("end") and data["start"] > data["end"]:
            self.add_error("end", "A data final deve ser igual ou posterior à inicial.")
        return data
