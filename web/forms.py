"""Forms of the tenant UI. They parse and validate input; the services decide and persist."""

from django import forms
from django.core.exceptions import ValidationError

from billing.models import Customer

CONTROL = (
    "mt-1 block w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm "
    "text-slate-900 shadow-sm focus-visible:outline-2 focus-visible:outline-offset-1 "
    "focus-visible:outline-indigo-600 aria-[invalid=true]:border-red-500"
)


class CatalogForm(forms.ModelForm):  # type: ignore[type-arg]
    """Base of the customer and product forms.

    Attributes:
        field_aliases: Form field that shows the errors of a model field with another name.
    """

    field_aliases: dict[str, str] = {}

    def __init__(self, *args: object, **kwargs: object) -> None:
        """Style every widget with the shared Tailwind classes.

        Args:
            *args: Positional arguments of ModelForm.
            **kwargs: Keyword arguments of ModelForm.
        """
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        for field in self.fields.values():
            field.widget.attrs["class"] = CONTROL

    def apply_service_errors(self, error: ValidationError) -> None:
        """Show the errors a service raised on the matching fields or on the form.

        Args:
            error: Validation error raised by a service.
        """
        for name, messages in error.message_dict.items():
            name = self.field_aliases.get(name, name)
            for message in messages:
                self.add_error(name if name in self.fields else None, message)


class CustomerForm(CatalogForm):
    """Create or edit a customer."""

    class Meta:
        """Model options."""

        model = Customer
        fields = [
            "name",
            "tax_id",
            "emails",
            "address_line1",
            "address_line2",
            "city",
            "state",
            "postal_code",
            "country",
        ]
