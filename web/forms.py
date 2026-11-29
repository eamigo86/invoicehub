"""Forms of the tenant UI. They parse and validate input; the services decide and persist."""

from decimal import Decimal
from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import QuerySet

from billing.models import Customer, Invoice, Product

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


class ProductForm(CatalogForm):
    """Create or edit a product, asking for the price in decimal units.

    The price is parsed with Decimal and stored as integer cents, so no float is involved.

    Attributes:
        price: Unit price in the default currency of the tenant, with at most two decimals.
    """

    field_aliases = {"unit_price": "price"}

    price = forms.DecimalField(
        min_value=Decimal(0),
        max_digits=14,
        decimal_places=2,
        help_text="In the default currency of the company, for example 19.99.",
    )

    class Meta:
        """Model options."""

        model = Product
        fields = ["name", "description"]

    field_order = ["name", "description", "price"]

    def __init__(self, *args: object, **kwargs: object) -> None:
        """Prefill the price from the cents of the product being edited.

        Args:
            *args: Positional arguments of ModelForm.
            **kwargs: Keyword arguments of ModelForm.
        """
        super().__init__(*args, **kwargs)
        if self.instance.unit_price is not None:
            self.initial["price"] = Decimal(self.instance.unit_price).scaleb(-2)

    def clean(self) -> dict[str, Any]:
        """Convert the validated price into the cents of the instance.

        Returns:
            The cleaned data.
        """
        super().clean()
        data = self.cleaned_data
        price = data.get("price")
        if price is not None:
            self.instance.unit_price = int(price.scaleb(2))
        return data


class InvoiceFilterForm(forms.Form):
    """Filters of the invoice list; every field is optional and they combine with AND.

    The customer choices come from the customers the member may read, so the id of a customer
    of another tenant is an invalid choice and never reaches the query.
    """

    status = forms.ChoiceField(choices=Invoice.Status.choices, required=False)
    kind = forms.ChoiceField(choices=Invoice.Kind.choices, required=False)
    customer: "forms.ModelChoiceField[Customer]" = forms.ModelChoiceField(
        queryset=None, required=False
    )
    issued_from = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    issued_to = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    due_from = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    due_to = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))

    def __init__(self, data: Any, customers: QuerySet[Customer]) -> None:
        """Bind the query string and limit the customer choices.

        Args:
            data: Query string of the request.
            customers: Customers the member may read.
        """
        super().__init__(data)
        self.fields["customer"].queryset = customers  # type: ignore[attr-defined]
        for field in self.fields.values():
            field.widget.attrs["class"] = CONTROL

    def narrow(self, rows: QuerySet[Invoice]) -> QuerySet[Invoice]:
        """Keep the invoices that match the filters that were filled in.

        Args:
            rows: Invoices to narrow, which the form must have validated.

        Returns:
            The narrowed queryset.
        """
        lookups = {
            "status": "status",
            "kind": "kind",
            "customer": "customer",
            "issued_from": "issue_date__gte",
            "issued_to": "issue_date__lte",
            "due_from": "due_date__gte",
            "due_to": "due_date__lte",
        }
        wanted = {
            lookup: self.cleaned_data[name]
            for name, lookup in lookups.items()
            if self.cleaned_data[name]
        }
        return rows.filter(**wanted)
