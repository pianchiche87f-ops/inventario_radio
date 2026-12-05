
from django import forms
from .models import Radio, MovimientoKardex


class RadioForm(forms.ModelForm):

    class Meta:
        model = Radio

        fields = [
            "codigo_interno",
            "numero_serie",
            "marca",
            "modelo",
            "estado",
            "ubicacion",
            "responsable",
            "observaciones",
        ]

        widgets = {
            "codigo_interno": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Ej. RAD-001",
            }),
            "numero_serie": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Número de serie del equipo",
            }),
            "marca": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Ej. Motorola",
            }),
            "modelo": forms.TextInput(attrs={
                "class": "form-control",
            }),
            "estado": forms.Select(attrs={
                "class": "form-select",
            }),
            "ubicacion": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Ej. Bodega principal",
            }),
            "responsable": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Nombre del responsable",
            }),
            "observaciones": forms.Textarea(attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "Observaciones adicionales (opcional)",
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields["estado"].choices = [
            (Radio.Estado.DISPONIBLE, "Disponible"),
            (Radio.Estado.ASIGNADO, "Asignado"),
            (Radio.Estado.BAJA, "Dado de baja"),
        ]


class ConstatacionForm(forms.Form):

    ubicacion = forms.CharField(
        label="Ubicación actual",
        max_length=150,
        widget=forms.TextInput(attrs={
            "class": "form-control",
            "placeholder": "Ej. BIMJAM",
        }),
    )

    responsable = forms.CharField(
        label="Responsable del equipo",
        max_length=150,
        widget=forms.TextInput(attrs={
            "class": "form-control",
            "placeholder": "Nombre del responsable",
        }),
    )

    condicion_fisica = forms.ChoiceField(
        label="Condición física del equipo",
        choices=[
            ("", "Seleccione la condición física"),
        ] + list(MovimientoKardex.CondicionFisica.choices),
        widget=forms.Select(attrs={
            "class": "form-select",
        }),
    )

    descripcion = forms.CharField(
        label="Observaciones de la constatación",
        required=False,
        widget=forms.Textarea(attrs={
            "class": "form-control",
            "rows": 3,
            "placeholder": "Describe las condiciones encontradas",
        }),
    )
