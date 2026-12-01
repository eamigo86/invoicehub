"""Billing models."""

import uuid
from datetime import date

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.functions import RandomUUID
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Sum

from core.models import Currency, PostalAddress
from tenancy.models import TenantModel


class Customer(TenantModel, PostalAddress):
    """A person or company that is invoiced by a tenant.

    Its data is copied onto an invoice when the invoice is issued, so editing a customer
    never alters issued invoices.
    """

    name = models.CharField(max_length=200)
    tax_id = models.CharField(max_length=50, blank=True)  # optional EIN
    emails = ArrayField(models.EmailField(), default=list, blank=True)

    def __str__(self) -> str:
        """Return the customer name.

        Returns:
            The display name of the customer.
        """
        return self.name


class TaxRate(TenantModel):
    """A tax percentage the tenant configures, for example a state or local sales tax.

    InvoiceHub only calculates the rates the tenant enters; it knows no tax types.

    Attributes:
        name: Label shown to users, unique within the tenant.
        rate_bp: Rate in basis points, so 8.25 percent is 825.
    """

    name = models.CharField(max_length=100)
    rate_bp = models.PositiveIntegerField(validators=[MaxValueValidator(10000)])

    class Meta:
        """Model options."""

        constraints = [
            models.UniqueConstraint(fields=["tenant", "name"], name="taxrate_tenant_name_uniq")
        ]

    def __str__(self) -> str:
        """Return the tax rate name.

        Returns:
            The display name of the tax rate.
        """
        return self.name


class Product(TenantModel):
    """A catalog entry that prefills invoice lines; a line can also be free-form.

    Attributes:
        name: Label shown to users.
        description: Optional longer text.
        unit_price: Price in cents, in the default currency of the tenant.
        default_taxes: Tax rates a new line of this product starts with.
    """

    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    unit_price = models.BigIntegerField(
        validators=[MinValueValidator(0)],
        help_text="Price in cents, for example 1999 for 19.99.",
    )
    default_taxes = models.ManyToManyField(TaxRate, through="ProductTaxRate", blank=True)

    def __str__(self) -> str:
        """Return the product name.

        Returns:
            The display name of the product.
        """
        return self.name


class ProductTaxRate(TenantModel):
    """Link between a product and one of its default tax rates.

    An explicit through model, because an implicit one would carry no tenant.
    """

    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    tax_rate = models.ForeignKey(TaxRate, on_delete=models.CASCADE)

    class Meta:
        """Model options."""

        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "product", "tax_rate"], name="producttaxrate_tenant_pair_uniq"
            )
        ]


class AuditEvent(TenantModel):
    """One entry of the audit log: who did what to which entity, and when.

    The log is append-only: rows are written by record_event and never updated or deleted by
    the application. The actor references are cleared if the user or token is deleted, while
    actor_kind keeps saying what kind of actor it was.

    Attributes:
        actor_kind: Whether a user, an API token, the system or the AI acted.
        actor_user: The acting user, when actor_kind is user.
        actor_token: The acting API token, when actor_kind is token.
        action: What happened, for example invoice.issued.
        entity: Kind of the entity acted on, for example invoice.
        entity_id: Primary key of that entity.
        before: Relevant state before the action, if any.
        after: Relevant state after the action, if any.
        created_at: When the event was recorded.
    """

    # ponytail: append-only is enforced by having no write path other than record_event;
    # revoking UPDATE and DELETE on the table from the app role is the upgrade path.

    class ActorKind(models.TextChoices):
        """The kinds of actor an event can be attributed to."""

        USER = "user"
        TOKEN = "token"
        SYSTEM = "system"
        AI = "ai", "AI"

    actor_kind = models.CharField(max_length=10, choices=ActorKind)
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    actor_token = models.ForeignKey(
        "tenancy.ApiToken", null=True, on_delete=models.SET_NULL, related_name="+"
    )
    action = models.CharField(max_length=100)
    entity = models.CharField(max_length=50)
    entity_id = models.UUIDField()
    before = models.JSONField(null=True, encoder=DjangoJSONEncoder)
    after = models.JSONField(null=True, encoder=DjangoJSONEncoder)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        """Model options."""

        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        """Describe the event by action and entity.

        Returns:
            A label such as invoice.issued on invoice 1c2d.
        """
        return f"{self.action} on {self.entity} {self.entity_id}"


def invoice_pdf_path(instance: "Invoice", filename: str) -> str:
    """Build the storage path of the PDF of an invoice.

    Args:
        instance: Invoice the PDF belongs to.
        filename: Name of the uploaded file, which is ignored.

    Returns:
        The path tenants/<tenant_id>/invoices/<id>.pdf.
    """
    return f"tenants/{instance.tenant_id}/invoices/{instance.pk}.pdf"


class Invoice(TenantModel):
    """An invoice or credit note, drafted and then issued; issued invoices are immutable.

    Overdue is never stored: it is derived from the due date and the balance. The identifier
    is a UUID, so the audit log can reference it.

    Attributes:
        id: Primary key.
        kind: Whether this is an invoice or a credit note.
        status: Lifecycle state of the document.
        customer: Who is invoiced.
        original: The invoice a credit note corrects; empty for an invoice.
        currency: Currency of every amount on the document.
        series: Numbering series the invoice was numbered from, set when issuing.
        number: Position in the series within the year, set when issuing.
        year: Year of the numbering, set when issuing.
        reference: Display number such as INV-2026-00001, stored when issuing so that a later
            prefix change never alters it.
        issuer: Frozen copy of the issuer details, taken when issuing.
        customer_details: Frozen copy of the customer details, taken when issuing.
        issued_at: Moment the invoice was issued.
        issue_date: Day the invoice was issued, set when issuing.
        due_date: Day payment is due, set when issuing.
        notes: Free text shown on the document.
        pdf: Rendered PDF of the issued document, written once and never regenerated.
        subtotal: Sum of the line nets, in cents.
        tax_total: Sum of every line tax, in cents.
        total: Subtotal plus tax total, in cents.
        created_at: When the draft was created.
        updated_at: When the document last changed.
    """

    class Kind(models.TextChoices):
        """The kinds of document."""

        INVOICE = "invoice"
        CREDIT_NOTE = "credit_note"

    class Status(models.TextChoices):
        """The stored lifecycle states."""

        DRAFT = "draft"
        ISSUED = "issued"
        SENT = "sent"
        PARTIALLY_PAID = "partially_paid"
        PAID = "paid"
        VOIDED = "voided"

    PAYABLE_STATUSES = (Status.ISSUED, Status.SENT, Status.PARTIALLY_PAID)
    """Statuses of an invoice that can still receive a payment."""

    id = models.UUIDField(
        primary_key=True, default=uuid.uuid4, db_default=RandomUUID(), editable=False
    )
    kind = models.CharField(max_length=12, choices=Kind, default=Kind.INVOICE)
    status = models.CharField(max_length=14, choices=Status, default=Status.DRAFT)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT)
    original = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="credit_notes"
    )
    currency = models.CharField(max_length=3, choices=Currency)
    series = models.ForeignKey(
        "InvoiceSeries", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    number = models.PositiveIntegerField(null=True, blank=True)
    year = models.PositiveSmallIntegerField(null=True, blank=True)
    reference = models.CharField(max_length=40, blank=True)
    issuer = models.JSONField(null=True, blank=True, encoder=DjangoJSONEncoder)
    customer_details = models.JSONField(null=True, blank=True, encoder=DjangoJSONEncoder)
    issued_at = models.DateTimeField(null=True, blank=True)
    issue_date = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    pdf = models.FileField(upload_to=invoice_pdf_path, blank=True, max_length=200)
    subtotal = models.BigIntegerField(default=0)
    tax_total = models.BigIntegerField(default=0)
    total = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        """Model options."""

        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "series", "year", "number"], name="invoice_tenant_number_uniq"
            ),
            models.CheckConstraint(
                condition=models.Q(kind="credit_note", original__isnull=False)
                | models.Q(kind="invoice", original__isnull=True),
                name="invoice_original_matches_kind",
            ),
        ]

    def credited_total(self) -> int:
        """Add up the totals of the issued credit notes of this invoice.

        Returns:
            The credited amount in cents.
        """
        issued = self.credit_notes.exclude(status=Invoice.Status.DRAFT)
        total: int = issued.aggregate(total=Sum("total"))["total"] or 0
        return total

    def balance_due(self) -> int:
        """Compute what is still owed: the total minus issued credit notes minus payments.

        Returns:
            The balance in cents, which is zero or less once nothing is owed.
        """
        allocated: int = self.allocations.aggregate(total=Sum("amount"))["total"] or 0
        return self.total - self.credited_total() - allocated

    def is_overdue(self, today: date) -> bool:
        """Tell whether the invoice is overdue; this is derived and never stored.

        Args:
            today: The current day in the timezone of the tenant, which the caller computes.

        Returns:
            True for an invoice that can still be paid, whose due date is before today and
            that still has a balance due.
        """
        return (
            self.kind == Invoice.Kind.INVOICE
            and self.status in self.PAYABLE_STATUSES
            and self.due_date is not None
            and self.due_date < today
            and self.balance_due() > 0
        )

    def __str__(self) -> str:
        """Describe the invoice by customer and status.

        Returns:
            A label such as Acme draft invoice.
        """
        return f"{self.customer} {self.status} {self.kind}"


class InvoiceEmail(TenantModel):
    """A request to email an invoice with its PDF, identified by an idempotency key.

    The request is stored when the send is asked for and the Celery task delivers it, so the
    same key never produces a second request and a delivered one is never sent again.

    Attributes:
        invoice: Invoice to send, protected against deletion.
        idempotency_key: Caller-chosen key, unique within the tenant.
        recipients: Addresses the email goes to.
        sent_at: When the email was delivered, empty until then.
        created_at: When the request was stored.
    """

    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="emails")
    idempotency_key = models.CharField(max_length=100)
    recipients = ArrayField(models.EmailField())
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        """Model options."""

        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "idempotency_key"], name="invoiceemail_tenant_key_uniq"
            )
        ]

    def __str__(self) -> str:
        """Describe the request by invoice and key.

        Returns:
            A label such as email of invoice 1c2d (key abc).
        """
        return f"email of invoice {self.invoice_id} (key {self.idempotency_key})"


class Reminder(TenantModel):
    """A payment reminder for one overdue invoice, a draft until it is sent.

    The email is empty while the reminder is a draft and points to the delivery request once
    it was sent, after which the reminder no longer changes.

    Attributes:
        id: Identifier, a UUID so that the audit log can point to the reminder.
        invoice: Overdue invoice the reminder chases, protected against deletion.
        tone: How firm the message is.
        subject: Subject line of the email.
        body: Text of the email.
        email: Delivery request of the reminder, empty while it is a draft.
        created_at: When the draft was stored.
    """

    class Tone(models.TextChoices):
        """How firm a reminder is."""

        FRIENDLY = "friendly", "Friendly"
        FIRM = "firm", "Firm"
        URGENT = "urgent", "Urgent"

    id = models.UUIDField(
        primary_key=True, default=uuid.uuid4, db_default=RandomUUID(), editable=False
    )
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="reminders")
    tone = models.CharField(max_length=10, choices=Tone)
    subject = models.CharField(max_length=200)
    body = models.TextField()
    email = models.ForeignKey(
        InvoiceEmail,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reminders",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        """Model options."""

        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["tenant", "email"], name="reminder_tenant_email_uniq")
        ]

    def __str__(self) -> str:
        """Describe the reminder by invoice and tone.

        Returns:
            A label such as friendly reminder of invoice 1c2d.
        """
        return f"{self.tone} reminder of invoice {self.invoice_id}"


class InvoiceSeries(TenantModel):
    """The gap-free numbering counter of one kind of document within a tenant.

    Issuing locks the row, hands out next_number and increments it in the same transaction, and
    the counter restarts at 1 when the issue year is later than year.

    Attributes:
        kind: Kind of document the series numbers; a tenant has one series per kind.
        prefix: Text that starts the reference, for example INV- or CN-.
        year: Year the counter currently runs in.
        next_number: Number the next issued document receives.
    """

    kind = models.CharField(max_length=12, choices=Invoice.Kind)
    prefix = models.CharField(max_length=20)
    year = models.PositiveSmallIntegerField()
    next_number = models.PositiveIntegerField(default=1)

    class Meta:
        """Model options."""

        verbose_name_plural = "invoice series"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "kind"], name="invoiceseries_tenant_kind_uniq"
            )
        ]

    def __str__(self) -> str:
        """Describe the series by prefix and kind.

        Returns:
            A label such as INV- (invoice).
        """
        return f"{self.prefix} ({self.kind})"


class InvoiceLine(TenantModel):
    """One priced line of an invoice, with amounts stored in cents.

    Attributes:
        invoice: Invoice the line belongs to.
        position: Order of the line within the invoice.
        product: Catalog entry the line was prefilled from, if any; protected against deletion.
        description: What is being charged.
        quantity: Amount of units, with up to three decimals.
        unit_price: Price of one unit in cents.
        discount_bp: Line discount in basis points.
        net: Amount after discount and before tax, in cents.
        total: Net plus the line taxes, in cents.
    """

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="lines")
    position = models.PositiveSmallIntegerField()
    product = models.ForeignKey(Product, null=True, blank=True, on_delete=models.PROTECT)
    description = models.CharField(max_length=500)
    quantity = models.DecimalField(
        max_digits=12, decimal_places=3, validators=[MinValueValidator(0)]
    )
    unit_price = models.BigIntegerField(validators=[MinValueValidator(0)])
    discount_bp = models.PositiveIntegerField(default=0, validators=[MaxValueValidator(10000)])
    net = models.BigIntegerField(default=0)
    total = models.BigIntegerField(default=0)

    class Meta:
        """Model options."""

        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "invoice", "position"], name="invoiceline_tenant_position_uniq"
            )
        ]

    def __str__(self) -> str:
        """Return the line description.

        Returns:
            The description of the line.
        """
        return self.description


class InvoiceLineTax(TenantModel):
    """A tax applied to a line, with the name and rate copied from the configured tax rate.

    The snapshot keeps the invoice stable when the tax rate is later edited. A rate used by a line
    tax cannot be deleted.

    Attributes:
        line: Line the tax applies to.
        tax_rate: The configured rate it came from, protected against deletion.
        name: Name of the rate when the tax was calculated.
        rate_bp: Rate in basis points when the tax was calculated.
        amount: Tax on the line net, in cents.
    """

    line = models.ForeignKey(InvoiceLine, on_delete=models.CASCADE, related_name="taxes")
    tax_rate = models.ForeignKey(TaxRate, null=True, blank=True, on_delete=models.PROTECT)
    name = models.CharField(max_length=100)
    rate_bp = models.PositiveIntegerField()
    amount = models.BigIntegerField()

    def __str__(self) -> str:
        """Describe the tax by name and rate.

        Returns:
            A label such as Austin 825 bp.
        """
        return f"{self.name} {self.rate_bp} bp"


class Payment(TenantModel):
    """Money received from a customer, kept apart from the invoices it settles.

    A payment is applied to invoices through its allocations; any part not allocated stays open
    for reconciliation. Payments are recorded by the services and never edited.

    Attributes:
        amount: Amount received, in cents.
        currency: Currency of the amount.
        value_date: Day the money counts as received, as a date in the tenant timezone.
        source: Whether it was entered by hand or came from a bank transaction.
        reference: Free text such as a transfer reference or check number.
        created_at: When the payment was recorded.
    """

    class Source(models.TextChoices):
        """Where a payment came from."""

        MANUAL = "manual"
        BANK = "bank"

    amount = models.BigIntegerField(validators=[MinValueValidator(1)])
    currency = models.CharField(max_length=3, choices=Currency)
    value_date = models.DateField()
    source = models.CharField(max_length=10, choices=Source, default=Source.MANUAL)
    reference = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        """Describe the payment by amount and date.

        Returns:
            A label such as 1000 USD on 2026-06-15.
        """
        return f"{self.amount} {self.currency} on {self.value_date}"


class PaymentAllocation(TenantModel):
    """The part of a payment that settles one invoice.

    Attributes:
        payment: Payment the money comes from.
        invoice: Invoice it is applied to, protected against deletion.
        amount: Applied amount, in cents.
    """

    payment = models.ForeignKey(Payment, on_delete=models.CASCADE, related_name="allocations")
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="allocations")
    amount = models.BigIntegerField(validators=[MinValueValidator(1)])

    class Meta:
        """Model options."""

        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "payment", "invoice"], name="paymentallocation_tenant_pair_uniq"
            )
        ]

    def __str__(self) -> str:
        """Describe the allocation by amount and invoice.

        Returns:
            A label such as 600 on invoice 1c2d.
        """
        return f"{self.amount} on invoice {self.invoice_id}"
