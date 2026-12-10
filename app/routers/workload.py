"""Workload API — team projects, their tasks, and the calendar views.

Read routes are open to every workload member (criterion 5: everyone sees every
project). Write routes split two ways: a project record is editable by whoever
created it (plus the admin), while its tasks are editable by anyone on the
project — creator, admin, or assigned member — so a member can schedule and
self-assign their own work without going through the admin.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from dependencies import require_csrf, require_workload
from services import google_calendar_svc, workload_svc
from services.authz import WORKLOAD_ADMINS, WORKLOAD_MEMBERS, display_name, is_workload_admin
from services.workload_svc import WorkloadError

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/workload", tags=["workload"])

Status = Literal["ongoing", "complete", "cancel"]                     # tasks — no "pending"
ProjectStatus = Literal["pending", "ongoing", "complete", "cancel"]    # projects — a distinct domain
View = Literal["month", "week", "day"]
LeaveKind = Literal["wfh", "off", "partial"]
Half = Literal["am", "pm"]


# ── Request bodies ────────────────────────────────────────────────────────────

class ProjectCreate(BaseModel):
    project_code: str = Field(min_length=1, max_length=20, description="VNxxxx (VN + 4 digits)")
    name:         str = Field(min_length=1, max_length=200)
    client:       str = Field(default="", max_length=200)
    project_type: str = Field(default="", max_length=100)
    status:       ProjectStatus = "ongoing"
    note:         str = Field(default="", max_length=2000)
    members:      list[str] = Field(default_factory=list, max_length=50)
    tasks:        list[str] = Field(default_factory=lambda: list(workload_svc.DEFAULT_TASKS), max_length=20)


class ProjectUpdate(BaseModel):
    """Every field optional — only what is sent gets patched.

    `members=None` means "leave the roster alone"; `members=[]` clears it.
    """
    project_code: str | None = Field(default=None, min_length=1, max_length=20)
    name:         str | None = Field(default=None, min_length=1, max_length=200)
    client:       str | None = Field(default=None, max_length=200)
    project_type: str | None = Field(default=None, max_length=100)
    status:       ProjectStatus | None = None
    note:         str | None = Field(default=None, max_length=2000)
    members:      list[str] | None = Field(default=None, max_length=50)


class TaskCreate(BaseModel):
    title:      str = Field(min_length=1, max_length=200)
    assignees:  list[str] = Field(default_factory=list, max_length=10)
    due_date:   str | None = None
    start_date: str | None = None
    status:     Status = "ongoing"
    note:       str = Field(default="", max_length=2000)


class TaskUpdate(BaseModel):
    title:      str | None = Field(default=None, min_length=1, max_length=200)
    assignees:  list[str] | None = Field(default=None, max_length=10)
    due_date:   str | None = None
    start_date: str | None = None
    status:     Status | None = None
    note:       str | None = Field(default=None, max_length=2000)


class BulkAssignee(BaseModel):
    email: str = Field(min_length=1, max_length=120)
    add:   bool


class LeaveCreate(BaseModel):
    """No `email` field — booking is self-service only for now; an admin
    booking on someone else's behalf isn't supported yet.

    `half` applies to wfh/off; `arrive_time`/`leave_time` (HH:MM) apply to a
    partial-day booking instead — workload_svc rejects mixing the two.
    """
    kind:        LeaveKind
    start_date:  str
    end_date:    str | None = None
    half:        Half | None = None
    arrive_time: str | None = Field(default=None, max_length=5)
    leave_time:  str | None = Field(default=None, max_length=5)
    note:        str = Field(default="", max_length=500)


class MemberHours(BaseModel):
    """The daily shift used to convert a partial-day booking's arrive/leave
    time into missed hours (see workload_svc.partial_day_equivalent). Admin
    only — see the PUT route."""
    start_time: str = Field(max_length=5)
    end_time:   str = Field(max_length=5)


def _patch(body: BaseModel, *, drop: set[str] = frozenset()) -> dict:
    """Only the fields the client actually sent.

    exclude_unset matters here: `due_date: None` sent explicitly means "clear
    the date", while an absent `due_date` means "don't touch it" — collapsing
    the two would wipe dates on every unrelated edit.
    """
    return {k: v for k, v in body.model_dump(exclude_unset=True).items() if k not in drop}


def _bad(exc: WorkloadError) -> HTTPException:
    """WorkloadError messages are written for the user, so pass them through."""
    return HTTPException(422, str(exc))


async def _require_task_editor(email: str, project_id: str) -> None:
    if not await workload_svc.can_edit_tasks(email, project_id):
        raise HTTPException(403, "You can only edit tasks in projects assigned to you")


async def _require_project_editor(email: str, project_id: str) -> None:
    if not await workload_svc.can_edit_project(email, project_id):
        raise HTTPException(403, "You can only edit projects you created")


# ── Activity log ──────────────────────────────────────────────────────────────
# Recorded here rather than in the service layer, which has no notion of a
# signed-in account — every mutating route already knows who is calling.

async def _log(**kw) -> None:
    """Append one activity entry, swallowing any failure.

    The edit itself has already succeeded and been persisted by the time this
    runs; turning a logging hiccup into a 500 would tell the user their change
    failed when it did not.
    """
    try:
        await workload_svc.log_activity(**kw)
    except Exception:
        log.exception("Failed to write workload activity entry (%s)", kw.get("action"))


def _plabel(project: dict | None) -> tuple[str, str]:
    """(project_code, name) for a project doc already in hand."""
    p = project or {}
    return p.get("project_code", ""), p.get("name", "")


# ── Meta ──────────────────────────────────────────────────────────────────────

@router.get("/meta")
async def meta(email: str = Depends(require_workload)):
    """Roster, dropdown options, and what this caller is allowed to do."""
    hours = await workload_svc.list_member_hours()
    return {
        "me": {
            "email":    email,
            "name":     display_name(email),
            "is_admin": is_workload_admin(email),
        },
        "members": [
            {
                "email": m, "name": display_name(m), "is_admin": m in WORKLOAD_ADMINS,
                "start_time": hours[m]["start_time"], "end_time": hours[m]["end_time"],
            }
            for m in WORKLOAD_MEMBERS
        ],
        "project_types": await workload_svc.project_types(),
        "clients":       await workload_svc.clients(),
        "default_tasks": list(workload_svc.DEFAULT_TASKS),
        "statuses":      list(workload_svc.STATUSES),
        # So the log tab's action filter can't drift out of sync with what the
        # routes below actually record.
        "activity_actions": list(workload_svc.ACTIVITY_ACTIONS),
        # Lets every member's Connect button tell "not set up yet" apart from
        # "set up, but I haven't connected" without needing the admin-only
        # /google/app-config endpoint.
        "google_configured": await google_calendar_svc.is_configured(),
    }


# ── Projects ──────────────────────────────────────────────────────────────────

@router.get("/projects")
async def list_projects(email: str = Depends(require_workload)):
    return await workload_svc.list_projects()


@router.get("/projects/{project_id}")
async def get_project(project_id: str, email: str = Depends(require_workload)):
    project = await workload_svc.get_project(project_id)
    if project is None:
        raise HTTPException(404, "Project not found")
    project["can_edit_tasks"]   = await workload_svc.can_edit_tasks(email, project_id)
    project["can_edit_project"] = await workload_svc.can_edit_project(email, project_id)
    return project


@router.post("/projects", dependencies=[Depends(require_csrf)])
async def create_project(body: ProjectCreate, email: str = Depends(require_workload)):
    """Any workload member may start a project — they become its owner, which
    is what `can_edit_project` keys the later edit/delete checks on."""
    try:
        created = await workload_svc.create_project(**body.model_dump(), created_by=email)
    except WorkloadError as exc:
        raise _bad(exc)
    code, name = _plabel(created)
    await _log(
        actor=email, action="project.create", target=name,
        project_id=created["id"], project_code=code, project_name=name,
    )
    return created


@router.patch("/projects/{project_id}", dependencies=[Depends(require_csrf)])
async def update_project(
    project_id: str, body: ProjectUpdate, email: str = Depends(require_workload)
):
    await _require_project_editor(email, project_id)
    sent = _patch(body)
    # Read before writing so the log can record what actually changed, rather
    # than echoing back a request body that may re-send unchanged values.
    before = await workload_svc.get_project(project_id)
    try:
        updated = await workload_svc.update_project(
            project_id, sent, members=sent.get("members")
        )
    except WorkloadError as exc:
        raise _bad(exc)
    changes = workload_svc.diff_project(before, updated)
    if changes:
        code, name = _plabel(updated)
        await _log(
            actor=email, action="project.update", target=name,
            project_id=project_id, project_code=code, project_name=name, changes=changes,
        )
    return updated


@router.delete("/projects/{project_id}", dependencies=[Depends(require_csrf)])
async def delete_project(project_id: str, email: str = Depends(require_workload)):
    await _require_project_editor(email, project_id)
    # Captured before the delete — afterwards there is nothing left to name it by.
    doomed = await workload_svc.get_project(project_id)
    try:
        await workload_svc.delete_project(project_id)
    except WorkloadError as exc:
        raise HTTPException(404, str(exc))
    code, name = _plabel(doomed)
    await _log(
        actor=email, action="project.delete", target=name,
        project_id=project_id, project_code=code, project_name=name,
        changes=[{"field": "tasks_removed", "from": len(doomed.get("tasks", []) if doomed else []), "to": 0}],
    )
    return {"ok": True}


# ── Tasks ─────────────────────────────────────────────────────────────────────

@router.post("/projects/{project_id}/tasks", dependencies=[Depends(require_csrf)])
async def create_task(
    project_id: str, body: TaskCreate, email: str = Depends(require_workload)
):
    await _require_task_editor(email, project_id)
    try:
        created = await workload_svc.create_task(
            project_id=project_id, created_by=email, **body.model_dump()
        )
    except WorkloadError as exc:
        raise _bad(exc)
    code, name = await workload_svc.project_label(project_id)
    await _log(
        actor=email, action="task.create", target=created["title"],
        project_id=project_id, project_code=code, project_name=name, task_id=created["id"],
    )
    return created


@router.patch("/tasks/{task_id}", dependencies=[Depends(require_csrf)])
async def update_task(task_id: str, body: TaskUpdate, email: str = Depends(require_workload)):
    task = await workload_svc.get_task(task_id)
    if task is None:
        raise HTTPException(404, "Task not found")
    await _require_task_editor(email, task["project_id"])
    try:
        updated = await workload_svc.update_task(task_id, _patch(body))
    except WorkloadError as exc:
        raise _bad(exc)
    changes = workload_svc.diff_task(task, updated)
    if changes:
        code, name = await workload_svc.project_label(task["project_id"])
        await _log(
            actor=email, action="task.update", target=updated["title"],
            project_id=task["project_id"], project_code=code, project_name=name,
            task_id=task_id, changes=changes,
        )
    return updated


@router.delete("/tasks/{task_id}", dependencies=[Depends(require_csrf)])
async def delete_task(task_id: str, email: str = Depends(require_workload)):
    task = await workload_svc.get_task(task_id)
    if task is None:
        raise HTTPException(404, "Task not found")
    await _require_task_editor(email, task["project_id"])
    code, name = await workload_svc.project_label(task["project_id"])
    await workload_svc.delete_task(task_id)
    await _log(
        actor=email, action="task.delete", target=task["title"],
        project_id=task["project_id"], project_code=code, project_name=name, task_id=task_id,
    )
    return {"ok": True}


@router.post("/projects/{project_id}/tasks/bulk-assignee", dependencies=[Depends(require_csrf)])
async def bulk_assignee(project_id: str, body: BulkAssignee, email: str = Depends(require_workload)):
    """Add or remove one person across every task in the project at once."""
    await _require_task_editor(email, project_id)
    try:
        n = await workload_svc.bulk_set_task_assignee(project_id, body.email, body.add)
    except WorkloadError as exc:
        raise _bad(exc)
    if n:
        code, name = await workload_svc.project_label(project_id)
        who = display_name(body.email)
        await _log(
            actor=email, action="task.bulk_assignee",
            target=f"{'Assigned' if body.add else 'Unassigned'} {who} across {n} task(s)",
            project_id=project_id, project_code=code, project_name=name,
            changes=[{"field": "assignees", "from": None if body.add else who,
                      "to": who if body.add else None}],
        )
    return {"ok": True, "updated": n}


# ── Activity log ──────────────────────────────────────────────────────────────

@router.get("/activity")
async def activity(
    email: str = Depends(require_workload),
    limit:  int = Query(default=300, ge=1, le=2000),
    actor:  str | None = Query(default=None),
    action: str | None = Query(default=None),
    after:  str | None = Query(default=None, description="ISO-8601 instant, inclusive"),
    before: str | None = Query(default=None, description="ISO-8601 instant, inclusive"),
):
    """Who changed what, newest first.

    Open to every workload member, matching the rest of this module: everyone
    already sees every project and task, so restricting only the record of who
    touched them would protect nothing.
    """
    try:
        return await workload_svc.list_activity(
            limit=limit, actor=actor, action=action, after=after, before=before
        )
    except WorkloadError as exc:
        raise _bad(exc)


@router.get("/tasks")
async def list_tasks(
    email: str = Depends(require_workload),
    date_from:  str | None = Query(default=None),
    date_to:    str | None = Query(default=None),
    assignee:   str | None = Query(default=None, description="Comma-separated emails"),
    project_id: str | None = Query(default=None, description="Comma-separated project ids"),
    status:     str | None = Query(default=None, description="Comma-separated statuses"),
):
    try:
        return await workload_svc.list_tasks(
            date_from=date_from, date_to=date_to, assignee=assignee,
            project_id=project_id, status=status,
        )
    except WorkloadError as exc:
        raise _bad(exc)


# ── Calendar ──────────────────────────────────────────────────────────────────

@router.get("/calendar")
async def calendar(
    email: str = Depends(require_workload),
    view:   View = Query(default="month"),
    anchor: str = Query(..., description="Any date inside the period, YYYY-MM-DD"),
    assignee:   str | None = Query(default=None, description="Comma-separated emails"),
    project_id: str | None = Query(default=None, description="Comma-separated project ids"),
    status:     str | None = Query(default=None, description="Comma-separated statuses"),
):
    """One screen's worth of calendar data: tasks in range, plus every project."""
    filters = {k: v for k, v in
               {"assignee": assignee, "project_id": project_id, "status": status}.items()
               if v}
    try:
        return await workload_svc.calendar(view, anchor, **filters)
    except WorkloadError as exc:
        raise _bad(exc)


# ── Leave / booking (WFH, day off & partial day) ────────────────────────────

@router.get("/leaves")
async def list_leaves(
    email: str = Depends(require_workload),
    member:    str | None = Query(default=None, description="Comma-separated emails"),
    date_from: str | None = Query(default=None),
    date_to:   str | None = Query(default=None),
):
    """Every workload member sees every booking — same open-visibility rule
    as projects and tasks."""
    try:
        return await workload_svc.list_leaves(email=member, date_from=date_from, date_to=date_to)
    except WorkloadError as exc:
        raise _bad(exc)


@router.post("/leaves", dependencies=[Depends(require_csrf)])
async def create_leave(body: LeaveCreate, background_tasks: BackgroundTasks, email: str = Depends(require_workload)):
    try:
        created = await workload_svc.create_leave(
            email=email, kind=body.kind, start_date=body.start_date, end_date=body.end_date,
            half=body.half, arrive_time=body.arrive_time, leave_time=body.leave_time,
            note=body.note, created_by=email,
        )
    except WorkloadError as exc:
        raise _bad(exc)
    span = created["start_date"] if created["start_date"] == created["end_date"] \
        else f"{created['start_date']} → {created['end_date']}"
    detail = created["half"].upper() if created["half"] else \
        "/".join(filter(None, [created["arrive_time"] and f"in {created['arrive_time']}",
                                created["leave_time"] and f"out {created['leave_time']}"]))
    await _log(
        actor=email, action="leave.create",
        target=f"{body.kind.upper()} {span}" + (f" ({detail})" if detail else ""),
    )
    # Best-effort, off the response path: whether or not the owner has
    # connected Google Calendar (and whether the sync call itself succeeds)
    # never affects this endpoint's result — see google_calendar_svc.sync_create.
    background_tasks.add_task(google_calendar_svc.sync_create, created)
    return created


@router.put("/leaves/{leave_id}", dependencies=[Depends(require_csrf)])
async def update_leave(
    leave_id: str, body: LeaveCreate, background_tasks: BackgroundTasks,
    email: str = Depends(require_workload),
):
    """Full replace of a booking's details — same body as create. Same
    ownership and "already passed" gates as cancelling."""
    leave = await workload_svc.get_leave(leave_id)
    if leave is None:
        raise HTTPException(404, "Booking not found")
    if leave["email"] != email and not is_workload_admin(email):
        raise HTTPException(403, "You can only edit your own bookings")
    today = datetime.now(timezone.utc).date().isoformat()
    if leave["end_date"] < today and not is_workload_admin(email):
        raise HTTPException(403, "This booking has already passed — only the admin can edit it")
    try:
        updated = await workload_svc.update_leave(
            leave_id, kind=body.kind, start_date=body.start_date, end_date=body.end_date,
            half=body.half, arrive_time=body.arrive_time, leave_time=body.leave_time,
            note=body.note, updated_by=email,
        )
    except WorkloadError as exc:
        raise _bad(exc)
    if updated.get("updated_at") == leave.get("updated_at"):
        return updated   # saved with no actual change — nothing to log or sync

    def _desc(lv: dict) -> str:
        span = lv["start_date"] if lv["start_date"] == lv["end_date"] \
            else f"{lv['start_date']} → {lv['end_date']}"
        detail = lv["half"].upper() if lv.get("half") else \
            "/".join(filter(None, [lv.get("arrive_time") and f"in {lv['arrive_time']}",
                                    lv.get("leave_time") and f"out {lv['leave_time']}"]))
        return f"{lv['kind'].upper()} {span}" + (f" ({detail})" if detail else "")

    await _log(
        actor=email, action="leave.update",
        target=f"{display_name(leave['email'])} · {_desc(leave)} → {_desc(updated)}",
    )
    background_tasks.add_task(google_calendar_svc.sync_update, updated)
    return updated


@router.delete("/leaves/{leave_id}", dependencies=[Depends(require_csrf)])
async def delete_leave(leave_id: str, background_tasks: BackgroundTasks, email: str = Depends(require_workload)):
    leave = await workload_svc.get_leave(leave_id)
    if leave is None:
        raise HTTPException(404, "Booking not found")
    if leave["email"] != email and not is_workload_admin(email):
        raise HTTPException(403, "You can only cancel your own bookings")
    # A booking that's already over is only the admin's to undo — a member
    # shouldn't be able to quietly erase one after the fact. Server's own UTC
    # "today", same imprecision as the rest of this app's date handling.
    today = datetime.now(timezone.utc).date().isoformat()
    if leave["end_date"] < today and not is_workload_admin(email):
        raise HTTPException(403, "This booking has already passed — only the admin can cancel it")
    await workload_svc.delete_leave(leave_id)
    span = leave["start_date"] if leave["start_date"] == leave["end_date"] \
        else f"{leave['start_date']} → {leave['end_date']}"
    await _log(
        actor=email, action="leave.delete",
        target=f"{display_name(leave['email'])} · {leave['kind'].upper()} · {span}",
    )
    background_tasks.add_task(google_calendar_svc.sync_delete, leave)
    return {"ok": True}


# ── Member working hours ─────────────────────────────────────────────────────

@router.put("/members/{member_email}/hours", dependencies=[Depends(require_csrf)])
async def set_member_hours(member_email: str, body: MemberHours, email: str = Depends(require_workload)):
    """Admin only — everyone else can see every shift (it rides along on
    /meta), but only the admin sets one, same gate as WORKLOAD_ADMINS
    elsewhere in this router."""
    if not is_workload_admin(email):
        raise HTTPException(403, "Only the workload admin can set working hours")
    try:
        updated = await workload_svc.set_member_hours(
            member_email, body.start_time, body.end_time, updated_by=email,
        )
    except WorkloadError as exc:
        raise _bad(exc)
    await _log(
        actor=email, action="member.set_hours",
        target=f"{display_name(updated['email'])} · {updated['start_time']}–{updated['end_time']}",
    )
    return updated
