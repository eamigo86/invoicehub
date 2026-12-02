"""Registry of tenant models and one row factory for each.

Adding a tenant model without a factory here fails the meta-test, which is how every new model
gets its isolation cases: the parametrized suite runs against whatever this registry holds.
"""

import datetime
import importlib
import importlib.util
import inspect
import pkgutil
import uuid
from collections.abc import Callable, Sequence
from typing import Any

from celery import Celery
from django.apps import apps
from django.apps.registry import Apps
from django.core.files.base import ContentFile
from django.db import models
from django.urls import URLPattern, URLResolver
from graphql import GraphQLSchema

from assistant.models import LLMCall
from billing.models import (
    AuditEvent,
    Customer,
    Invoice,
    InvoiceEmail,
    InvoiceLine,
    InvoiceLineTax,
    InvoiceSeries,
    Payment,
    PaymentAllocation,
    Product,
    ProductTaxRate,
    Reminder,
    TaxRate,
)
from core.models import Currency
from reconciliation.models import (
    BankAccount,
    BankStatementImport,
    BankTransaction,
    MatchProposal,
    MatchProposalInvoice,
    MatchProposalTransaction,
    ReconciliationRun,
)
from tenancy.models import ApiToken, Membership, Tenant, TenantModel


def make_customer() -> TenantModel:
    """Create one customer for the active tenant.

    Returns:
        The saved customer.
    """
    customer: TenantModel = Customer.objects.create(name=f"customer-{uuid.uuid4().hex[:8]}")
    return customer


def make_tax_rate() -> TenantModel:
    """Create one tax rate for the active tenant.

    Returns:
        The saved tax rate.
    """
    tax_rate: TenantModel = TaxRate.objects.create(name=f"rate-{uuid.uuid4().hex[:8]}", rate_bp=825)
    return tax_rate


def make_product() -> TenantModel:
    """Create one product for the active tenant.

    Returns:
        The saved product.
    """
    product: TenantModel = Product.objects.create(
        name=f"product-{uuid.uuid4().hex[:8]}", unit_price=100
    )
    return product


def make_product_tax_rate() -> TenantModel:
    """Create one product with one tax rate, linked, for the active tenant.

    Returns:
        The saved link.
    """
    link: TenantModel = ProductTaxRate.objects.create(
        product=make_product(), tax_rate=make_tax_rate()
    )
    return link


def make_audit_event() -> TenantModel:
    """Create one audit event for the active tenant, written by the system.

    Returns:
        The saved event.
    """
    event: TenantModel = AuditEvent.objects.create(
        actor_kind=AuditEvent.ActorKind.SYSTEM,
        action=f"action-{uuid.uuid4().hex[:8]}",
        entity="invoice",
        entity_id=uuid.uuid4(),
    )
    return event


def make_llm_call() -> TenantModel:
    """Create one model call record for the active tenant.

    Returns:
        The saved record.
    """
    call: TenantModel = LLMCall.objects.create(
        model=f"model-{uuid.uuid4().hex[:8]}", latency_ms=100, outcome=LLMCall.Outcome.OK
    )
    return call


def make_invoice() -> TenantModel:
    """Create one draft invoice with a new customer for the active tenant.

    Returns:
        The saved invoice.
    """
    invoice: TenantModel = Invoice.objects.create(customer=make_customer(), currency=Currency.USD)
    return invoice


def make_invoice_line() -> TenantModel:
    """Create one invoice line on a new draft invoice for the active tenant.

    Returns:
        The saved line.
    """
    line: TenantModel = InvoiceLine.objects.create(
        invoice=make_invoice(),
        position=1,
        description=f"line-{uuid.uuid4().hex[:8]}",
        quantity=1,
        unit_price=100,
    )
    return line


def make_invoice_line_tax() -> TenantModel:
    """Create one line tax on a new invoice line for the active tenant.

    Returns:
        The saved line tax.
    """
    tax: TenantModel = InvoiceLineTax.objects.create(
        line=make_invoice_line(), name=f"tax-{uuid.uuid4().hex[:8]}", rate_bp=825, amount=8
    )
    return tax


def make_invoice_email() -> TenantModel:
    """Create one email request on a new invoice for the active tenant.

    Returns:
        The saved request.
    """
    email: TenantModel = InvoiceEmail.objects.create(
        invoice=make_invoice(),
        idempotency_key=f"key-{uuid.uuid4().hex}",
        recipients=["ap@example.com"],
    )
    return email


def make_reminder() -> TenantModel:
    """Create one draft reminder on a new invoice for the active tenant.

    Returns:
        The saved reminder.
    """
    reminder: TenantModel = Reminder.objects.create(
        invoice=make_invoice(),
        tone=Reminder.Tone.FRIENDLY,
        subject=f"subject-{uuid.uuid4().hex[:8]}",
        body="Please pay.",
    )
    return reminder


def make_invoice_series() -> TenantModel:
    """Create the invoice series of the active tenant.

    Returns:
        The saved series.
    """
    series: TenantModel = InvoiceSeries.objects.create(
        kind=Invoice.Kind.INVOICE, prefix=f"P{uuid.uuid4().hex[:8]}-", year=2026
    )
    return series


def make_payment() -> TenantModel:
    """Create one manual payment for the active tenant.

    Returns:
        The saved payment.
    """
    payment: TenantModel = Payment.objects.create(
        amount=100,
        currency=Currency.USD,
        value_date=datetime.date(2026, 6, 15),
        reference=f"ref-{uuid.uuid4().hex[:8]}",
    )
    return payment


def make_payment_allocation() -> TenantModel:
    """Create one allocation of a new payment to a new invoice for the active tenant.

    Returns:
        The saved allocation.
    """
    allocation: TenantModel = PaymentAllocation.objects.create(
        payment=make_payment(), invoice=make_invoice(), amount=50
    )
    return allocation


def make_bank_account() -> TenantModel:
    """Create one bank account for the active tenant.

    Returns:
        The saved account.
    """
    account: TenantModel = BankAccount.objects.create(
        name=f"bank-{uuid.uuid4().hex[:8]}",
        account_identifier="1234",
        date_column="Date",
        amount_column="Amount",
        description_column="Memo",
    )
    return account


def make_bank_statement_import() -> TenantModel:
    """Create one statement import of a new bank account for the active tenant.

    Returns:
        The saved import.
    """
    account = make_bank_account()
    statement: TenantModel = BankStatementImport.objects.create(
        bank_account=account,
        file=ContentFile(b"Date,Amount,Memo\n", name="statement.csv"),
        file_sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        mapping={},
    )
    return statement


def make_bank_transaction() -> TenantModel:
    """Create one transaction of a new statement import for the active tenant.

    Returns:
        The saved transaction.
    """
    account = make_bank_account()
    statement = BankStatementImport.objects.create(
        bank_account=account,
        file=ContentFile(b"Date,Amount,Memo\n", name="statement.csv"),
        file_sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        mapping={},
    )
    transaction: TenantModel = BankTransaction.objects.create(
        bank_account=account,
        statement_import=statement,
        value_date=datetime.date(2026, 6, 15),
        amount=-1250,
        description="Coffee",
        dedupe_hash=uuid.uuid4().hex + uuid.uuid4().hex,
    )
    return transaction


def make_reconciliation_run() -> TenantModel:
    """Create one reconciliation run for the active tenant.

    Returns:
        The saved run.
    """
    run: TenantModel = ReconciliationRun.objects.create(
        config={},
        status=ReconciliationRun.Status.COMPLETED,
        engine_version=f"engine-{uuid.uuid4().hex[:8]}",
    )
    return run


def make_match_proposal() -> TenantModel:
    """Create one proposal of a new run for the active tenant.

    Returns:
        The saved proposal.
    """
    proposal: TenantModel = MatchProposal.objects.create(
        run=ReconciliationRun.objects.create(config={}),
        kind=MatchProposal.Kind.ONE_TO_ONE,
        engine_status=MatchProposal.EngineStatus.AUTO,
        # Unique and shown by the admin list, which is how the admin suite tells rows apart.
        score=(uuid.uuid4().int % 800_000 + 100_000) / 1_000_000,
        breakdown={},
        residual=0,
    )
    return proposal


def make_match_proposal_transaction() -> TenantModel:
    """Create one link between a new proposal and a new transaction for the active tenant.

    Returns:
        The saved link.
    """
    link: TenantModel = MatchProposalTransaction.objects.create(
        proposal=make_match_proposal(), transaction=make_bank_transaction()
    )
    return link


def make_match_proposal_invoice() -> TenantModel:
    """Create one link between a new proposal and a new invoice for the active tenant.

    Returns:
        The saved link.
    """
    link: TenantModel = MatchProposalInvoice.objects.create(
        proposal=make_match_proposal(), invoice=make_invoice()
    )
    return link


FACTORIES: dict[type[TenantModel], Callable[[], TenantModel]] = {
    Customer: make_customer,
    TaxRate: make_tax_rate,
    Product: make_product,
    ProductTaxRate: make_product_tax_rate,
    AuditEvent: make_audit_event,
    LLMCall: make_llm_call,
    Invoice: make_invoice,
    InvoiceEmail: make_invoice_email,
    Reminder: make_reminder,
    InvoiceLine: make_invoice_line,
    InvoiceLineTax: make_invoice_line_tax,
    InvoiceSeries: make_invoice_series,
    Payment: make_payment,
    PaymentAllocation: make_payment_allocation,
    BankAccount: make_bank_account,
    BankStatementImport: make_bank_statement_import,
    BankTransaction: make_bank_transaction,
    ReconciliationRun: make_reconciliation_run,
    MatchProposal: make_match_proposal,
    MatchProposalTransaction: make_match_proposal_transaction,
    MatchProposalInvoice: make_match_proposal_invoice,
}

ADMIN_MARKER_FIELDS: dict[type[TenantModel], str] = {
    Customer: "name",
    TaxRate: "name",
    Product: "name",
    AuditEvent: "action",
    LLMCall: "model",
    Invoice: "customer",
    InvoiceSeries: "prefix",
    Payment: "reference",
    BankAccount: "name",
    BankStatementImport: "bank_account",
    BankTransaction: "bank_account",
    ReconciliationRun: "engine_version",
    MatchProposal: "score",
}
"""Plain text field of each model's admin form that the isolation tests overwrite with a marker.

Every other form value comes from the admin's own change form, so the POST stays valid."""


READ_ONLY_ADMINS: frozenset[type[TenantModel]] = frozenset(
    {AuditEvent, LLMCall, Invoice, Payment, BankTransaction, MatchProposal}
)
"""Models whose admin refuses every add, change and delete for everyone.

The admin isolation suite expects writes to be refused for these and still runs every
visibility case. A read-only admin missing here, or listed here but writable or unregistered,
fails the meta-test in test_admin."""

PARTIAL_ADMINS: dict[type[TenantModel], frozenset[str]] = {
    BankAccount: frozenset({"add", "change"}),
    BankStatementImport: frozenset({"add"}),
    ReconciliationRun: frozenset({"add"}),
}
"""Models whose admin allows only some of add, change and delete, mapped to the allowed ones.

Accounts cannot be deleted because imports reference them, and imports are created by the
upload and never edited. Any other admin missing from this and READ_ONLY_ADMINS must allow all
three, which the meta-test in test_admin checks."""


def clone_values(model: type[TenantModel]) -> dict[str, Any]:
    """Pick column values that let a second row of the active tenant coexist with a factory row.

    Tests that copy a row use them so that unique constraints are not violated. A model with a
    marker text field gets a fresh text; a link model gets another row to point at; a line gets
    another position.

    Args:
        model: Tenant model under test.

    Returns:
        Column names mapped to the values that replace the copied ones.
    """
    if model is ProductTaxRate:
        return {"tax_rate_id": make_tax_rate().pk}
    if model is InvoiceLine:
        return {"position": 2}
    if model is InvoiceSeries:
        return {"kind": Invoice.Kind.CREDIT_NOTE, "prefix": f"CN-{uuid.uuid4().hex[:8]}"}
    if model is PaymentAllocation:
        return {"invoice_id": make_invoice().pk}
    if model is InvoiceEmail:
        return {"idempotency_key": f"key-{uuid.uuid4().hex}"}
    if model is BankStatementImport:
        return {"file_sha256": uuid.uuid4().hex + uuid.uuid4().hex}
    if model is BankTransaction:
        return {"dedupe_hash": uuid.uuid4().hex + uuid.uuid4().hex}
    if model is ReconciliationRun:
        return {"error": f"clone-{uuid.uuid4().hex}"}
    if model is MatchProposal:
        return {"residual": 1}
    if model is MatchProposalTransaction:
        return {"transaction_id": make_bank_transaction().pk}
    if model is MatchProposalInvoice:
        return {"invoice_id": make_invoice().pk}
    if model is LLMCall:
        return {"model": f"clone-{uuid.uuid4().hex}"}
    if model is Reminder:
        return {"subject": f"clone-{uuid.uuid4().hex}"}
    if model is Invoice:
        return {"notes": f"clone-{uuid.uuid4().hex}"}
    return {ADMIN_MARKER_FIELDS.get(model, "name"): f"clone-{uuid.uuid4().hex}"}


def concrete_tenant_models() -> list[type[TenantModel]]:
    """List the installed concrete tenant models.

    Returns:
        Every non-abstract TenantModel subclass registered with Django, ordered by name.
    """
    found = [
        m
        for m in apps.get_models()
        if issubclass(m, TenantModel) and not m._meta.abstract and not m._meta.proxy
    ]
    return sorted(found, key=lambda m: m.__name__)


BUSINESS_APPS = ("billing", "reconciliation", "assistant")
"""Apps whose models hold business data; add every future business app here."""

NON_TENANT_ALLOWLIST: frozenset[str] = frozenset(
    {
        # Platform-wide monthly AI spend total with no tenant data; it lets the global cap be
        # checked without any database role that bypasses Row-Level Security.
        "assistant.MonthlySpend",
    }
)
"""Labels such as billing.country of models deliberately shared by all tenants."""


def non_tenant_models(registry: Apps = apps, labels: tuple[str, ...] = BUSINESS_APPS) -> list[str]:
    """List business models that are not tenant models and are not allowlisted.

    Auto-created many-to-many through tables are included, so a business model cannot use an
    implicit through table and has to declare an explicit tenant-scoped one.

    Args:
        registry: App registry to inspect.
        labels: Business app labels to inspect, which must all be installed in the registry.

    Returns:
        The labels of the offending models, ordered.
    """
    offenders = [
        model._meta.label
        for label in labels
        for model in registry.get_app_config(label).get_models(include_auto_created=True)
        if not issubclass(model, TenantModel) and model._meta.label not in NON_TENANT_ALLOWLIST
    ]
    return sorted(offenders)


PROJECT_APPS = ("core", "tenancy", "accounts", "billing", "reconciliation", "assistant")
"""The project's own apps, scanned for models with a foreign key to the tenant."""

TENANT_FK_ALLOWLIST: dict[type[models.Model], str] = {
    Membership: "looked up before a tenant is active, to decide which tenants a user may enter",
    ApiToken: "looked up by token hash before any tenant is active, to resolve a request tenant",
}
"""Plain models that may point at a tenant without being a TenantModel, each with its reason."""


def unprotected_tenant_fk_models(
    registry: Apps = apps,
    labels: tuple[str, ...] = PROJECT_APPS,
    allowlist: dict[type[models.Model], str] = TENANT_FK_ALLOWLIST,
) -> list[str]:
    """List models with a foreign key to Tenant that are neither TenantModel nor allowlisted.

    Args:
        registry: App registry to inspect.
        labels: App labels to inspect, which must all be installed in the registry.
        allowlist: Plain models allowed to reference a tenant, each mapped to its reason.

    Returns:
        The labels of the offending models, ordered.
    """
    offenders = [
        model._meta.label
        for label in labels
        for model in registry.get_app_config(label).get_models(include_auto_created=True)
        if not issubclass(model, TenantModel)
        and model not in allowlist
        and any(
            isinstance(f, models.ForeignKey) and f.related_model is Tenant
            for f in model._meta.local_fields
        )
    ]
    return sorted(offenders)


def project_url_names(
    patterns: Sequence[URLPattern | URLResolver],
    skip_namespaces: tuple[str, ...] = ("admin",),
    skip_modules: tuple[str, ...] = ("allauth",),
) -> list[str]:
    """List the named URLs of a URLconf that belong to the project's own views.

    Args:
        patterns: URL patterns to walk, such as the urlpatterns of the root URLconf.
        skip_namespaces: Included namespaces to leave out, the admin site by default.
        skip_modules: Top-level packages whose views are left out, allauth by default.

    Returns:
        The reversible names, prefixed with their namespaces, in declaration order.
    """
    names: list[str] = []
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            if pattern.namespace in skip_namespaces:
                continue
            prefix = f"{pattern.namespace}:" if pattern.namespace else ""
            inner = project_url_names(pattern.url_patterns, skip_namespaces, skip_modules)
            names.extend(f"{prefix}{name}" for name in inner)
        elif pattern.name and pattern.callback.__module__.split(".")[0] not in skip_modules:
            names.append(pattern.name)
    return names


URL_ISOLATION_CASES: frozenset[str] = frozenset(
    {
        "tenancy:list",
        "tenancy:select",
        "api:graphql",
        "api:graphiql",
        "web:dashboard",
        "web:customers",
        "web:customer_new",
        "web:customer_edit",
        "web:customer_delete",
        "web:products",
        "web:product_new",
        "web:product_edit",
        "web:product_delete",
        "web:invoices",
        "web:invoice_detail",
        "web:invoice_pdf",
        "web:invoice_new",
        "web:invoice_edit",
        "web:invoice_line_add",
        "web:invoice_totals",
        "web:invoice_line_suggest",
        "web:invoice_delete",
        "web:invoice_issue",
        "web:invoice_send",
        "web:invoice_credit_note",
        "web:invoice_payment",
        "web:ai_draft",
        "web:ai_draft_confirm",
        "web:ai_ask",
        "web:ai_reminder_new",
        "web:ai_reminder",
        "web:bank_accounts",
        "web:bank_account_new",
        "web:bank_account_edit",
        "web:bank_account_upload",
        "web:bank_import",
        "web:bank_runs",
        "web:bank_run",
        "web:bank_run_start",
        "web:review_queue",
        "web:review_proposal",
        "web:review_accept",
        "web:review_reject",
        "web:review_reassign",
        "web:review_undo",
        "web:ai_explain_match",
        "web:settings",
        "web:tax_rates",
        "web:tax_rate_new",
        "web:tax_rate_edit",
        "web:tax_rate_delete",
        "web:series_list",
        "web:series_new",
        "web:series_edit",
        "web:series_delete",
        "web:tokens",
        "web:token_new",
        "web:token_revoke",
    }
)
"""Names of the project URLs that have isolation cases; add every new project URL name here.

The cases for the tenancy URLs are in test_tenant_selection, those of api:graphql and
api:graphiql in test_graphql, and the web pages in test_web."""


def project_service_functions(
    registry: Apps = apps, labels: tuple[str, ...] = BUSINESS_APPS
) -> list[str]:
    """List the public functions defined in the services module of each business app.

    Imported names are left out, and apps without a services module are skipped.

    Args:
        registry: App registry to inspect.
        labels: Business app labels to inspect, which must all be installed in the registry.

    Returns:
        The dotted names such as billing.services.save_customer, ordered.
    """
    names: list[str] = []
    for label in labels:
        module_name = f"{registry.get_app_config(label).name}.services"
        if importlib.util.find_spec(module_name) is not None:
            names.extend(service_functions(module_name))
    return sorted(names)


def service_functions(module_name: str) -> list[str]:
    """List the public functions defined in a services module, or in every module of a package.

    Args:
        module_name: Dotted name of the services module or package.

    Returns:
        The dotted names of the functions defined there, imported names left out, ordered.
    """
    module = importlib.import_module(module_name)
    modules = [module]
    if hasattr(module, "__path__"):
        modules += [
            importlib.import_module(info.name)
            for info in pkgutil.walk_packages(module.__path__, f"{module_name}.")
        ]
    return sorted(
        f"{mod.__name__}.{name}"
        for mod in modules
        for name, func in inspect.getmembers(mod, inspect.isfunction)
        if func.__module__ == mod.__name__ and not name.startswith("_")
    )


SERVICE_ISOLATION_CASES: frozenset[str] = frozenset(
    {
        "billing.services.list_invoices",
        "billing.services.invoice_summary",
        "billing.services.list_overdue_invoices",
        "billing.services.billed_totals",
        "billing.services.payment_behavior",
        "billing.services.list_customers",
        "billing.services.list_products",
        "billing.services.list_payments",
        "billing.services.list_invoice_emails",
        "billing.services.list_reminders",
        "billing.services.save_reminder",
        "billing.services.send_reminder",
        "billing.services.list_tax_rates",
        "billing.services.list_series",
        "billing.services.get_issuer",
        "tenancy.tokens.list_api_tokens",
        "billing.services.save_customer",
        "billing.services.delete_customer",
        "billing.services.update_issuer",
        "billing.services.save_tax_rate",
        "billing.services.delete_tax_rate",
        "billing.services.save_product",
        "billing.services.delete_product",
        "billing.services.record_event",
        "billing.services.save_draft",
        "billing.services.delete_draft",
        "billing.services.draft_totals",
        "billing.services.issue_invoice",
        "billing.services.draft_credit_note",
        "billing.services.save_series",
        "billing.services.delete_series",
        "billing.services.record_payment",
        "billing.services.reverse_payment",
        "billing.services.send_invoice",
        "reconciliation.services.create_import",
        "reconciliation.services.save_bank_account",
        "reconciliation.services.run_reconciliation",
        "reconciliation.services.accept_proposal",
        "reconciliation.services.reject_proposal",
        "reconciliation.services.reassign_proposal",
        "reconciliation.services.undo_proposal",
        "reconciliation.services.list_reconciliation_runs",
        "reconciliation.services.list_match_proposals",
        "reconciliation.services.list_bank_accounts",
        "reconciliation.services.list_statement_imports",
        "reconciliation.services.reconciliation_summary",
        "assistant.services.budget_spent",
        "assistant.services.add_to_global_spend",
        "assistant.services.usage_by_use_case",
    }
)
"""Dotted names of the service functions that have isolation cases; add every new one here.

The cases are in test_services."""


def graphql_root_fields(graphql_schema: GraphQLSchema) -> list[str]:
    """List the fields of the Query and Mutation root types of a schema.

    Args:
        graphql_schema: Schema to walk, such as the graphql_schema of the project schema.

    Returns:
        The names in the form Query.invoices, ordered. Subscription fields are left out.
    """
    roots = (graphql_schema.query_type, graphql_schema.mutation_type)
    return sorted(f"{root.name}.{name}" for root in roots if root for name in root.fields)


GRAPHQL_ISOLATION_CASES: frozenset[str] = frozenset(
    {
        "Query.invoices",
        "Query.customers",
        "Query.products",
        "Query.payments",
        "Query.reconciliationRuns",
        "Query.matchProposals",
        "Mutation.saveCustomer",
        "Mutation.saveDraft",
        "Mutation.deleteDraft",
        "Mutation.issueInvoice",
        "Mutation.sendInvoice",
        "Mutation.draftCreditNote",
        "Mutation.acceptMatch",
        "Mutation.rejectMatch",
    }
)
"""Query and Mutation fields that have isolation cases; add every new root field here.

The cases are in test_graphql."""


AI_TOOL_ISOLATION_CASES: frozenset[str] = frozenset(
    {
        "search_invoices",
        "get_invoice",
        "list_overdue",
        "get_customer",
        "explain_match",
        "billed_totals",
        "payment_behavior",
        "create_draft_invoice",
        "add_invoice_line",
        "draft_reminder",
    }
)
"""Names of the assistant tools that have isolation cases; add every new tool here.

The cases are in test_ai_tools."""


def project_task_names(celery_app: Celery) -> list[str]:
    """List the Celery tasks registered by project modules.

    Args:
        celery_app: Celery application whose task registry is inspected, after autodiscovery.

    Returns:
        The task names, built-in celery.* tasks left out, ordered.
    """
    celery_app.loader.import_default_modules()
    return sorted(name for name in celery_app.tasks if not name.startswith("celery."))


TASK_ISOLATION_CASES: frozenset[str] = frozenset(
    {
        "billing.tasks.render_invoice_pdf",
        "billing.tasks.send_invoice_email",
        "reconciliation.tasks.import_statement",
        "reconciliation.tasks.reconcile_run",
    }
)
"""Names of the Celery tasks that have isolation cases; add every new task here.

The cases are in test_tasks."""
