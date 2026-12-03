"""Long-running tasks to be used with Django-rq"""
import io
import sys
from typing import Any

from django.core.management import call_command
import django_rq  # type: ignore
from django_rq import job  # type: ignore
from rq import get_current_job

from dashboard.api_v2_schemas import FiltersQuery
from dashboard.models import ObservationUnseen, User
from dashboard.views.helpers import observations_for_filters


@job
def mark_many_observations_as_seen(filters: dict[str, Any], user_id: int) -> None:
    """Delete the user's unseen rows for every observation matching `filters`.

    `filters` is the JSON form of a FiltersQuery (what the API endpoint
    enqueues) and `user_id` the requesting user's pk: plain data that a job
    can carry across a deploy, unlike a pickled queryset (tied to the Django
    version that produced it) or a pickled User (password hash in Redis). The
    queryset is rebuilt here, with the code running at execution time.

    Two queries, not one DELETE per observation: on a 150k-observation alert
    the per-row loop ran for minutes, right when the user went back to
    browsing that alert. Starting from the unseen join keeps the cost with
    the user's unseen rows (small by design) rather than with the alert -
    measured at 0.16 s for 2.6k rows and 1.5 s for 16k on a production copy.

    Not `observation__in=observations`: the area filter's `.extra()` clause
    names the observation table, which Django aliases inside a subquery.
    """
    user = User.objects.filter(pk=user_id).first()
    if user is None:  # deleted between enqueue and run: nothing left to flip
        return
    observations = observations_for_filters(FiltersQuery(**filters), user)
    unseen_ids = list(
        observations.filter(observationunseen__user=user).values_list("id", flat=True)
    )
    ObservationUnseen.objects.filter(user=user, observation_id__in=unseen_ids).delete()


# Management commands a superuser may start from the admin (see
# views/admin_commands.py), with the boolean flags the page offers for each.
# Deliberately short: only idempotent commands that change Species metadata and
# never put the site in maintenance mode. Free-form arguments are never
# accepted, and flags that destroy curated data (populate_vernacular_names
# --overwrite) are left out.
ADMIN_COMMANDS: dict[str, tuple[str, ...]] = {
    "update_col_taxon_keys": ("dry_run",),
    "populate_vernacular_names": ("dry_run",),
    "populate_species_images": ("dry_run", "refresh"),
}

ADMIN_QUEUE = "admin"


class _JobLog(io.TextIOBase):
    """Text stream that appends to the current job's meta["log"] as it goes.

    Saved on every write, so the admin page shows a command's progress while it
    runs, not only when it ends. Also echoed to the worker's own stdout, so the
    container logs keep the output too.
    """

    def __init__(self, rq_job) -> None:
        self.job = rq_job

    def write(self, s: str) -> int:
        self.job.meta["log"] = self.job.meta.get("log", "") + s
        self.job.save_meta()
        sys.stdout.write(s)
        return len(s)


def run_management_command(name: str, flags: list[str]) -> None:
    """Run a whitelisted management command, capturing its output in the job.

    Only enqueued by enqueue_management_command(). The whitelist is checked
    again here as a second line of defence, should a future caller enqueue it
    without going through the view's checks.
    """
    allowed = ADMIN_COMMANDS.get(name)
    if allowed is None or not set(flags) <= set(allowed):
        raise ValueError(f"Not allowed from the admin: {name} {flags}")
    log = _JobLog(get_current_job())
    call_command(
        name, stdout=log, stderr=log, no_color=True, **{f: True for f in flags}
    )


def enqueue_management_command(name: str, flags: list[str], requested_by: str):
    """Queue run_management_command on the admin queue and return the job.

    `requested_by` goes into the job's meta at enqueue time: set afterwards, a
    worker that already picked the job up would overwrite it on its first log
    write. The one-hour timeout keeps a hung HTTP call from holding the worker
    forever (RQ's default would kill a normal run after 6 minutes); the 30-day
    TTLs keep finished and failed runs, and their logs, listed in the admin,
    where RQ's defaults drop a result after 500 seconds.
    """
    return django_rq.get_queue(ADMIN_QUEUE).enqueue(
        run_management_command,
        name,
        flags,
        job_timeout=3600,
        result_ttl=30 * 86400,
        failure_ttl=30 * 86400,
        meta={"requested_by": requested_by, "log": ""},
    )
