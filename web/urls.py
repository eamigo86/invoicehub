"""URLs of the tenant UI."""

from django.urls import path

from web import actions, ai, bank, company, editor, review, tokens, views

app_name = "web"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("customers/", views.customers, name="customers"),
    path("customers/new/", views.customer_new, name="customer_new"),
    path("customers/<int:pk>/edit/", views.customer_edit, name="customer_edit"),
    path("customers/<int:pk>/delete/", views.customer_delete, name="customer_delete"),
    path("products/", views.products, name="products"),
    path("products/new/", views.product_new, name="product_new"),
    path("products/<int:pk>/edit/", views.product_edit, name="product_edit"),
    path("products/<int:pk>/delete/", views.product_delete, name="product_delete"),
    path("invoices/", views.invoices, name="invoices"),
    path("invoices/new/", editor.invoice_new, name="invoice_new"),
    path("invoices/lines/add/", editor.invoice_line_add, name="invoice_line_add"),
    path("invoices/totals/", editor.invoice_totals, name="invoice_totals"),
    path("invoices/<uuid:pk>/delete/", editor.invoice_delete, name="invoice_delete"),
    path("invoices/<uuid:pk>/edit/", editor.invoice_edit, name="invoice_edit"),
    path("invoices/<uuid:pk>/", views.invoice_detail, name="invoice_detail"),
    path("invoices/<uuid:pk>/issue/", actions.invoice_issue, name="invoice_issue"),
    path("invoices/<uuid:pk>/send/", actions.invoice_send, name="invoice_send"),
    path(
        "invoices/<uuid:pk>/credit-note/", actions.invoice_credit_note, name="invoice_credit_note"
    ),
    path("invoices/<uuid:pk>/payment/", actions.invoice_payment, name="invoice_payment"),
    path("invoices/<uuid:pk>/pdf/", views.invoice_pdf, name="invoice_pdf"),
    path("ai/draft/", ai.ai_draft, name="ai_draft"),
    path("ai/draft/confirm/", ai.ai_draft_confirm, name="ai_draft_confirm"),
    path("ai/ask/", ai.ai_ask, name="ai_ask"),
    path("ai/reminders/new/<uuid:pk>/", ai.ai_reminder_new, name="ai_reminder_new"),
    path("ai/reminders/<uuid:pk>/", ai.ai_reminder, name="ai_reminder"),
    path("bank/", bank.bank_accounts, name="bank_accounts"),
    path("bank/new/", bank.bank_account_new, name="bank_account_new"),
    path("bank/review/", review.review_queue, name="review_queue"),
    path("bank/review/<uuid:pk>/", review.review_proposal, name="review_proposal"),
    path("bank/review/<uuid:pk>/accept/", review.review_accept, name="review_accept"),
    path("bank/review/<uuid:pk>/reject/", review.review_reject, name="review_reject"),
    path("bank/review/<uuid:pk>/reassign/", review.review_reassign, name="review_reassign"),
    path("bank/review/<uuid:pk>/undo/", review.review_undo, name="review_undo"),
    path("bank/runs/", bank.bank_runs, name="bank_runs"),
    path("bank/runs/start/", bank.bank_run_start, name="bank_run_start"),
    path("bank/runs/<uuid:pk>/", bank.bank_run, name="bank_run"),
    path("bank/imports/<uuid:pk>/", bank.bank_import, name="bank_import"),
    path("bank/<uuid:pk>/edit/", bank.bank_account_edit, name="bank_account_edit"),
    path("bank/<uuid:pk>/upload/", bank.bank_account_upload, name="bank_account_upload"),
    path("settings/", company.settings, name="settings"),
    path("settings/tax-rates/", company.tax_rates, name="tax_rates"),
    path("settings/tax-rates/new/", company.tax_rate_new, name="tax_rate_new"),
    path("settings/tax-rates/<int:pk>/edit/", company.tax_rate_edit, name="tax_rate_edit"),
    path("settings/tax-rates/<int:pk>/delete/", company.tax_rate_delete, name="tax_rate_delete"),
    path("settings/series/", company.series_list, name="series_list"),
    path("settings/series/new/", company.series_new, name="series_new"),
    path("settings/series/<int:pk>/edit/", company.series_edit, name="series_edit"),
    path("settings/series/<int:pk>/delete/", company.series_delete, name="series_delete"),
    path("settings/tokens/", tokens.tokens, name="tokens"),
    path("settings/tokens/new/", tokens.token_new, name="token_new"),
    path("settings/tokens/<int:pk>/revoke/", tokens.token_revoke, name="token_revoke"),
]
