"""Tests for running management commands from the admin (admin/commands/)."""
import uuid
from unittest.mock import patch

import django_rq  # type: ignore
import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from rq import Queue

from dashboard.views import jobs
from dashboard.views.jobs import (
    ADMIN_COMMANDS,
    enqueue_management_command,
    run_management_command,
)

pytestmark = pytest.mark.django_db

URL = reverse("admin-commands")


@pytest.fixture
def queue():
    """A throwaway queue on the real Redis, standing in for the "admin" queue.

    Uniquely named so the tests neither see nor leave jobs in the developer's
    real "admin" queue, which the admin page would then list.
    """
    q = Queue(f"test-admin-{uuid.uuid4()}", connection=django_rq.get_connection())
    with patch("django_rq.get_queue", return_value=q):
        yield q
    for registry in (q.started_job_registry, q.finished_job_registry):
        for job_id in registry.get_job_ids():
            q.fetch_job(job_id).delete()
    q.delete(delete_jobs=True)


@pytest.fixture
def staff_client(client):
    """Logged in as staff without superuser rights: may use the admin, not this page."""
    user = get_user_model().objects.create_user(
        username="staff", email="staff@example.org", password="p", is_staff=True
    )
    client.force_login(user)
    return client


def test_job_captures_command_output_in_meta(monkeypatch):
    """The command's output lands in job.meta["log"], where the page reads it.

    This is the whole point of the mechanism: operators without shell access
    have no other way to see what a command did. Run through a synchronous
    queue so the job really executes inside RQ (get_current_job() is set).
    notification_stats stands in for the whitelisted commands, which call
    external APIs.
    """
    monkeypatch.setitem(ADMIN_COMMANDS, "notification_stats", ())
    q = Queue(
        f"test-admin-{uuid.uuid4()}",
        connection=django_rq.get_connection(),
        is_async=False,
    )
    job = q.enqueue(run_management_command, "notification_stats", [], meta={})
    try:
        assert job.get_status() == "finished"
        assert "No notification email recorded yet." in job.meta["log"]
    finally:
        job.delete()


@pytest.mark.parametrize(
    "name, flags",
    [("import_observations", []), ("populate_vernacular_names", ["overwrite"])],
)
def test_job_refuses_what_is_not_whitelisted(name, flags):
    """A command or flag outside the whitelist never runs, even if enqueued.

    Second line of defence behind the view: import_observations takes the site
    down, and --overwrite destroys names curated in the admin.
    """
    with patch.object(jobs, "call_command") as call:
        with pytest.raises(ValueError):
            run_management_command(name, flags)
    call.assert_not_called()


def test_enqueue_sets_requester_timeout_and_ttls(queue):
    """The job carries who asked for it, a one-hour timeout and 30-day TTLs.

    RQ's defaults would kill a normal run after 6 minutes and drop its result,
    log included, 500 seconds after it ends.
    """
    job = enqueue_management_command("update_col_taxon_keys", ["dry_run"], "alice")
    assert job.args == ("update_col_taxon_keys", ["dry_run"])
    assert job.meta["requested_by"] == "alice"
    assert job.timeout == 3600
    assert job.result_ttl == job.failure_ttl == 30 * 86400


def test_anonymous_user_is_sent_to_login(client, queue):
    """The page sits behind the admin login like the rest of the admin."""
    response = client.get(URL)
    assert response.status_code == 302
    assert reverse("admin:login") in response["Location"]


def test_staff_without_superuser_is_refused(staff_client, queue):
    """Staff may edit content but not start commands that rewrite every species."""
    assert staff_client.get(URL).status_code == 403
    with patch("dashboard.views.admin_commands.enqueue_management_command") as enq:
        response = staff_client.post(URL, {"command": "update_col_taxon_keys"})
    assert response.status_code == 403
    enq.assert_not_called()


def test_post_enqueues_with_only_the_allowed_flags(admin_client, queue):
    """Ticked flags reach the job; a forged flag outside the whitelist is dropped."""
    with patch("dashboard.views.admin_commands.enqueue_management_command") as enq:
        response = admin_client.post(
            URL,
            {"command": "populate_vernacular_names", "dry_run": "1", "overwrite": "1"},
        )
    assert response.status_code == 302
    enq.assert_called_once_with("populate_vernacular_names", ["dry_run"], "admin")


def test_post_refuses_an_unknown_command(admin_client, queue):
    """Only whitelisted command names can be started, whatever the form sends."""
    with patch("dashboard.views.admin_commands.enqueue_management_command") as enq:
        response = admin_client.post(URL, {"command": "import_observations"})
    assert response.status_code == 403
    enq.assert_not_called()


def test_post_refuses_a_command_already_queued(admin_client, queue):
    """A double click must not start the same command twice.

    Two concurrent runs would look up and write the same species.
    """
    queue.enqueue(run_management_command, "update_col_taxon_keys", [])
    with patch("dashboard.views.admin_commands.enqueue_management_command") as enq:
        response = admin_client.post(
            URL, {"command": "update_col_taxon_keys"}, follow=True
        )
    enq.assert_not_called()
    assert "already queued or running" in response.content.decode()


def test_page_lists_runs_with_their_log(admin_client, queue):
    """Recent runs are listed with requester and output, and a missing worker is flagged.

    Without the warning an operator would wait forever on a job no worker
    picks up (e.g. a deployment that lacks the rqworker-admin service).
    """
    queue.enqueue(
        run_management_command,
        "populate_species_images",
        ["dry_run"],
        meta={"requested_by": "alice", "log": "  Procyon lotor <- wikipedia\n"},
    )
    content = admin_client.get(URL).content.decode()
    assert "populate_species_images" in content
    assert "alice" in content
    assert "Procyon lotor &lt;- wikipedia" in content
    assert "No worker is listening" in content
