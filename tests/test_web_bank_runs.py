"""The reconciliation run pages of the tenant UI: start a run and follow it while it works."""

import uuid
from typing import Any
from unittest.mock import MagicMock

import pytest
from django.test import Client
from django.urls import reverse

from reconciliation.models import ReconciliationRun
from tenancy.context import tenant_context
from tenancy.models import Tenant
from tests.test_tenant_selection import text
from tests.test_web_customers import HTMX, viewer_signed_in
from tests.test_web_dashboard import signed_in

pytestmark = pytest.mark.django_db(transaction=True)


def make_run(tenant: Tenant, status: str = "pending", **fields: Any) -> ReconciliationRun:
    """Create a reconciliation run in a tenant.

    Args:
        tenant: Tenant that owns the run.
        status: Run status.
        **fields: Further field values, such as the counters.

    Returns:
        The run.
    """
    with tenant_context(tenant.pk):
        run: ReconciliationRun = ReconciliationRun.objects.create(
            config={}, status=status, **fields
        )
    return run


def runs(tenant: Tenant) -> list[ReconciliationRun]:
    """List the runs of a tenant.

    Args:
        tenant: Tenant to read.

    Returns:
        The runs, oldest first.
    """
    with tenant_context(tenant.pk):
        return list(ReconciliationRun.objects.order_by("created_at"))


def test_the_urls_sit_under_bank_runs() -> None:
    """The run routes have stable names and paths."""
    key = uuid.uuid4()
    assert reverse("web:bank_runs") == "/bank/runs/"
    assert reverse("web:bank_run_start") == "/bank/runs/start/"
    assert reverse("web:bank_run", args=[key]) == f"/bank/runs/{key}/"


def test_anonymous_visitors_are_sent_to_the_login(client: Client) -> None:
    """The run pages need a signed-in user.

    Args:
        client: Django test client fixture.
    """
    response = client.get("/bank/runs/")
    assert response.status_code == 302
    assert response.headers["Location"] == "/accounts/login/?next=/bank/runs/"


def test_the_bank_page_links_to_the_runs(client: Client) -> None:
    """The runs are one click from the bank page, which stays the current navigation item.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert 'href="/bank/runs/"' in text(client.get("/bank/"))
    assert 'href="/bank/" aria-current="page"' in text(client.get("/bank/runs/"))


def test_the_page_says_so_when_there_are_no_runs(client: Client) -> None:
    """A tenant that never ran sees how to start one.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get("/bank/runs/"))
    assert "No reconciliation runs yet" in body
    assert 'action="/bank/runs/start/"' in body
    assert "Start a run" in body


def test_the_page_lists_the_runs_newest_first_with_their_counts(client: Client) -> None:
    """Each run links to its page and shows its status and matches.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    old = make_run(tenant, "failed", error="engine down")
    new = make_run(tenant, "completed", auto_count=3, suggested_count=4, ambiguous_count=5)
    body = text(client.get("/bank/runs/"))
    assert f'href="/bank/runs/{new.pk}/"' in body
    assert f'href="/bank/runs/{old.pk}/"' in body
    assert body.index(str(new.pk)) < body.index(str(old.pk))
    assert "Completed" in body
    assert "Failed" in body


@pytest.mark.parametrize(
    ("flag", "words"), [(False, "Auto-apply is off"), (True, "Auto-apply is on")]
)
def test_the_pages_say_whether_auto_apply_is_on(
    client: Client, settings: Any, flag: bool, words: str
) -> None:
    """The setting decides what the member is told about exact matches.

    Args:
        client: Django test client fixture.
        settings: The pytest-django settings fixture.
        flag: Value of RECONCILIATION_AUTO_APPLY.
        words: Sentence expected on the pages.
    """
    settings.RECONCILIATION_AUTO_APPLY = flag
    tenant, _ = signed_in(client)
    run = make_run(tenant, "completed")
    assert words in text(client.get("/bank/runs/"))
    assert words in text(client.get(f"/bank/runs/{run.pk}/"))
    other = "Auto-apply is on" if not flag else "Auto-apply is off"
    assert other not in text(client.get(f"/bank/runs/{run.pk}/"))


def test_starting_a_run_requests_one_and_opens_its_page(
    client: Client, enqueued_reconcile: MagicMock
) -> None:
    """The POST stores a pending run for the member and enqueues it once.

    Args:
        client: Django test client fixture.
        enqueued_reconcile: Mock standing in for the run task delay.
    """
    tenant, user = signed_in(client)
    response = client.post("/bank/runs/start/")
    (run,) = runs(tenant)
    assert response.status_code == 302
    assert response.headers["Location"] == f"/bank/runs/{run.pk}/"
    assert run.status == ReconciliationRun.Status.PENDING
    assert run.requested_by_id == user.pk
    enqueued_reconcile.assert_called_once_with(str(tenant.pk), str(run.pk))


def test_starting_a_run_with_htmx_redirects_with_a_header(client: Client) -> None:
    """HTMX is told to navigate to the run page.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    response = client.post("/bank/runs/start/", headers=HTMX)
    (run,) = runs(tenant)
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/bank/runs/{run.pk}/"


def test_starting_again_while_a_run_is_pending_returns_that_run(
    client: Client, enqueued_reconcile: MagicMock
) -> None:
    """A second request lands on the pending run and enqueues nothing more.

    Args:
        client: Django test client fixture.
        enqueued_reconcile: Mock standing in for the run task delay.
    """
    tenant, _ = signed_in(client)
    first = client.post("/bank/runs/start/")
    second = client.post("/bank/runs/start/")
    assert first.headers["Location"] == second.headers["Location"]
    assert len(runs(tenant)) == 1
    enqueued_reconcile.assert_called_once()


def test_starting_a_run_takes_post_only(client: Client) -> None:
    """A GET to the start URL is a 405.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert client.get("/bank/runs/start/").status_code == 405


def test_a_viewer_reads_the_runs_but_cannot_start_one(client: Client) -> None:
    """A read-only member sees the list without the button; starting is a 403.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    run = make_run(tenant, "completed")
    body = text(client.get("/bank/runs/"))
    assert f"/bank/runs/{run.pk}/" in body
    assert "Start a run" not in body
    assert client.get(f"/bank/runs/{run.pk}/").status_code == 200
    assert client.post("/bank/runs/start/").status_code == 403
    assert client.post("/bank/runs/start/", headers=HTMX).status_code == 403
    assert len(runs(tenant)) == 1


def test_a_pending_run_polls_its_page_every_two_seconds(client: Client) -> None:
    """The status block of a pending run asks for itself again, in the page and the fragment.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    run = make_run(tenant)
    url = f"/bank/runs/{run.pk}/"
    page = text(client.get(url))
    fragment = text(client.get(url, headers=HTMX))
    for body in (page, fragment):
        assert f'hx-get="{url}"' in body
        assert 'hx-trigger="every 2s"' in body
        assert "Running" in body
    assert "<html" in page
    assert "<html" not in fragment


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_a_finished_run_stops_polling_and_shows_its_counts(client: Client, status: str) -> None:
    """Completed and failed runs carry no trigger; the counts and the error are shown.

    Args:
        client: Django test client fixture.
        status: Final run status.
    """
    tenant, _ = signed_in(client)
    run = make_run(
        tenant,
        status,
        transactions_considered=11,
        invoices_considered=12,
        auto_count=13,
        applied_count=14,
        suggested_count=15,
        ambiguous_count=16,
        unmatched_transactions=17,
        unmatched_invoices=18,
        duration_ms=1500,
        error="engine down" if status == "failed" else "",
    )
    fragment = text(client.get(f"/bank/runs/{run.pk}/", headers=HTMX))
    assert "hx-trigger" not in fragment
    assert "hx-get" not in fragment
    for number in range(11, 19):
        assert f">{number}<" in fragment
    assert ("engine down" in fragment) is (status == "failed")


def test_the_run_page_points_to_the_review_queue_as_plain_text(client: Client) -> None:
    """The review queue does not exist yet, so the page names it without a link.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    run = make_run(tenant, "completed")
    body = text(client.get(f"/bank/runs/{run.pk}/"))
    assert "review queue" in body
    assert "/review" not in body


def test_an_unknown_run_id_is_a_404(client: Client) -> None:
    """An id that matches no run of the tenant is not found.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    missing = "00000000-0000-4000-8000-000000000000"
    assert client.get(f"/bank/runs/{missing}/").status_code == 404
    assert client.get(f"/bank/runs/{missing}/", headers=HTMX).status_code == 404
