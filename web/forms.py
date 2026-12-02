"""Forms of the tenant UI. They parse and validate input; the services decide and persist."""

import re
import zoneinfo
from datetime import date
from decimal import Decimal
from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import QuerySet
from django.forms.utils import ErrorDict
from django.http import QueryDict
from django.urls import reverse

from billing.models import Customer, Invoice, InvoiceLine, InvoiceSeries, Product, TaxRate
from billing.pdf import format_basis_points
from billing.services import ISSUER_FIELDS, DraftLine
from core.models import Currency
from reconciliation import services as reconciliation_services
from reconciliation.models import BankAccount
from tenancy.models import Tenant
from tenancy.permissions import TOKEN_SCOPES
from web.templatetags.money import money

MAX_DESCRIPTION = 500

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


class BankAccountForm(CatalogForm):
    """Create or edit a bank account and the CSV layout of its statements."""

    class Meta:
        """Model options."""

        model = BankAccount
        fields = [
            "name",
            "account_identifier",
            "currency",
            "date_column",
            "amount_column",
            "description_column",
            "payer_column",
            "date_format",
        ]

    def clean_name(self) -> str:
        """Refuse a name already used by another account of the tenant.

        The tenant is not a form field, so the model does not check this on its own.

        Returns:
            The cleaned name.

        Raises:
            ValidationError: When the name is taken.
        """
        name: str = self.cleaned_data["name"]
        if BankAccount.objects.exclude(pk=self.instance.pk).filter(name=name).exists():
            raise ValidationError("A bank account with this name already exists.")
        return name


class IssuerForm(CatalogForm):
    """Edit the issuer details that every invoice copies from the company.

    The name of the company is not a field, so a posted name never changes it.

    Attributes:
        timezone: Timezone that decides the calendar day of the issue date.
    """

    timezone = forms.ChoiceField(
        choices=[(name, name) for name in sorted(zoneinfo.available_timezones())]
    )

    class Meta:
        """Model options."""

        model = Tenant
        fields = ISSUER_FIELDS


class TaxRateForm(CatalogForm):
    """Create or edit a tax rate, asking for the rate in percent.

    The rate is parsed with Decimal and stored as basis points, so no float is involved.

    Attributes:
        rate: Percentage with at most two decimals, for example 8.25.
    """

    field_aliases = {"rate_bp": "rate"}

    rate = forms.DecimalField(
        min_value=Decimal(0),
        max_value=Decimal(100),
        max_digits=5,
        decimal_places=2,
        help_text="In percent, for example 8.25.",
    )

    class Meta:
        """Model options."""

        model = TaxRate
        fields = ["name"]

    field_order = ["name", "rate"]

    def __init__(self, *args: object, **kwargs: object) -> None:
        """Prefill the rate from the basis points of the tax rate being edited.

        Args:
            *args: Positional arguments of ModelForm.
            **kwargs: Keyword arguments of ModelForm.
        """
        super().__init__(*args, **kwargs)
        if self.instance.rate_bp is not None:
            self.initial["rate"] = Decimal(self.instance.rate_bp).scaleb(-2)

    def clean_name(self) -> str:
        """Refuse a name already used by another tax rate of the tenant.

        The tenant is not a form field, so the model does not check this on its own.

        Returns:
            The cleaned name.

        Raises:
            ValidationError: When the name is taken.
        """
        name: str = self.cleaned_data["name"]
        if TaxRate.objects.exclude(pk=self.instance.pk).filter(name=name).exists():
            raise ValidationError("A tax rate with this name already exists.")
        return name

    def clean(self) -> dict[str, Any]:
        """Convert the validated percentage into the basis points of the instance.

        Returns:
            The cleaned data.
        """
        super().clean()
        data = self.cleaned_data
        rate = data.get("rate")
        if rate is not None:
            self.instance.rate_bp = int(rate.scaleb(2))
        return data


class SeriesForm(CatalogForm):
    """Create an invoice series, or change the prefix of an existing one.

    The kind of a series that exists is shown but fixed. The year and the counter are no
    fields, because the service owns them.
    """

    class Meta:
        """Model options."""

        model = InvoiceSeries
        fields = ["kind", "prefix"]

    def __init__(self, *args: object, **kwargs: object) -> None:
        """Fix the kind once the series exists.

        Args:
            *args: Positional arguments of ModelForm.
            **kwargs: Keyword arguments of ModelForm.
        """
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["kind"].disabled = True

    def clean_kind(self) -> str:
        """Refuse a kind for which the tenant already has a series.

        Returns:
            The cleaned kind.

        Raises:
            ValidationError: When the tenant already has a series of that kind.
        """
        kind: str = self.cleaned_data["kind"]
        if InvoiceSeries.objects.exclude(pk=self.instance.pk).filter(kind=kind).exists():
            raise ValidationError("A series of this kind already exists.")
        return kind


class TokenForm(forms.Form):
    """Ask for the name and scopes of a new API token, and nothing else.

    There is deliberately no field for development tokens or for a chosen token value.

    Attributes:
        name: Label of the token.
        scopes: Scopes to grant, chosen from the token scopes.
    """

    name = forms.CharField(max_length=200, widget=forms.TextInput(attrs={"class": CONTROL}))
    scopes = forms.MultipleChoiceField(
        choices=[(scope.value, scope.value) for scope in sorted(TOKEN_SCOPES)],
        widget=forms.CheckboxSelectMultiple,
    )


class StatementUploadForm(forms.Form):
    """The file of one statement upload, checked for size before any of it is read.

    Attributes:
        file: The uploaded CSV. Django refuses a missing or empty file.
    """

    file = forms.FileField()

    def clean_file(self) -> Any:
        """Refuse a file over the size limit of the service.

        Returns:
            The uploaded file.

        Raises:
            ValidationError: When the file is larger than the statement size limit.
        """
        file = self.cleaned_data["file"]
        limit = reconciliation_services.MAX_STATEMENT_BYTES
        if file.size is not None and file.size > limit:
            raise ValidationError(f"The file is too large: the limit is {limit} bytes.")
        return file


class InvoiceFilterForm(forms.Form):
    """Filters of the invoice list; every field is optional and they combine with AND.

    The customer choices come from the customers the member may read, so the id of a customer
    of another tenant is an invalid choice and never reaches the query.
    """

    status = forms.ChoiceField(
        choices=[("", "All statuses"), *Invoice.Status.choices], required=False
    )
    kind = forms.ChoiceField(choices=[("", "All kinds"), *Invoice.Kind.choices], required=False)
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


class DraftForm(forms.Form):
    """The header of a draft invoice: who is invoiced, in which currency, and until when.

    The customer choices come from the customers the member may read, so the id of a customer
    of another tenant is an invalid choice. The issue date is not edited: the services set it
    when the invoice is issued.
    """

    customer: "forms.ModelChoiceField[Customer]" = forms.ModelChoiceField(queryset=None)
    currency = forms.ChoiceField(
        choices=[("", "Company default"), *Currency.choices], required=False
    )
    due_date = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))

    def __init__(
        self,
        data: Any,
        customers: QuerySet[Customer],
        initial: dict[str, Any] | None = None,
    ) -> None:
        """Bind the posted data and limit the customer choices.

        Args:
            data: Posted data, or None for an unbound form.
            customers: Customers the member may read.
            initial: Values to show when the form is not bound.
        """
        super().__init__(data, initial=initial)
        self.fields["customer"].queryset = customers  # type: ignore[attr-defined]
        for field in self.fields.values():
            field.widget.attrs["class"] = CONTROL


class LineForm(forms.Form):
    """One row of the lines table: description, quantity, price, discount and taxes.

    The price is typed in decimal units and the discount as a percentage; both are parsed with
    Decimal and stored as integer cents and basis points, so no float is involved. The product
    and tax rate choices come from the rows the member may read.

    Attributes:
        index: Number that identifies the row in the posted data.
    """

    description = forms.CharField(max_length=MAX_DESCRIPTION)
    product: "forms.ModelChoiceField[Product]" = forms.ModelChoiceField(
        queryset=None, required=False
    )
    quantity = forms.DecimalField(
        min_value=Decimal(0), max_digits=12, decimal_places=3, initial=Decimal(1)
    )
    price = forms.DecimalField(min_value=Decimal(0), max_digits=14, decimal_places=2)
    discount = forms.DecimalField(
        min_value=Decimal(0),
        max_value=Decimal(100),
        max_digits=5,
        decimal_places=2,
        required=False,
        label="Discount %",
    )
    tax_rates: "forms.ModelMultipleChoiceField[TaxRate]" = forms.ModelMultipleChoiceField(
        queryset=None, required=False, widget=forms.CheckboxSelectMultiple
    )

    def __init__(
        self,
        data: Any,
        index: int,
        products: QuerySet[Product],
        rates: QuerySet[TaxRate],
        initial: dict[str, Any] | None = None,
    ) -> None:
        """Bind the posted data of the row and limit the choices.

        Args:
            data: Posted data, or None for an unbound row.
            index: Number of the row in the posted data.
            products: Products the member may read.
            rates: Tax rates the member may read.
            initial: Values to show when the row is not bound.
        """
        super().__init__(data, prefix=f"line-{index}", initial=initial)
        self.index = index
        self.fields["product"].queryset = products  # type: ignore[attr-defined]
        rate_field: Any = self.fields["tax_rates"]
        rate_field.queryset = rates
        rate_field.label_from_instance = lambda rate: (
            f"{rate.name} ({format_basis_points(rate.rate_bp)})"
        )
        for name, field in self.fields.items():
            if name != "tax_rates":
                field.widget.attrs["class"] = CONTROL
        self.fields["description"].widget.attrs.update(
            {
                "hx-post": reverse("web:invoice_line_suggest", args=[index]),
                "hx-trigger": "input changed delay:800ms",
                "hx-target": f"#line-{index}-suggestion",
                "hx-swap": "innerHTML",
                "hx-sync": "this:replace",
            }
        )

    def draft_line(self) -> DraftLine:
        """Convert the validated row into the line the billing services save.

        Returns:
            The line, with the price in cents and the discount in basis points.
        """
        data = self.cleaned_data
        return DraftLine(
            description=data["description"],
            quantity=data["quantity"],
            unit_price=int(data["price"].scaleb(2)),
            discount_bp=int((data["discount"] or Decimal(0)).scaleb(2)),
            tax_rates=tuple(data["tax_rates"]),
            product=data["product"],
        )


def row_indexes(data: QueryDict) -> list[int]:
    """Read the numbers of the rows the page posted, in order.

    Args:
        data: Posted data.

    Returns:
        The distinct row numbers; markers that are not numbers are ignored.
    """
    marks = [mark for mark in data.getlist("row") if mark.isdecimal()]
    return list(dict.fromkeys(int(mark) for mark in marks))


def bound_lines(
    data: QueryDict, products: QuerySet[Product], rates: QuerySet[TaxRate]
) -> list[LineForm]:
    """Bind one form to each row that was posted.

    Args:
        data: Posted data.
        products: Products the member may read.
        rates: Tax rates the member may read.

    Returns:
        The row forms, in the posted order.
    """
    return [LineForm(data, index, products, rates) for index in row_indexes(data)]


def stored_lines(
    lines: QuerySet[InvoiceLine], products: QuerySet[Product], rates: QuerySet[TaxRate]
) -> list[LineForm]:
    """Build the row forms that show the lines of a stored draft.

    The forms are bound to the stored values, so they validate and calculate like posted rows.

    Args:
        lines: Stored lines of the draft.
        products: Products the member may read.
        rates: Tax rates the member may read.

    Returns:
        One form per line, numbered from zero.
    """
    shown = []
    for index, line in enumerate(lines.order_by("position")):
        data = QueryDict(mutable=True)
        prefix = f"line-{index}-"
        data[f"{prefix}description"] = line.description
        data[f"{prefix}product"] = str(line.product_id or "")
        data[f"{prefix}quantity"] = f"{line.quantity.normalize():f}"
        data[f"{prefix}price"] = str(Decimal(line.unit_price).scaleb(-2))
        data[f"{prefix}discount"] = str(Decimal(line.discount_bp).scaleb(-2))
        data.setlist(
            f"{prefix}tax_rates",
            [str(tax.tax_rate_id) for tax in line.taxes.all() if tax.tax_rate_id],
        )
        shown.append(LineForm(data, index, products, rates))
    return shown


def apply_suggestion(
    data: QueryDict, value: str, products: QuerySet[Product], rates: QuerySet[TaxRate]
) -> QueryDict:
    """Copy the posted data with a suggested product and tax rates set on one row.

    Only products and rates in the given querysets are used, so ids of another tenant select
    nothing. A malformed value, or a row the page did not post, changes nothing.

    Args:
        data: Posted data.
        value: Value of the Apply button, written as row index, product id and rate ids joined
            by commas, separated by colons.
        products: Products the member may read.
        rates: Tax rates the member may read.

    Returns:
        A mutable copy of the data with the suggestion applied.
    """
    copy = data.copy()
    parts = value.split(":")
    if len(parts) != 3:
        return copy
    row, product, rate_ids = parts
    ids = [pk for pk in rate_ids.split(",") if pk]
    if not all(part.isdecimal() for part in [row, *([product] if product else []), *ids]):
        return copy
    if int(row) not in row_indexes(data):
        return copy
    prefix = f"line-{row}-"
    if product and products.filter(pk=int(product)).exists():
        copy[f"{prefix}product"] = product
    known = {
        str(pk) for pk in rates.filter(pk__in=[int(pk) for pk in ids]).values_list("pk", flat=True)
    }
    wanted = [pk for pk in ids if pk in known]
    if wanted:
        copy.setlist(f"{prefix}tax_rates", wanted)
    return copy


def silence(*checked: forms.Form) -> None:
    """Validate bound forms and drop their errors, for a response that is not a save.

    Adding or removing a row re-renders what was typed; half-filled rows must not complain yet.

    Args:
        *checked: Bound forms to quiet.
    """
    for form in checked:
        form.full_clean()
        form._errors = ErrorDict()  # type: ignore[attr-defined]


class RecipientsForm(forms.Form):
    """Ask for the addresses an email goes to, typed as one text."""

    recipients = forms.CharField(label="Recipients")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Style the recipients field like the other controls.

        Args:
            *args: Positional arguments of Form.
            **kwargs: Keyword arguments of Form.
        """
        super().__init__(*args, **kwargs)
        self.fields["recipients"].widget.attrs["class"] = CONTROL

    def clean_recipients(self) -> list[str]:
        """Split the typed text into distinct, valid addresses.

        Returns:
            The addresses in the order they were typed, each once.

        Raises:
            ValidationError: When no address was typed or an address is not valid.
        """
        typed = re.split(r"[\s,;]+", self.cleaned_data["recipients"])
        addresses = list(dict.fromkeys(address for address in typed if address))
        if not addresses:
            raise ValidationError("Enter at least one email address.")
        for address in addresses:
            try:
                validate_email(address)
            except ValidationError:
                raise ValidationError(f"{address} is not a valid email address.") from None
        return addresses


class SendForm(RecipientsForm):
    """Ask for the addresses an invoice is emailed to, with the key that makes a send happen once.

    The key is rendered fresh with every page, so a double submit repeats it and the service
    sends once.
    """

    key = forms.CharField(max_length=100)


class ReminderForm(RecipientsForm):
    """Review the text of a payment reminder and the addresses it is sent to."""

    subject = forms.CharField(max_length=200, widget=forms.TextInput(attrs={"class": CONTROL}))
    body = forms.CharField(
        max_length=5000, widget=forms.Textarea(attrs={"rows": 12, "class": CONTROL})
    )


class PaymentForm(forms.Form):
    """Record a payment of one invoice, asking for the amount in decimal units.

    The amount is parsed with Decimal and stored as integer cents, so no float is involved. It
    may not exceed the balance due, which the page showed when it was rendered.

    Attributes:
        cents: Validated amount in cents, set once the form is valid.
    """

    amount = forms.DecimalField(min_value=Decimal("0.01"), max_digits=14, decimal_places=2)
    value_date = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    reference = forms.CharField(max_length=200, required=False)

    def __init__(self, data: Any, balance: int, currency: str, today: date) -> None:
        """Bind the posted data, or prefill the balance due and today.

        Args:
            data: Posted data, or None for an unbound form.
            balance: Balance due of the invoice, in cents.
            currency: Currency code of the invoice, for the message about the balance.
            today: Today in the timezone of the tenant, the default value date.
        """
        super().__init__(data, initial={"amount": Decimal(balance).scaleb(-2), "value_date": today})
        self.cents = 0
        self.balance = balance
        self.currency = currency
        for field in self.fields.values():
            field.widget.attrs["class"] = CONTROL

    def clean_amount(self) -> Decimal:
        """Refuse an amount above the balance due and remember it in cents.

        Returns:
            The amount.

        Raises:
            ValidationError: When the amount exceeds the balance due.
        """
        amount: Decimal = self.cleaned_data["amount"]
        cents = int(amount.scaleb(2))
        if cents > self.balance:
            units, rest = divmod(self.balance, 100)
            raise ValidationError(
                f"At most the balance due of {units:,}.{rest:02d} {self.currency}."
            )
        self.cents = cents
        return amount


class ReassignForm(forms.Form):
    """The invoices that the bank transactions of a pending proposal should pay instead.

    The choices are the invoices of the active tenant that can still be paid and have a balance
    due, the same ones the admin offers; the id of an invoice of another tenant, or of one that
    is not payable, is an invalid choice and never reaches the service.

    Attributes:
        invoices: One or more open invoices.
    """

    invoices = forms.ModelMultipleChoiceField(
        queryset=Invoice._base_manager.none(), widget=forms.CheckboxSelectMultiple
    )

    def __init__(self, data: Any, invoices: QuerySet[Invoice]) -> None:
        """Bind the posted data and limit the choices to open invoices.

        Args:
            data: Posted data, or None for the empty form.
            invoices: Invoices the member may read.
        """
        super().__init__(data)
        # ponytail: one balance query per invoice, like the admin form. Annotate the balance
        # when tenants have thousands of open invoices.
        due = {
            row.pk: left
            for row in invoices.filter(
                kind=Invoice.Kind.INVOICE, status__in=Invoice.PAYABLE_STATUSES
            )
            if (left := row.balance_due()) > 0
        }
        field: Any = self.fields["invoices"]
        field.queryset = (
            invoices.filter(pk__in=due).select_related("customer").order_by("reference")
        )
        field.label_from_instance = lambda row: (
            f"{row.reference} - {row.customer} - {money(due[row.pk], row.currency)} due"
        )


class AiDraftForm(forms.Form):
    """The free text the assistant turns into a draft invoice."""

    text = forms.CharField(
        label="Describe the invoice",
        max_length=4000,
        widget=forms.Textarea(
            attrs={
                "rows": 5,
                "class": CONTROL,
                "placeholder": "Bill Acme for March: 3 licenses at $49 and the setup, $300",
            }
        ),
    )


class AiAskForm(forms.Form):
    """A question about the business for the assistant to answer from the data."""

    question = forms.CharField(
        label="Ask about your business",
        max_length=1000,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "class": CONTROL,
                "placeholder": "How much did I bill Acme this quarter?",
            }
        ),
    )


class AiConfirmForm(forms.Form):
    """The customer an AI draft is invoiced to.

    The choices come from the customers the member may read, so the id of a customer of
    another tenant is an invalid choice.
    """

    customer: "forms.ModelChoiceField[Customer]" = forms.ModelChoiceField(
        queryset=None, empty_label="Pick a customer"
    )

    def __init__(
        self,
        data: Any,
        customers: QuerySet[Customer],
        initial: dict[str, Any] | None = None,
    ) -> None:
        """Bind the posted data and limit the customer choices.

        Args:
            data: Posted data, or None for an unbound form.
            customers: Customers the member may read.
            initial: Values to show when the form is not bound.
        """
        super().__init__(data, initial=initial)
        self.fields["customer"].queryset = customers  # type: ignore[attr-defined]
        self.fields["customer"].widget.attrs["class"] = CONTROL
