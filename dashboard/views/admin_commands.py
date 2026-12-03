"""Admin page to run a few management commands without shell access.

The commands run on the "admin" RQ queue (see views/jobs.py), so the request
returns at once and the page shows each run's log as the worker fills it in.
Superusers only: every command here writes across the whole Species table.
"""
import django_rq  # type: ignore
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from rq import Worker
from rq.job import Job

from dashboard.views.jobs import (
    ADMIN_COMMANDS,
    ADMIN_QUEUE,
    enqueue_management_command,
)

RECENT_RUNS = 20


def _recent_runs(queue) -> list[Job]:
    """The latest runs on the admin queue - waiting, running, finished, failed."""
    ids = (
        queue.get_job_ids()
        + queue.started_job_registry.get_job_ids()
        + queue.finished_job_registry.get_job_ids()
        + queue.failed_job_registry.get_job_ids()
    )
    jobs = [j for j in Job.fetch_many(ids, connection=queue.connection) if j]
    jobs.sort(key=lambda j: j.enqueued_at or j.created_at, reverse=True)
    return jobs[:RECENT_RUNS]


def admin_commands(request: HttpRequest) -> HttpResponse:
    if not request.user.is_superuser:
        raise PermissionDenied
    queue = django_rq.get_queue(ADMIN_QUEUE)

    if request.method == "POST":
        name = request.POST.get("command", "")
        if name not in ADMIN_COMMANDS:
            raise PermissionDenied
        flags = [f for f in ADMIN_COMMANDS[name] if request.POST.get(f)]
        # A double click, or two admins at once, must not start the same
        # command twice: both runs would query and write the same species.
        pending = queue.get_job_ids() + queue.started_job_registry.get_job_ids()
        if any(
            j and j.args and j.args[0] == name
            for j in Job.fetch_many(pending, connection=queue.connection)
        ):
            messages.warning(request, f"{name} is already queued or running.")
        else:
            enqueue_management_command(name, flags, request.user.get_username())
            messages.success(request, f"{name} queued.")
        return redirect("admin-commands")

    runs = _recent_runs(queue)
    return render(
        request,
        "dashboard/admin_commands.html",
        {
            **admin.site.each_context(request),
            "title": "Management commands",
            "commands": ADMIN_COMMANDS.items(),
            "runs": runs,
            "active": any(r.get_status() in ("queued", "started") for r in runs),
            "has_worker": Worker.count(queue=queue) > 0,
        },
    )
