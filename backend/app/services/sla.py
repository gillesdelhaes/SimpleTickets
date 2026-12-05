"""
SLA Engine.

Responsibilities:
  1. Breach detection: every minute, find tickets whose sla_deadline has
     passed and mark them sla_breached=True.
  2. The SLA clock (transition_status): it stops while a ticket is in a
     pausing status (pauses_sla) or a resolved/closed status and resumes —
     deadlines moved by the stopped time — when it becomes active again.
  3. Status endpoint helper: compute current SLA state for a single ticket
     without touching the database.
  4. Business-hours SLA: deadline computation skips outside-of-hours time
     when business_hours_enabled is set in app_settings.

The scheduler is started in the FastAPI lifespan and runs in-process via
APScheduler's AsyncIOScheduler — no separate worker needed.
"""
import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.models import Ticket, TicketHistory
from app.models.ticket_status_config import TicketStatusConfig

logger = logging.getLogger(__name__)


# ── Business-hours SLA deadline computation ───────────────────────────────────


def _add_business_minutes(
    local_dt: datetime,
    minutes: int,
    biz_days: set[int],
    biz_start_h: int,
    biz_start_m: int,
    biz_end_h: int,
    biz_end_m: int,
) -> datetime:
    """Walk `minutes` of business time forward from local_dt (tz-aware local time)."""
    biz_start_mins = biz_start_h * 60 + biz_start_m
    biz_end_mins = biz_end_h * 60 + biz_end_m

    def _next_biz(dt: datetime) -> datetime:
        cur = dt.hour * 60 + dt.minute
        if dt.weekday() in biz_days:
            if biz_start_mins <= cur < biz_end_mins:
                return dt
            if cur < biz_start_mins:
                return dt.replace(hour=biz_start_h, minute=biz_start_m, second=0, microsecond=0)
        nxt = (dt + timedelta(days=1)).replace(
            hour=biz_start_h, minute=biz_start_m, second=0, microsecond=0
        )
        for _ in range(7):
            if nxt.weekday() in biz_days:
                return nxt
            nxt += timedelta(days=1)
        return nxt

    dt = _next_biz(local_dt)
    remaining = minutes
    while remaining > 0:
        mins_to_eod = biz_end_mins - (dt.hour * 60 + dt.minute)
        if remaining <= mins_to_eod:
            return dt + timedelta(minutes=remaining)
        remaining -= mins_to_eod
        nxt = (dt + timedelta(days=1)).replace(
            hour=biz_start_h, minute=biz_start_m, second=0, microsecond=0
        )
        for _ in range(7):
            if nxt.weekday() in biz_days:
                break
            nxt += timedelta(days=1)
        dt = nxt
    return dt


def _business_seconds_between(
    start: datetime, end: datetime,
    biz_days: set[int], biz_start_h: int, biz_start_m: int, biz_end_h: int, biz_end_m: int,
) -> int:
    """Business seconds in [start, end] (both tz-aware local). Weekends/off-hours count 0."""
    if end <= start:
        return 0
    total = 0
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    while day.date() <= end.date():
        if day.weekday() in biz_days:
            win_lo = day.replace(hour=biz_start_h, minute=biz_start_m, second=0, microsecond=0)
            win_hi = day.replace(hour=biz_end_h, minute=biz_end_m, second=0, microsecond=0)
            lo = max(win_lo, start)
            hi = min(win_hi, end)
            if hi > lo:
                total += int((hi - lo).total_seconds())
        day += timedelta(days=1)
    return total


async def _elapsed_sla_seconds(start_utc: datetime, end_utc: datetime, session: AsyncSession) -> int:
    """
    SLA-clock seconds between two naive-UTC instants. Equals wall-clock time when
    business hours are off; when on, counts only time inside working hours/days
    (so a pause over a weekend costs ~0 SLA time).
    """
    if end_utc <= start_utc:
        return 0
    from app.services.settings_service import get_setting

    enabled = (await get_setting("business_hours_enabled", session, default="false")) == "true"
    wall = int((end_utc - start_utc).total_seconds())
    if not enabled:
        return wall

    tz_name = await get_setting("timezone", session, default="UTC")
    try:
        biz_start_h, biz_start_m = (int(x) for x in (await get_setting("business_hours_start", session, default="09:00")).split(":"))
        biz_end_h, biz_end_m = (int(x) for x in (await get_setting("business_hours_end", session, default="17:00")).split(":"))
        biz_days = {int(d.strip()) for d in (await get_setting("business_days", session, default="0,1,2,3,4")).split(",") if d.strip()}
    except (ValueError, AttributeError):
        return wall
    if not biz_days or (biz_end_h * 60 + biz_end_m) <= (biz_start_h * 60 + biz_start_m):
        return wall

    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("UTC")
    s = (start_utc if start_utc.tzinfo else start_utc.replace(tzinfo=timezone.utc)).astimezone(tz)
    e = (end_utc if end_utc.tzinfo else end_utc.replace(tzinfo=timezone.utc)).astimezone(tz)
    return _business_seconds_between(s, e, biz_days, biz_start_h, biz_start_m, biz_end_h, biz_end_m)


async def compute_sla_deadline(
    start_utc: datetime,
    minutes_to_add: int,
    session: AsyncSession,
) -> datetime:
    """
    Compute an SLA deadline from start_utc plus minutes_to_add.
    If business hours are enabled in app_settings, only counts time within
    configured working hours/days. Returns a naive UTC datetime.
    """
    from app.services.settings_service import get_setting

    enabled = (await get_setting("business_hours_enabled", session, default="false")) == "true"
    if not enabled:
        return start_utc + timedelta(minutes=minutes_to_add)

    tz_name = await get_setting("timezone", session, default="UTC")
    biz_start_str = await get_setting("business_hours_start", session, default="09:00")
    biz_end_str = await get_setting("business_hours_end", session, default="17:00")
    biz_days_str = await get_setting("business_days", session, default="0,1,2,3,4")

    try:
        biz_start_h, biz_start_m = (int(x) for x in biz_start_str.split(":"))
        biz_end_h, biz_end_m = (int(x) for x in biz_end_str.split(":"))
        biz_days: set[int] = {int(d.strip()) for d in biz_days_str.split(",") if d.strip()}
    except (ValueError, AttributeError):
        return start_utc + timedelta(minutes=minutes_to_add)

    if not biz_days or (biz_end_h * 60 + biz_end_m) <= (biz_start_h * 60 + biz_start_m):
        return start_utc + timedelta(minutes=minutes_to_add)

    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("UTC")

    aware_utc = start_utc if start_utc.tzinfo else start_utc.replace(tzinfo=timezone.utc)
    local_end = _add_business_minutes(
        aware_utc.astimezone(tz),
        minutes_to_add,
        biz_days, biz_start_h, biz_start_m, biz_end_h, biz_end_m,
    )
    return local_end.astimezone(timezone.utc).replace(tzinfo=None)


# ── Status transitions & the SLA clock ────────────────────────────────────────
#
# The SLA clock runs only while a ticket is being worked on. It stops when the
# ticket enters a status that pauses the SLA (e.g. Pending user) or a
# resolved/closed status, and resumes when it goes back to an active status —
# so neither waiting on the requester nor the time a ticket sat closed before
# being reopened counts against its SLA.
#
#   running → stopped   sla_paused_at = now; the outcome is settled: if the
#                       deadline already passed, sla_breached = True (the
#                       minute-by-minute checker could otherwise miss a ticket
#                       resolved right after its deadline).
#   stopped → stopped   nothing (Pending → Resolved, Resolved → Closed): the
#                       clock is still stopped since the first stop.
#   stopped → running   the stopped time is added to sla_paused_seconds and the
#                       remaining budget of each open deadline (resolution and,
#                       until the first reply, first response) is walked forward
#                       from now; their warnings can fire again.
#
# A resolved ticket's SLA outcome is therefore simply `not sla_breached`.


async def _status_configs(session: AsyncSession) -> dict[str, TicketStatusConfig]:
    rows = (await session.execute(select(TicketStatusConfig))).scalars().all()
    return {c.name: c for c in rows}


def _is_resolved(name: str, cfgs: dict[str, TicketStatusConfig]) -> bool:
    cfg = cfgs.get(name)
    return cfg.is_resolved_state if cfg else name in ("resolved", "closed")


def _stops_clock(name: str, cfgs: dict[str, TicketStatusConfig]) -> bool:
    cfg = cfgs.get(name)
    return bool(cfg and cfg.pauses_sla) or _is_resolved(name, cfgs)


def _settle_breach(ticket: Ticket, at: datetime, session: AsyncSession) -> None:
    """Record the breach now if the deadline passed while the clock ran."""
    if ticket.sla_deadline is not None and not ticket.sla_breached and at > ticket.sla_deadline:
        ticket.sla_breached = True
        session.add(TicketHistory(
            ticket_id=ticket.id, actor_id=None, field_changed="sla_breached",
            old_value="false", new_value="true",
        ))


async def _remaining_from(paused_at: datetime, deadline: datetime, now: datetime, session: AsyncSession) -> datetime:
    """Move a deadline that was frozen at paused_at so its remaining SLA-clock
    budget starts again from now. Already-passed deadlines stay where they are."""
    if deadline <= paused_at:
        return deadline
    remaining = await _elapsed_sla_seconds(paused_at, deadline, session)
    return await compute_sla_deadline(now, remaining / 60, session)


async def transition_status(
    ticket: Ticket, new_status: str, session: AsyncSession, *, actor_id: int | None = None,
) -> int | None:
    """
    The single place a ticket changes status: sets ticket.status, maintains
    resolved_at (the latest resolution), and runs the SLA clock (see above).
    Call it *instead of* assigning ticket.status. Mutates; caller commits.

    Reopening also removes a duplicate link, whichever way it happens (the
    Reopen button, a status change, a reply from the web, Slack or email):
    a reopened ticket is live again, so it no longer points elsewhere. That
    change is recorded in the history under actor_id (None: the requester or
    the system). Returns the ticket id it was a duplicate of, if removed.
    """
    if ticket.status == new_status:
        return None
    cfgs = await _status_configs(session)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    was_resolved = _is_resolved(ticket.status, cfgs)
    now_resolved = _is_resolved(new_status, cfgs)
    stops = _stops_clock(new_status, cfgs)

    ticket.status = new_status
    # Only true while the ticket stays as its requester left it (or moves on
    # to closed); the App Home handler sets it again after calling this
    if not (was_resolved and now_resolved):
        ticket.resolved_by_requester = False

    removed_duplicate = None
    if now_resolved and not was_resolved:
        ticket.resolved_at = now
    elif was_resolved and not now_resolved:
        ticket.resolved_at = None
        if ticket.duplicate_of_id is not None:
            removed_duplicate = ticket.duplicate_of_id
            ticket.duplicate_of_id = None
            session.add(TicketHistory(
                ticket_id=ticket.id, actor_id=actor_id, field_changed="duplicate_of",
                old_value=f"TKT-{removed_duplicate:04d}", new_value=None, created_at=now,
            ))

    running = ticket.sla_paused_at is None
    if stops and running:
        ticket.sla_paused_at = now
        _settle_breach(ticket, now, session)
    elif not stops and not running:
        paused_at = ticket.sla_paused_at
        ticket.sla_paused_seconds = (ticket.sla_paused_seconds or 0) + await _elapsed_sla_seconds(paused_at, now, session)
        ticket.sla_paused_at = None
        if ticket.sla_deadline is not None:
            moved = await _remaining_from(paused_at, ticket.sla_deadline, now, session)
            if moved != ticket.sla_deadline:
                ticket.sla_deadline = moved
                ticket.sla_breach_warned_at = None
        if ticket.first_response_deadline is not None and ticket.first_responded_at is None:
            moved = await _remaining_from(paused_at, ticket.first_response_deadline, now, session)
            if moved != ticket.first_response_deadline:
                ticket.first_response_deadline = moved
                ticket.first_response_warned_at = None
    return removed_duplicate


async def deadline_from_history(
    ticket: Ticket, budget_minutes: float, session: AsyncSession, *, frozen_at: datetime | None = None,
) -> datetime:
    return (await _replay(ticket, budget_minutes, session, frozen_at=frozen_at))[0]


async def _replay(
    ticket: Ticket, budget_minutes: float, session: AsyncSession, *, frozen_at: datetime | None = None,
) -> tuple[datetime, str]:
    """
    Where a deadline of `budget_minutes` of SLA-clock time from creation falls,
    replaying the ticket's status history: the clock runs only in statuses
    that don't stop it. If the budget isn't used up and the clock is stopped
    now, the deadline is frozen as if it resumed at the stop instant — the
    same shape transition_status walks forward on resume.

    frozen_at: status changes from then on are ignored — for a first-response
    deadline, the first response, after which transition_status no longer
    moves it.

    Used where the "consumed so far" shortcut can't apply — a first-response
    deadline after the first response, when only its position relative to
    that response matters — and by the repair and re-apply jobs. Unlike
    that shortcut it doesn't rely on sla_paused_at, which older resolved
    tickets may lack.

    Returns (deadline, state): "spent" — the budget ran out while the clock
    ran, before the last status change (the deadline is in the past);
    "running" — the clock runs now and the deadline is where it runs out;
    "stopped" — the clock is stopped with budget left (not breached).
    """
    cfgs = await _status_configs(session)
    rows = (await session.execute(
        select(TicketHistory.created_at, TicketHistory.old_value, TicketHistory.new_value)
        .where(TicketHistory.ticket_id == ticket.id, TicketHistory.field_changed == "status")
        .order_by(TicketHistory.created_at, TicketHistory.id)
    )).all()
    # (start, status) spans; the creation row (old_value null) sets the first status
    if rows and rows[0].old_value is None:
        initial = rows[0].new_value
        rows = rows[1:]
    else:
        initial = rows[0].old_value if rows else ticket.status
    if frozen_at is not None:
        rows = [r for r in rows if r.created_at < frozen_at]
    spans = [(ticket.created_at, initial)] + [(max(r.created_at, ticket.created_at), r.new_value) for r in rows]

    remaining = budget_minutes * 60
    stopped_since: datetime | None = None
    for i, (start, status) in enumerate(spans):
        end = spans[i + 1][0] if i + 1 < len(spans) else None
        if _stops_clock(status, cfgs):
            stopped_since = stopped_since or start
            if end is None:
                return await compute_sla_deadline(stopped_since, remaining / 60, session), "stopped"
            continue
        stopped_since = None
        if end is None:
            return await compute_sla_deadline(start, remaining / 60, session), "running"
        available = await _elapsed_sla_seconds(start, end, session)
        if available >= remaining:
            return await compute_sla_deadline(start, remaining / 60, session), "spent"
        remaining -= available
    raise AssertionError("unreachable: the last span always returns")


async def recompute_sla_for_policy(ticket: Ticket, policy, session: AsyncSession) -> None:
    """
    Re-target a ticket's deadlines after its priority (hence SLA policy)
    changed, as if the new policy had applied from creation: the SLA-clock
    time already consumed (creation → now, minus stopped time) is taken off
    the new budget and the rest is walked forward from the current clock
    position. Business-hours aware. The breach flag follows the new target —
    a downgrade can lift it, an upgrade can set it.

    The first-response deadline follows too, even once the first response
    is in: whether it was met is judged against the new policy, so it's
    rebuilt from the status history (see deadline_from_history). With no
    policy for the new priority, both deadlines go. Mutates; caller commits.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if policy is None:
        ticket.sla_policy_id = None
        ticket.sla_deadline = None
        ticket.sla_breached = False
        ticket.first_response_deadline = None
        ticket.first_response_warned_at = None
        return
    ticket.sla_policy_id = policy.id
    # Where the clock stands: now if running, the stop instant if stopped.
    ref = ticket.sla_paused_at or now
    consumed = max(0, await _elapsed_sla_seconds(ticket.created_at, ref, session) - (ticket.sla_paused_seconds or 0))

    async def _target(budget_minutes: int) -> datetime:
        left = budget_minutes * 60 - consumed
        if left <= 0:
            return ref + timedelta(seconds=left)  # already over: a past deadline
        return await compute_sla_deadline(ref, left / 60, session)

    ticket.sla_deadline = await _target(policy.resolution_minutes)
    ticket.sla_breached = ticket.sla_deadline < ref
    ticket.sla_breach_warned_at = None
    if ticket.first_responded_at is None:
        ticket.first_response_deadline = await _target(policy.first_response_minutes)
        ticket.first_response_warned_at = None
    else:
        ticket.first_response_deadline = await deadline_from_history(
            ticket, policy.first_response_minutes, session, frozen_at=ticket.first_responded_at,
        )


def _same_deadline(a: datetime | None, b: datetime | None) -> bool:
    """Equal up to rounding: the SLA clock counts whole seconds per status
    span, so a replay can land a few seconds off a stored deadline."""
    if a is None or b is None:
        return a is b
    return abs((a - b).total_seconds()) < 60


async def reapply_policy(policy, session: AsyncSession, *, actor_id: int | None = None) -> int:
    """
    After a policy's times are edited, re-target every ticket on it — open,
    resolved and closed — as if the new times had applied from creation.
    Deadlines and the breach flag are rebuilt from each ticket's status
    history (see _replay), so past outcomes and Reports follow the new
    targets. A breach flag that flips gets a history row. Warnings can fire
    again only for a deadline that moved. Returns how many tickets changed.
    Mutates; caller commits.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    tickets = (await session.execute(
        select(Ticket).where(Ticket.sla_policy_id == policy.id).order_by(Ticket.id)
    )).scalars().all()
    changed = 0
    for t in tickets:
        deadline, state = await _replay(t, policy.resolution_minutes, session)
        breached = state == "spent" or (state == "running" and deadline < now)
        fr_deadline = await deadline_from_history(
            t, policy.first_response_minutes, session, frozen_at=t.first_responded_at,
        )
        moved = not _same_deadline(deadline, t.sla_deadline)
        fr_moved = not _same_deadline(fr_deadline, t.first_response_deadline)
        if not (moved or fr_moved or breached != t.sla_breached):
            continue
        changed += 1
        if breached != t.sla_breached:
            session.add(TicketHistory(
                ticket_id=t.id, actor_id=actor_id, field_changed="sla_breached",
                old_value=str(t.sla_breached).lower(), new_value=str(breached).lower(), created_at=now,
            ))
            t.sla_breached = breached
        if moved:
            t.sla_deadline = deadline
            t.sla_breach_warned_at = None
        if fr_moved:
            t.first_response_deadline = fr_deadline
            t.first_response_warned_at = None
    return changed


# ── Repair: first-response deadlines left on the old policy ──────────────────
#
# Before recompute_sla_for_policy rebuilt the first-response deadline after the
# first response, changing a ticket's priority later left it on the old
# policy's deadline (so Reports kept counting "first response met/missed" by
# the old priority), and moving to a priority with no policy kept it entirely.

REPAIR_FR_MARKER = "repair_first_response_deadlines_v1"


async def repair_first_response_deadlines(session: AsyncSession, *, dry_run: bool = False) -> list[dict]:
    """
    Fix tickets affected by the bug above. Idempotent; only touches tickets
    whose priority changed after their first response (or that have no SLA
    policy but kept a first-response deadline). Returns what changed (or
    would change, with dry_run). Caller commits.
    """
    from app.models import SLAPolicy

    changed: list[dict] = []

    # 1. No policy, yet a first-response deadline survived
    orphans = (await session.execute(
        select(Ticket).where(
            Ticket.sla_policy_id.is_(None),
            Ticket.sla_deadline.is_(None),
            Ticket.first_response_deadline.isnot(None),
        )
    )).scalars().all()
    for t in orphans:
        changed.append({"ticket": t.display_id, "old": t.first_response_deadline, "new": None})
        if not dry_run:
            t.first_response_deadline = None
            t.first_response_warned_at = None

    # 2. Priority changed after the first response
    changed_after = (
        select(TicketHistory.id).where(
            TicketHistory.ticket_id == Ticket.id,
            TicketHistory.field_changed == "priority",
            TicketHistory.created_at > Ticket.first_responded_at,
        ).correlate(Ticket).exists()
    )
    rows = (await session.execute(
        select(Ticket, SLAPolicy)
        .join(SLAPolicy, SLAPolicy.id == Ticket.sla_policy_id)
        .where(Ticket.first_responded_at.isnot(None), changed_after)
        .order_by(Ticket.id)
    )).all()
    for t, policy in rows:
        new = await deadline_from_history(t, policy.first_response_minutes, session, frozen_at=t.first_responded_at)
        old = t.first_response_deadline
        if _same_deadline(new, old):
            continue
        changed.append({"ticket": t.display_id, "old": old, "new": new})
        if not dry_run:
            t.first_response_deadline = new
    return changed


async def run_startup_repairs() -> None:
    """Run each data repair once per instance (marked in app_settings), so
    deployed instances heal on their next start without anyone acting."""
    from app.services.settings_service import get_setting, set_setting

    async for session in get_session():
        try:
            if await get_setting(REPAIR_FR_MARKER, session, default="") == "done":
                return
            changed = await repair_first_response_deadlines(session)
            await set_setting(REPAIR_FR_MARKER, "done", session)
            await session.commit()
            logger.info("Repair: first-response deadline fixed on %d ticket(s)", len(changed))
        except Exception as exc:
            logger.error("Repair of first-response deadlines failed: %s", exc)
            await session.rollback()


# ── Scheduled breach-detection job ────────────────────────────────────────────


async def _check_sla_breaches() -> None:
    """
    Scheduled job: mark tickets whose SLA deadline has passed as breached.
    Runs every minute via APScheduler.
    Skips paused tickets and already-breached ones.
    Skips tickets in resolved/closed states (is_resolved_state=True).
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    async for session in get_session():
        try:
            # Resolved status names — breach detection doesn't apply to them
            resolved_result = await session.execute(
                select(TicketStatusConfig.name).where(
                    TicketStatusConfig.is_resolved_state == True  # noqa: E712
                )
            )
            resolved_names = [row[0] for row in resolved_result.all()]

            result = await session.execute(
                select(Ticket).where(
                    Ticket.sla_deadline.isnot(None),
                    Ticket.sla_breached == False,  # noqa: E712
                    Ticket.sla_paused_at.is_(None),
                    Ticket.status.not_in(resolved_names) if resolved_names else True,
                    Ticket.sla_deadline <= now,
                )
            )
            breached = result.scalars().all()

            if not breached:
                continue

            from app.services.notifications import notify, ticket_watchers
            for ticket in breached:
                ticket.sla_breached = True
                await notify(session, await ticket_watchers(session, ticket), ticket.id, "sla_breached")
                session.add(
                    TicketHistory(
                        ticket_id=ticket.id,
                        actor_id=None,
                        field_changed="sla_breached",
                        old_value="false",
                        new_value="true",
                    )
                )
                logger.warning("SLA breached: ticket %s (%s)", ticket.display_id, ticket.id)

            await session.commit()
            logger.info("SLA check: %d ticket(s) marked breached", len(breached))

        except Exception as exc:
            logger.error("SLA breach-check failed: %s", exc)
            await session.rollback()


# ── SLA warning job (15 min before breach) ────────────────────────────────────


async def _warn_sla_breaches() -> None:
    """
    Scheduled job: DM all technicians/admins with a Slack ID when a ticket is
    within 15 minutes of breaching SLA. Runs every minute. The
    sla_breach_warned_at timestamp prevents duplicate warnings.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    warn_before = timedelta(minutes=15)

    async for session in get_session():
        try:
            resolved_result = await session.execute(
                select(TicketStatusConfig.name).where(
                    TicketStatusConfig.is_resolved_state == True  # noqa: E712
                )
            )
            resolved_names = [row[0] for row in resolved_result.all()]

            result = await session.execute(
                select(Ticket).where(
                    Ticket.sla_deadline.isnot(None),
                    Ticket.sla_breached == False,  # noqa: E712
                    Ticket.sla_breach_warned_at.is_(None),
                    Ticket.sla_paused_at.is_(None),
                    Ticket.status.not_in(resolved_names) if resolved_names else True,
                    Ticket.sla_deadline > now,
                    Ticket.sla_deadline <= now + warn_before,
                )
            )
            tickets = result.scalars().all()

            from app.slack.service import post_sla_warning_to_technicians
            from app.services.notifications import notify, ticket_watchers

            for ticket in tickets:
                await post_sla_warning_to_technicians(ticket, session, kind="sla")
                await notify(session, await ticket_watchers(session, ticket), ticket.id, "sla_warning")
                ticket.sla_breach_warned_at = now
                session.add(ticket)
                logger.info("SLA warning sent for ticket %s", ticket.display_id)

            # ── First-response deadline warnings ──────────────────────────────
            fr_result = await session.execute(
                select(Ticket).where(
                    Ticket.first_response_deadline.isnot(None),
                    Ticket.first_responded_at.is_(None),
                    Ticket.first_response_warned_at.is_(None),
                    Ticket.sla_paused_at.is_(None),
                    Ticket.status.not_in(resolved_names) if resolved_names else True,
                    Ticket.first_response_deadline > now,
                    Ticket.first_response_deadline <= now + warn_before,
                )
            )
            fr_tickets = fr_result.scalars().all()

            for ticket in fr_tickets:
                await post_sla_warning_to_technicians(ticket, session, kind="first_response")
                await notify(session, await ticket_watchers(session, ticket), ticket.id, "first_response_warning")
                ticket.first_response_warned_at = now
                session.add(ticket)
                logger.info("First-response warning sent for ticket %s", ticket.display_id)

            if tickets or fr_tickets:
                await session.commit()

        except Exception as exc:
            logger.error("SLA warning job failed: %s", exc)
            await session.rollback()



# ── CSAT auto-close job ───────────────────────────────────────────────────────


async def _auto_close_resolved() -> None:
    """
    Scheduled job: close tickets that have been in a sends_csat=True status
    for longer than csat_auto_close_days with no CSAT response.
    Runs every hour.
    """
    from app.models.ticket_csat import TicketCSAT
    from app.services.settings_service import get_setting

    async for session in get_session():
        try:
            days_str = await get_setting("csat_auto_close_days", session, default="7")
            try:
                days = int(days_str)
            except (ValueError, TypeError):
                days = 7

            cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)

            csat_status_result = await session.execute(
                select(TicketStatusConfig.name).where(
                    TicketStatusConfig.sends_csat == True,  # noqa: E712
                    TicketStatusConfig.is_archived == False,  # noqa: E712
                )
            )
            csat_statuses = [r[0] for r in csat_status_result.all()]
            if not csat_statuses:
                return

            # Lookup the terminal close status (resolved, no CSAT) dynamically.
            # Ordered by sort_order so this picks the same status as
            # close_without_survey when several no-survey resolved states exist.
            close_cfg_result = await session.execute(
                select(TicketStatusConfig).where(
                    TicketStatusConfig.is_resolved_state == True,  # noqa: E712
                    TicketStatusConfig.sends_csat == False,  # noqa: E712
                    TicketStatusConfig.is_archived == False,  # noqa: E712
                ).order_by(TicketStatusConfig.sort_order).limit(1)
            )
            close_cfg = close_cfg_result.scalar_one_or_none()
            close_status = close_cfg.name if close_cfg else "closed"

            # Only skip tickets with a CSAT response AFTER the most recent resolve.
            # A ticket may have older CSAT rows from prior resolve cycles (multi-round).
            answered_after_resolve = (
                select(TicketCSAT.ticket_id)
                .where(
                    TicketCSAT.ticket_id == Ticket.id,
                    TicketCSAT.responded_at >= Ticket.resolved_at,
                )
                .correlate(Ticket)
                .exists()
            )
            result = await session.execute(
                select(Ticket).where(
                    Ticket.status.in_(csat_statuses),
                    Ticket.resolved_at.isnot(None),
                    Ticket.resolved_at <= cutoff,
                    ~answered_after_resolve,
                )
            )
            tickets = result.scalars().all()
            if not tickets:
                return

            now = datetime.now(timezone.utc).replace(tzinfo=None)
            for ticket in tickets:
                old_status = ticket.status
                await transition_status(ticket, close_status, session)
                ticket.updated_at = now
                session.add(
                    TicketHistory(
                        ticket_id=ticket.id,
                        actor_id=None,
                        field_changed="status",
                        old_value=old_status,
                        new_value=close_status,
                        created_at=now,
                    )
                )
                logger.info(
                    "Auto-closed ticket %s (no CSAT response after %d days)",
                    ticket.display_id,
                    days,
                )

            await session.commit()

        except Exception as exc:
            logger.error("CSAT auto-close job failed: %s", exc)
            await session.rollback()


# ── Scheduler lifecycle ────────────────────────────────────────────────────────


_scheduler: AsyncIOScheduler | None = None


def start_scheduler() -> None:
    global _scheduler
    _scheduler = AsyncIOScheduler(timezone="UTC")
    _scheduler.add_job(
        _check_sla_breaches,
        trigger="interval",
        minutes=1,
        id="sla_breach_check",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.add_job(
        _warn_sla_breaches,
        trigger="interval",
        minutes=1,
        id="sla_breach_warn",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.add_job(
        _auto_close_resolved,
        trigger="interval",
        hours=1,
        id="csat_auto_close",
        max_instances=1,
        coalesce=True,
    )
    # Email channel: read the connected mailbox, send queued mail. Both
    # no-op while no mailbox is connected.
    from app.email.inbound import poll_mailbox
    from app.email.outbox import send_due
    _scheduler.add_job(
        poll_mailbox,
        trigger="interval",
        seconds=30,
        id="email_poll",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.add_job(
        send_due,
        trigger="interval",
        seconds=10,
        id="email_send",
        max_instances=1,
        coalesce=True,
    )
    # AI Assistant: triage note on new tickets (no-op while the Assistant is off)
    from app.ai.triage import run_pending_triage
    _scheduler.add_job(
        run_pending_triage,
        trigger="interval",
        seconds=20,
        id="ai_triage",
        max_instances=1,
        coalesce=True,
    )
    # Ask: label tickets (topic, fit, fix) and merge duplicate topics
    # (no-ops while the Assistant is off)
    from app.ai.labels import run_pending_labels, run_topic_merge
    _scheduler.add_job(
        run_pending_labels,
        trigger="interval",
        seconds=60,
        id="ask_labels",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.add_job(
        run_topic_merge,
        trigger="interval",
        hours=6,
        id="ask_topic_merge",
        max_instances=1,
        coalesce=True,
    )
    from app.auth.jwt import prune_revoked_tokens
    _scheduler.add_job(
        prune_revoked_tokens,
        trigger="interval",
        hours=1,
        id="prune_revoked_tokens",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.start()
    logger.info("SLA scheduler started — breach check + 15-min warning every 60 s")


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("SLA scheduler stopped")
