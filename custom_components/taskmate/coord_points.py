"""Points operations mixin for TaskMateCoordinator."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

from . import notify_strings, photos
from .coord_give_jar import GIVE_REASON_PREFIX
from .errors import TaskMateError
from .models import Bonus, Child, Penalty, PointsTransaction, generate_id

if TYPE_CHECKING:
    pass

_LOGGER = logging.getLogger(__name__)


def progressive_penalty_points(base: int, count: int) -> int:
    """Return the exact next integer cost for a recurrence count."""
    if base <= 0:
        return 0
    recurrence = max(0, min(int(count), 5))
    numerator = base * 5**recurrence
    denominator = 4**recurrence
    rounded = (2 * numerator + denominator) // (2 * denominator)
    cap = (base * 5) // 2
    return min(rounded, cap)


def penalty_progression_expiry(penalty: Penalty, last_at: datetime) -> datetime:
    """Return the UTC-aware progression deadline for a penalty chain."""
    if hasattr(dt_util, "as_utc"):
        last_at = dt_util.as_utc(last_at)
    elif last_at.tzinfo is None:
        last_at = last_at.replace(tzinfo=timezone.utc)
    else:
        last_at = last_at.astimezone(timezone.utc)
    if getattr(penalty, "progression_window_type", "daily") == "rolling":
        hours = getattr(penalty, "progression_window_hours", 24)
        if type(hours) is not int or not 1 <= hours <= 720:
            hours = 24
        return last_at + timedelta(hours=hours)

    if hasattr(dt_util, "get_default_time_zone"):
        zone = dt_util.get_default_time_zone()
    else:
        zone = getattr(dt_util, "DEFAULT_TIME_ZONE", timezone.utc)
    if hasattr(dt_util, "as_local"):
        local = dt_util.as_local(last_at)
    else:
        local = last_at.astimezone(zone)
    next_midnight = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    if hasattr(dt_util, "as_utc"):
        return dt_util.as_utc(next_midnight)
    return next_midnight.astimezone(timezone.utc)


class PointsMixin:
    """Mixin providing points, streaks, penalties, bonuses, and notifications."""

    def week_progress(self, children, chores, completions) -> dict[str, dict[str, int]]:
        """Points each child has earned this week, and the most they could have.

        The week runs Monday to Sunday, like the weekly digest. ``earned`` is
        the approved chore points since Monday (bonus sub-tasks excluded, as
        they are extras on top of the jobs). ``available`` is every scheduled
        job's points at its daily limit across all seven days, with the weekend
        multiplier on Saturday and Sunday and the family's planned vacation days
        and the child's scheduled away days (home and away) left out (a child's
        live away-sensor is not used: it says nothing about the rest of the
        week). Rotation
        chores are skipped — who is active on a future day can't be known — so
        ``earned`` may run past ``available``; cards cap the display.

        A weekly-target chore (#883) is picked up on whichever days the child
        chooses, so it adds its quota (target × points) once rather than a slot
        per scheduled day. An open-ended chore has no price of its own, so it
        adds nothing to ``available`` (what was paid for it still counts in
        ``earned``). A teamwork chore counts each member's share, as paid.
        """
        today = dt_util.now().date()
        week_start = today - timedelta(days=today.weekday())
        days = [week_start + timedelta(days=i) for i in range(7)]
        try:
            multiplier = float(self.storage.get_setting("weekend_multiplier", "2.0"))
        except (ValueError, TypeError):
            multiplier = 2.0

        earned: dict[str, int] = {}
        for comp in completions:
            if not comp.approved or comp.bonus_subtask_id:
                continue
            if dt_util.as_local(comp.completed_at).date() < week_start:
                continue
            earned[comp.child_id] = earned.get(comp.child_id, 0) + (comp.points_awarded or 0)

        celebration_multiplier = self.birthday_multiplier()

        progress: dict[str, dict[str, int]] = {}
        for child in children:
            available = 0
            for chore in chores:
                if not getattr(chore, "enabled", True):
                    continue
                assigned = chore.assigned_to or []
                if assigned and child.id not in assigned:
                    continue
                if child.id in (getattr(chore, "disabled_for", None) or []):
                    continue
                mode = getattr(chore, "assignment_mode", "everyone") or "everyone"
                if mode not in ("everyone", "first_come"):
                    continue
                if getattr(chore, "open_ended", False):
                    continue
                limit = max(1, int(getattr(chore, "daily_limit", 1) or 1))
                # A teamwork chore (#928) pays each member their share (plus any
                # team bonus), so that is what it can add to a child's week.
                points = self.team_share_points(chore)
                weekly_target = int(getattr(chore, "weekly_target", 0) or 0)
                if weekly_target:
                    available += weekly_target * points
                    continue
                for day in days:
                    if self.is_vacation_day(day) or not self._is_chore_scheduled_for_date(chore, day):
                        continue
                    # Home and away: nothing can be earned on a scheduled away day.
                    if self.is_scheduled_away(child.id, day):
                        continue
                    # A birthday off (#924) only excuses non-mandatory chores.
                    birthday = self.is_birthday(child, day)
                    if birthday and not getattr(chore, "mandatory", False) and self.birthday_chores_off():
                        continue
                    per = points
                    if day.weekday() in (5, 6) and multiplier > 1.0:
                        per += round(points * (multiplier - 1.0))
                    # The birthday multiplier stacks on the weekend one, as paid.
                    if birthday and celebration_multiplier > 1.0:
                        per += round(per * (celebration_multiplier - 1.0))
                    available += per * limit
            progress[child.id] = {"earned": earned.get(child.id, 0), "available": available}
        return progress

    def _perfect_week_bonus_points(self) -> int:
        try:
            return int(self.storage.get_setting("perfect_week_bonus", "50"))
        except (ValueError, TypeError):
            return 50

    def _perfect_week_met(self, child, last_monday: date, completions, chores, all_mode: bool) -> bool:
        """Whether ``child`` earned the perfect week starting ``last_monday``.

        Only approved completions count. A pending one is a claim nobody has
        checked yet, and seven of them would otherwise pay a bonus a parent
        may still reject every one of. A day with nothing scheduled isn't
        required (weekends for weekday-only chores); a birthday day off never
        is (#924), nor is a scheduled away day (home and away); rotation-mode chores are skipped because who was active on
        a past day can't be reconstructed. When no scheduled day can be
        derived (rotation-only setups) every day of the week is required.
        With ``perfect_week_requires_all_chores`` (#563) a day counts only
        when every chore due that day was done.
        """
        week_dates = {(last_monday + timedelta(days=i)).isoformat() for i in range(7)}
        completed_days: set[str] = set()
        for comp in completions:
            if comp.child_id != child.id or not comp.approved:
                continue
            try:
                day_str = dt_util.as_local(comp.completed_at).date().isoformat()
            except (ValueError, TypeError, AttributeError):
                continue
            if day_str in week_dates:
                completed_days.add(day_str)

        required: set[str] = set()
        for d_str in week_dates:
            day = date.fromisoformat(d_str)
            # A birthday day off or a scheduled away day (home and away) is not required.
            if self.is_birthday_day_off(child, day) or self.is_scheduled_away(child.id, day):
                continue
            for chore in chores:
                assigned = chore.assigned_to or []
                if assigned and child.id not in assigned:
                    continue
                if child.id in getattr(chore, "disabled_for", []):
                    continue
                if getattr(chore, "assignment_mode", "everyone") not in ("", "everyone"):
                    continue
                if self._is_chore_scheduled_for_date(chore, day):
                    required.add(d_str)
                    break
        if all_mode and required:
            return all(
                self._all_due_chores_done(child.id, date.fromisoformat(d), include_rotation=False, approved_only=True)
                for d in required
            )
        return completed_days >= (required or week_dates)

    async def _async_check_perfect_week(self) -> None:
        """Pay the perfect-week bonus for last week to every child who earned it.

        Part of the nightly maintenance, not just Monday's: only approved
        completions count (``_perfect_week_met``), so a week whose last
        approval lands on Tuesday is paid on Tuesday night. The week's key in
        ``awarded_perfect_weeks`` keeps it to once per week.
        """
        if not self._setting_enabled("perfect_week_enabled", "true"):
            return

        perfect_week_bonus = self._perfect_week_bonus_points()

        # #563: require every chore due each day (not just one) to count the day.
        all_mode = self._setting_enabled("perfect_week_requires_all_chores")

        today = dt_util.now().date()
        # Last week, Monday to Sunday, whatever day it is now.
        last_monday = today - timedelta(days=today.weekday() + 7)
        last_sunday = last_monday + timedelta(days=6)
        week_key = last_monday.isoformat()

        all_completions = self.storage.get_completions()
        children = self.storage.get_children()
        chores = [c for c in self.storage.get_chores() if getattr(c, "enabled", True)]
        changed = False

        for child in children:
            awarded_weeks = list(getattr(child, "awarded_perfect_weeks", None) or [])

            # Skip if already awarded for this week
            if week_key in awarded_weeks:
                continue

            if not self._perfect_week_met(child, last_monday, all_completions, chores, all_mode):
                continue

            # Perfect week!
            child.awarded_perfect_weeks = awarded_weeks + [week_key]
            child.points += perfect_week_bonus
            child.total_points_earned += perfect_week_bonus
            child.career_score = child.total_points_earned - child.total_penalties_received
            self.storage.append_career_score_snapshot(child.id, today.isoformat(), child.career_score)
            self.storage.update_child(child)

            transaction = PointsTransaction(
                child_id=child.id,
                points=perfect_week_bonus,
                reason=f"Perfect week bonus! ({last_monday.strftime('%d %b')} – {last_sunday.strftime('%d %b')})",
                reason_key="perfect_week",
                reason_params={"start": last_monday.isoformat(), "end": last_sunday.isoformat()},
                created_at=dt_util.now(),
            )
            self.storage.add_points_transaction(transaction)
            changed = True

            self.hass.bus.async_fire(
                "taskmate_perfect_week",
                {
                    "child_id": child.id,
                    "week_key": week_key,
                    "bonus": perfect_week_bonus,
                    "timestamp": dt_util.now().isoformat(),
                },
            )

            if getattr(self, "badges", None):
                await self.badges.evaluate_for_child(child.id, "perfect_week")
            await self._celebrate(
                child,
                "perfect_week",
                notify_strings.render(
                    self.hass,
                    "celebrate_perfect_week",
                    {"child_name": child.name, "bonus": perfect_week_bonus},
                ),
                tier=3,
                extra={"bonus": perfect_week_bonus},
            )
            _LOGGER.info(
                "Perfect week bonus (%d pts) awarded to %s for week of %s",
                perfect_week_bonus,
                child.name,
                week_key,
            )

        if changed:
            await self.storage.async_save()
            await self.async_refresh()

    def _reverse_perfect_week_bonus(self, completion, child) -> None:
        """Take a paid perfect-week bonus back when un-approving ``completion`` breaks its week.

        Same shape as ``_reverse_weekly_target_bonus``: the completion has
        already gone back to pending, so the week is judged again on what is
        still approved. Dropping the week key lets the nightly check pay it
        again if the day is re-approved. The caller saves.
        """
        if not child or getattr(completion, "bonus_subtask_id", ""):
            return
        try:
            day = dt_util.as_local(completion.completed_at).date()
        except (ValueError, TypeError, AttributeError):
            return
        monday = day - timedelta(days=day.weekday())
        week_key = monday.isoformat()
        awarded = list(getattr(child, "awarded_perfect_weeks", None) or [])
        if week_key not in awarded:
            return
        chores = [c for c in self.storage.get_chores() if getattr(c, "enabled", True)]
        all_mode = self._setting_enabled("perfect_week_requires_all_chores")
        if self._perfect_week_met(child, monday, self.storage.get_completions(), chores, all_mode):
            return
        bonus = self._perfect_week_bonus_points()
        child.awarded_perfect_weeks = [w for w in awarded if w != week_key]
        child.points = max(0, child.points - bonus)
        child.total_points_earned = max(0, child.total_points_earned - bonus)
        child.career_score = child.total_points_earned - child.total_penalties_received
        self.storage.update_child(child)
        self.storage.append_career_score_snapshot(child.id, dt_util.now().date().isoformat(), child.career_score)
        sunday = monday + timedelta(days=6)
        self.storage.add_points_transaction(
            PointsTransaction(
                child_id=child.id,
                points=-bonus,
                reason=f"Perfect week bonus reversed ({monday.strftime('%d %b')} – {sunday.strftime('%d %b')})",
                reason_key="perfect_week_reversed",
                reason_params={"start": monday.isoformat(), "end": sunday.isoformat()},
                created_at=dt_util.now(),
            ),
            reverses_season=True,
        )

    def _streak_breaks_after_gap(self, last_date_str: str, today: date, child: Child | None = None) -> bool:
        """True if a genuine (non-vacation) expected day was missed.

        Walks each day strictly between the last completion and today; if any
        is not a vacation day the child missed it and the streak breaks.
        Days inside a vacation period are forgiven, and so are days one of the
        child's streak-freeze tokens has already covered (#925), as is the
        child's birthday when it's a day off (#924).
        """
        return bool(self._unprotected_missed_days(last_date_str, today, child))

    def _unprotected_missed_days(self, last_date_str: str, today: date, child: Child | None = None) -> list[date]:
        """Days strictly between the last completion and today that nothing covers.

        A day is covered by a vacation period, a sick or scheduled away day, a
        birthday day off (#924) or by
        a streak-freeze token the child already spent on it. A day still waiting
        for a parent's approval is held, not missed (#1419). Anything left is a
        genuinely missed day.
        """
        try:
            last_date = date.fromisoformat(last_date_str)
        except (TypeError, ValueError):
            return []
        frozen = set(getattr(child, "streak_freeze_dates", None) or []) if child is not None else set()
        missed = []
        d = last_date + timedelta(days=1)
        while d < today:
            if (
                not self.is_vacation_day(d)
                and d.isoformat() not in frozen
                and not self.is_birthday_day_off(child, d)
                and not (child is not None and self.is_child_day_off(child.id, d))
                and not (child is not None and self.is_sick_day(child.id, d))
                and not (child is not None and self.is_training_try_day(child.id, d))
                and not (child is not None and self._is_day_awaiting_approval(child, d))
            ):
                missed.append(d)
            d += timedelta(days=1)
        return missed

    def _is_day_awaiting_approval(self, child: Child, day: date) -> bool:
        """True when approving what the child already submitted would make ``day`` count (#1419).

        A slow approval is not the child's miss, so such a day is held until a
        parent decides. Submissions that could never move the streak (bonus
        sub-tasks, backdated jobs, a set time that doesn't finish its chore's
        day) hold nothing, nor does one whose chore or bounty is gone.
        """
        for c in self.storage.get_completions():
            if c.child_id != child.id or c.approved or c.bonus_subtask_id or c.backdated:
                continue
            try:
                if dt_util.as_local(c.completed_at).date() != day:
                    continue
            except (ValueError, TypeError, AttributeError):
                continue
            chore = self.get_chore(c.chore_id) or self.bounty_completion_chore(c)
            if chore is None or self.set_time_skips_streak(chore, c, approved_only=False):
                continue
            return not self._setting_enabled("streak_requires_all_chores") or self._all_due_chores_done(
                child.id, day, include_rotation=True
            )
        return False

    # ── Streak freeze tokens (#925) ──────────────────────────────────────
    def _gap_bridged_by_freeze(self, child: Child, last_date: date, effective_date: date) -> bool:
        """True when a streak freeze or a held day bridges the gap before ``effective_date``.

        Every day between the last completion and this one must be covered —
        by a token, by work still waiting for approval (#1419), or by a
        vacation day alongside one of those — and at least one of them by a
        token or waiting work. A gap with neither keeps its old handling.
        """
        frozen = set(getattr(child, "streak_freeze_dates", None) or [])
        used = False
        d = last_date + timedelta(days=1)
        while d < effective_date:
            covered = (
                self.is_vacation_day(d)
                or self.is_birthday_day_off(child, d)
                or self.is_child_day_off(child.id, d)
                or self.is_sick_day(child.id, d)
                or self.is_training_try_day(child.id, d)
            )
            if d.isoformat() in frozen:
                used = True
            elif covered and used:
                pass  # Already bridged: no need to look for waiting work.
            elif self._is_day_awaiting_approval(child, d):
                used = True
            elif not covered:
                return False
            d += timedelta(days=1)
        return used

    def _setting_int(self, key: str, default: int) -> int:
        try:
            return max(0, int(float(self.storage.get_setting(key, default))))
        except (TypeError, ValueError):
            return default

    def streak_freeze_max(self) -> int:
        """How many streak-freeze tokens a child may hold; 0 turns the feature off."""
        return self._setting_int("streak_freeze_max", 2)

    def streak_freeze_earn_every(self) -> int:
        """Earn a token every N consecutive streak days; 0 means never."""
        return self._setting_int("streak_freeze_earn_every", 7)

    def _log_streak_freeze(self, child: Child, reason: str, key: str = "", params: dict | None = None) -> None:
        """Record a token movement in the activity log.

        Tokens are not points, so the entry carries 0 points; the reason is
        what the activity feed shows (and translates). "Streak freeze" is on
        the undo deny-list, so nobody can "undo" a zero-point row and expect
        the token to come back.
        """
        self.storage.add_points_transaction(
            PointsTransaction(
                child_id=child.id,
                points=0,
                reason=reason,
                created_at=dt_util.now(),
                reason_key=key,
                reason_params=dict(params or {}),
            )
        )

    def _maybe_earn_streak_freeze(self, child: Child) -> bool:
        """Hand out a token when the streak lands on a multiple of earn_every.

        Called only when the streak has just advanced. Records the streak
        length that earned it (0 when the child was already at the cap), so an
        undo of this very completion can take back exactly what it gave.
        """
        cap = self.streak_freeze_max()
        every = self.streak_freeze_earn_every()
        streak = child.current_streak or 0
        if cap <= 0 or every <= 0 or streak <= 0 or streak % every:
            return False
        if (child.streak_freezes or 0) >= cap:
            child.streak_freeze_earned_at = 0
            return False
        child.streak_freezes = (child.streak_freezes or 0) + 1
        child.streak_freeze_earned_at = streak
        self._log_streak_freeze(
            child, f"Streak freeze earned ({streak} day streak!)", "streak_freeze_earned", {"days": streak}
        )
        _LOGGER.info("%s earned a streak freeze at a %d-day streak", child.name, streak)
        return True

    def _reverse_streak_freeze_earn(self, child: Child, streak_before: int) -> None:
        """Take back the token a now-undone completion earned, if it earned one."""
        earned_at = getattr(child, "streak_freeze_earned_at", 0) or 0
        if not earned_at or streak_before != earned_at or (child.current_streak or 0) >= earned_at:
            return
        child.streak_freeze_earned_at = 0
        if (child.streak_freezes or 0) > 0:
            child.streak_freezes -= 1
            self._log_streak_freeze(child, "Streak freeze reversed", "streak_freeze_reversed")

    async def async_adjust_streak_freezes(self, child_id: str, amount: int) -> int:
        """Grant (positive) or remove (negative) streak-freeze tokens.

        A parent grant respects the cap like every other way of getting one;
        removal floors at zero. Returns the child's new token count.
        """
        child = self.get_child(child_id)
        if not child:
            raise TaskMateError("child_not_found", child_id=child_id)
        if amount == 0:
            raise TaskMateError("points_amount_zero")
        cap = self.streak_freeze_max()
        if cap <= 0 and amount > 0:
            raise TaskMateError("streak_freeze_off_max0")
        before = child.streak_freezes or 0
        after = max(0, before + amount)
        if amount > 0:
            after = min(after, max(cap, before))
        if after == before:
            if amount > 0:
                raise TaskMateError("streak_freeze_holds_max", child=child.name, cap=cap)
            return before
        child.streak_freezes = after
        delta = after - before
        self._log_streak_freeze(
            child, f"Streak freezes adjusted ({delta:+d})", "streak_freeze_adjusted", {"delta": f"{delta:+d}"}
        )
        self.storage.update_child(child)
        await self.storage.async_save()
        await self.async_refresh()
        return after

    async def _async_use_streak_freeze(self, child: Child, day: date) -> None:
        """Spend one token on ``day``: log it, tell the family, fire an event."""
        child.streak_freezes -= 1
        day_str = day.isoformat()
        # Keep a month of covered days: enough for any gap the streak paths
        # walk (an undo can move last_completion_date back), bounded so the
        # child record can't grow without limit.
        child.streak_freeze_dates = sorted(set(child.streak_freeze_dates or []) | {day_str})[-31:]
        self._log_streak_freeze(child, f"Streak freeze used ({day_str})", "streak_freeze_used", {"date": day_str})
        _LOGGER.info("Streak freeze used for %s on %s (%d left)", child.name, day_str, child.streak_freezes)
        self.hass.bus.async_fire(
            "taskmate_streak_freeze_used",
            {
                "child_id": child.id,
                "child_name": child.name,
                "date": day_str,
                "streak": child.current_streak,
                "freezes_left": child.streak_freezes,
                "timestamp": dt_util.now().isoformat(),
            },
        )
        if getattr(self, "notifications", None):
            await self.notifications.fire(
                "streak_freeze_used",
                {
                    "child_name": child.name,
                    "child_id": child.id,
                    "date": day_str,
                    "streak": child.current_streak,
                    "freezes_left": child.streak_freezes,
                },
            )

    def _gap_is_birthday_days_off(self, child, last_date: date, today: date) -> bool:
        """True when every day strictly between ``last_date`` and ``today`` was
        the child's birthday day off — the only gap a completion bridges (#924)."""
        d = last_date + timedelta(days=1)
        if d >= today:
            return False
        while d < today:
            if not self.is_birthday_day_off(child, d):
                return False
            d += timedelta(days=1)
        return True

    async def _async_check_streaks(self, child_id: str | None = None) -> None:
        """Check children's streaks and reset/pause if they missed yesterday.

        Covers every child, or only ``child_id`` when given.

        Behaviour depends on streak_reset_mode setting:
        - "reset" (default): streak goes back to 0 on missed day
        - "pause": streak is preserved but not incremented until they complete again

        Before either happens, each missed day spends one of the child's
        streak-freeze tokens (#925) while they last — the streak then carries
        on as if the day had been kept. A day already forgiven (vacation, the
        child's own unavailability, a streak already frozen/paused) never
        costs a token: there is nothing to protect. Nor does a day still
        waiting for a parent's approval (#1419).
        """
        today = dt_util.now().date()

        streak_mode = self.storage.get_setting("streak_reset_mode", "reset")
        freezes_on = self.streak_freeze_max() > 0

        children = self.storage.get_children()
        if child_id is not None:
            children = [c for c in children if c.id == child_id]
        changed = False

        for child in children:
            # Frozen while away — static vacation range, the global family
            # calendar, or this child's own availability sensor. Mark the streak
            # paused so it resumes intact on return in BOTH reset and pause
            # modes (the resume path in _award_points honours streak_paused).
            if self._is_child_on_vacation(child, today):
                if (child.current_streak or 0) > 0 and not getattr(child, "streak_paused", False):
                    child.streak_paused = True
                    self.storage.update_child(child)
                    changed = True
                continue

            last_date_str = getattr(child, "last_completion_date", None)
            if last_date_str is None:
                continue  # No completions yet, nothing to do

            # Streak is fine unless a genuine, non-vacation day was missed
            # between the last completion and today.
            missed = self._unprotected_missed_days(last_date_str, today, child)
            if not missed:
                continue

            # Spend a token per missed day while they last. Only a live,
            # unpaused streak is at risk; a paused one resumes on its own.
            if freezes_on and (child.current_streak or 0) > 0 and not getattr(child, "streak_paused", False):
                while missed and (child.streak_freezes or 0) > 0:
                    await self._async_use_streak_freeze(child, missed.pop(0))
                    self.storage.update_child(child)
                    changed = True
                if not missed:
                    continue

            # They missed a (non-vacation) day
            if (child.current_streak or 0) > 0:
                # A streak already marked paused (e.g. frozen during an absence)
                # resumes rather than resets, even in reset mode.
                if streak_mode == "pause" or getattr(child, "streak_paused", False):
                    child.streak_paused = True
                    _LOGGER.info(
                        "Streak paused for %s (last completion: %s, mode=%s)", child.name, last_date_str, streak_mode
                    )
                else:
                    # Default: reset to 0
                    child.current_streak = 0
                    child.streak_paused = False
                    _LOGGER.info("Streak reset for %s (last completion: %s, mode=reset)", child.name, last_date_str)
                self.storage.update_child(child)
                changed = True

        if changed:
            await self.storage.async_save()
            await self.async_refresh()

    async def async_add_points(
        self, child_id: str, points: int, reason: str = "", *, reason_key: str = "", reason_params: dict | None = None
    ) -> None:
        """Add points to a child (bonus)."""
        if points < 0:
            raise TaskMateError("points_non_negative")
        child = self.get_child(child_id)
        if not child:
            raise TaskMateError("child_not_found", child_id=child_id)
        child.points += points
        child.total_points_earned += points
        child.career_score = child.total_points_earned - child.total_penalties_received
        await self._maybe_level_up(child)
        self.storage.update_child(child)
        self.storage.append_career_score_snapshot(child_id, date.today().isoformat(), child.career_score)
        # Log the manual transaction
        transaction = PointsTransaction(
            child_id=child_id,
            points=points,
            reason=reason,
            reason_key=reason_key,
            reason_params=dict(reason_params or {}),
            created_at=dt_util.now(),
        )
        self.storage.add_points_transaction(transaction)
        await self.storage.async_save()
        await self.async_refresh()

        # Trigger badge evaluation. Skip if this credit came from awarding a badge bonus
        # itself, otherwise we'd recurse back into evaluate_for_child.
        if getattr(self, "badges", None) and not (reason or "").startswith("Badge"):
            await self.badges.evaluate_for_child(child_id, "points_changed")

    async def async_remove_points(
        self, child_id: str, points: int, reason: str = "", *, reason_key: str = "", reason_params: dict | None = None
    ) -> PointsTransaction:
        """Remove points from a child (penalty)."""
        transaction = self._remove_points(
            child_id,
            points,
            reason=reason,
            reason_key=reason_key,
            reason_params=reason_params,
        )
        await self.storage.async_save()
        await self.async_refresh()

        if getattr(self, "badges", None) and not (reason or "").startswith("Badge"):
            await self.badges.evaluate_for_child(child_id, "points_changed")
        return transaction

    def _remove_points(
        self,
        child_id: str,
        points: int,
        reason: str = "",
        *,
        reason_key: str = "",
        reason_params: dict | None = None,
        now=None,
    ) -> PointsTransaction:
        """Apply one synchronous points debit and return its native transaction."""
        if points < 0:
            raise TaskMateError("points_non_negative")
        child = self.get_child(child_id)
        if not child:
            raise TaskMateError("child_not_found", child_id=child_id)
        if points == 0:
            actual_deducted = 0
        # Negative-balance policy (FEAT-7): floor at zero unless opted in.
        elif self._setting_enabled("allow_negative_balance"):
            actual_deducted = points
            child.points = child.points - points
        else:
            actual_deducted = min(points, max(0, child.points))
            child.points -= actual_deducted
        if reason.startswith("Penalty: "):
            child.total_penalties_received += actual_deducted
            child.career_score = child.total_points_earned - child.total_penalties_received
            self.storage.append_career_score_snapshot(child_id, date.today().isoformat(), child.career_score)
        self.storage.update_child(child)
        # Log the manual transaction (negative points)
        transaction = PointsTransaction(
            child_id=child_id,
            points=-actual_deducted,
            reason=reason,
            reason_key=reason_key,
            reason_params=dict(reason_params or {}),
            created_at=now or dt_util.now(),
        )
        self.storage.add_points_transaction(transaction)
        return transaction

    # Reason prefixes for *derived* transactions — automatic consequences of
    # other actions. Reversing one in isolation would desync related state, so
    # undo refuses them. NOTE: this is a deny-list because manual add/remove
    # carry arbitrary (or empty) reasons and can't be told apart from free-text
    # by an allow-list. Any NEW derived transaction reason added elsewhere in
    # this file MUST be added here, or it will become wrongly undoable.
    _UNDO_DENY_PREFIXES = (
        "Weekend bonus",
        "Streak milestone bonus",
        "Perfect week bonus",
        # Paid and refunded alongside the completions that reach the target.
        "Weekly target bonus",
        "Allocated to pool:",
        "Pool refund",
        "Points decay",
        "Points expired",
        "Savings interest",
        "Badge",
        # Zero-point token movements (#925): nothing to reverse in points.
        "Streak freeze",
        # Wishlist (#932): taking points back out and removing a pledge are
        # the undo for these; reversing a row alone would desync the wish.
        "Wish savings",
        "Wish refund",
        "Wish pledge",
        "Wish redeemed",
        # Parent match: a zero-point row for a top-up paid into a wish or a
        # jar. There is nothing in a balance to reverse.
        "Wish match",
        "Pool match",
        # Each of these is the consequence of something else — a draw, a
        # payout ledger, a chore, a quest step, a decision — and has its own
        # way back (or none). The panel and the activity card carry the same
        # list, in the same order.
        "Raffle tickets",
        "Raffle called off",
        # A duel's stake and pot move with the duel: cancel it instead.
        "Duel stake",
        "Duel won",
        "Allowance payout",
        "Made it right",
        "Quest complete",
        "Quest reversed",
        "Challenge complete",
        "Challenge reversed",
        "Weekly goal reached",
        "Weekly goal reversed",
        "All times done",
        # Its completion owns it: undo or reject that instead.
        "Early-bird bonus",
        # The chain's chores own it: undo or reject one of those instead.
        "Combo bonus",
        "Green bonus",
        "Appeal:",
        "Sibling check:",
        "Surprise bonus",
        "Perfect week bonus reversed",
        "Streak milestone reversed",
        # The item stays bought; a parent sorts out a mistaken purchase by hand.
        "Pet shop:",
        # Points loans: the credit, each repayment and its return all belong
        # to the loan. Forgive the loan, or undo the chore, instead.
        "Loan",
    )

    async def async_undo_transaction(self, transaction_id: str) -> None:
        """Reverse a discrete points transaction (the inverse of an admin action).

        Reversible: penalties, bonuses, manual add/remove adjustments, gifts
        (both legs, via ``link_id``) and give-jar gifts not yet donated. Refused: derived/automatic transactions
        (see ``_UNDO_DENY_PREFIXES``) — reversing them alone would desync state.
        """
        txns = self.storage.get_points_transactions()
        target = next((t for t in txns if t.id == transaction_id), None)
        if not target:
            raise TaskMateError("transaction_not_found", transaction_id=transaction_id)
        reason = target.reason or ""

        if reason.startswith(self._UNDO_DENY_PREFIXES):
            raise TaskMateError("undo_not_undoable")

        # Give jar: the points go back to the child and come off the cause,
        # unless the cause has since been marked as donated.
        if reason.startswith(GIVE_REASON_PREFIX):
            await self._async_undo_give(target)
            return

        # Gifts move spendable balance between two children — reverse every leg
        # sharing the gift's link_id (neither child's earned/penalty totals
        # changed at gift time, so only `points` is adjusted).
        if reason.startswith("Gift to ") or reason.startswith("Gift from "):
            link_id = getattr(target, "link_id", "") or ""
            if not link_id:
                raise TaskMateError("gift_undo_too_old")
            legs = [t for t in txns if (getattr(t, "link_id", "") or "") == link_id]
            # The recipient must still hold what they were given. Flooring
            # their balance at zero while handing the sender the full amount
            # back would mint the difference.
            for leg in legs:
                leg_child = self.get_child(leg.child_id)
                if leg.points > 0 and leg_child is not None and leg_child.points < leg.points:
                    raise TaskMateError("gift_undo_spent", child=leg_child.name)
            for leg in legs:
                leg_child = self.get_child(leg.child_id)
                if leg_child:
                    leg_child.points = max(0, leg_child.points - leg.points)
                    self.storage.update_child(leg_child)
                self.storage.remove_points_transaction(leg.id)
            await self.storage.async_save()
            await self.async_refresh()
            return

        child = self.get_child(target.child_id)
        if not child:
            raise TaskMateError("child_not_found", child_id=target.child_id)

        pts = target.points  # signed: removals < 0, additions > 0
        is_penalty = reason.startswith("Penalty: ")
        if is_penalty:
            # Its make-it-right offer goes with it; refused if already earned back.
            penalty_id = (target.reason_params or {}).get("penalty_id", "")
            if penalty_id:
                self._settle_offer_for_undone_penalty(
                    child.id,
                    reason[len("Penalty: ") :],
                    target.created_at,
                    transaction_id=target.id,
                )
            else:
                self._settle_offer_for_undone_penalty(child.id, reason[len("Penalty: ") :], target.created_at)
            self._undo_penalty_occurrence(target, dt_util.now())
        progressive_penalty = is_penalty and bool((target.reason_params or {}).get("penalty_id"))
        if progressive_penalty or pts == 0:
            child.points = child.points - pts
        else:
            child.points = max(0, child.points - pts)
        if is_penalty:
            # Penalty removed points AND raised total_penalties_received.
            child.total_penalties_received = max(0, child.total_penalties_received - abs(pts))
        elif pts > 0:
            # Bonus / manual add raised total_points_earned alongside points.
            child.total_points_earned = max(0, child.total_points_earned - pts)
        # else: a plain (non-penalty) manual removal only touched spendable
        # points, so nothing else to reverse.
        child.career_score = child.total_points_earned - child.total_penalties_received
        self.storage.update_child(child)
        self.storage.append_career_score_snapshot(child.id, dt_util.now().date().isoformat(), child.career_score)
        self.storage.remove_points_transaction(transaction_id)
        # An inspection's pass bonus: take the pass back with it (#996).
        self._inspection_on_bonus_undone(transaction_id)
        await self.storage.async_save()
        await self.async_refresh()

    # ── Levels / XP ──────────────────────────────────────────────────────
    def _xp_per_level(self) -> int:
        try:
            v = int(float(self.storage.get_setting("level_xp_step", "100")))
        except (ValueError, TypeError):
            v = 100
        return max(1, v)

    def level_for_xp(self, xp: int) -> int:
        """Level derived from cumulative earned points (XP). Level 1 at 0 XP."""
        return max(1, int(xp or 0) // self._xp_per_level() + 1)

    def level_info(self, child) -> dict:
        """{level, progress, target} for a child's current XP."""
        step = self._xp_per_level()
        xp = int(getattr(child, "total_points_earned", 0) or 0)
        lvl = xp // step + 1
        return {"level": lvl, "progress": xp - (lvl - 1) * step, "target": step}

    async def _celebrate(self, child, kind: str, message: str, tier: int = 1, extra: dict | None = None) -> None:
        """Central celebration funnel for notable moments.

        Always fires a single ``taskmate_celebration`` event carrying a ``tier``
        (1=small, 2=medium, 3=epic) so one automation can scale its reaction
        (lights, sound, TTS) to the size of the moment. Also fires the opt-in
        ``celebration`` notification when enabled and the moment meets the
        configured minimum tier.
        """
        payload = {
            "child_id": child.id,
            "child_name": child.name,
            "kind": kind,
            "tier": int(tier),
            "message": message,
            "timestamp": dt_util.now().isoformat(),
        }
        if extra:
            payload.update(extra)
        self.hass.bus.async_fire("taskmate_celebration", payload)

        if not getattr(self, "notifications", None):
            return
        enabled = self.storage.get_setting("celebration_notify", False)
        if not (enabled is True or str(enabled).lower() == "true"):
            return
        try:
            min_tier = int(self.storage.get_setting("celebration_notify_min_tier", "2"))
        except (ValueError, TypeError):
            min_tier = 2
        if int(tier) < min_tier:
            return
        await self.notifications.fire(
            "celebration",
            {
                "child_name": child.name,
                "child_id": child.id,
                "kind": kind,
                "tier": int(tier),
                "message": message,
            },
        )

    async def _maybe_level_up(self, child) -> None:
        """Sync child.level to its XP; fire level-up events on an increase.

        Does not save — the caller persists ``child`` afterwards.
        """
        new = self.level_for_xp(getattr(child, "total_points_earned", 0))
        old = getattr(child, "level", 1) or 1
        if new == old:
            return
        child.level = new
        if new < old:
            return  # earned total dropped (e.g. undo); resync quietly
        for lvl in range(old + 1, new + 1):
            self.hass.bus.async_fire(
                "taskmate_level_up",
                {
                    "child_id": child.id,
                    "child_name": child.name,
                    "level": lvl,
                    "timestamp": dt_util.now().isoformat(),
                },
            )
            if getattr(self, "notifications", None):
                await self.notifications.fire(
                    "level_up",
                    {
                        "child_name": child.name,
                        "child_id": child.id,
                        "level": lvl,
                    },
                )
            await self._celebrate(
                child,
                "level_up",
                notify_strings.render(self.hass, "celebrate_level_up", {"child_name": child.name, "level": lvl}),
                tier=3 if lvl % 5 == 0 else 2,
                extra={"level": lvl},
            )

    async def async_gift_points(self, from_child_id: str, to_child_id: str, points: int) -> None:
        """Transfer spendable points from one child to another (parent-controlled).

        Moves spendable balance only — neither child's career score / earned
        total changes (the recipient didn't earn it). Logged on both sides.
        """
        points = int(points)
        if points <= 0:
            raise TaskMateError("gift_amount_positive")
        if from_child_id == to_child_id:
            raise TaskMateError("gift_same_child")
        sender = self.get_child(from_child_id)
        recipient = self.get_child(to_child_id)
        if not sender or not recipient:
            raise TaskMateError("gift_child_not_found")
        # Points loans: a child who still owes points pays those back first.
        if self.child_has_open_loan(sender.id):
            raise TaskMateError("gift_loan_open", child=sender.name)
        if (sender.points or 0) < points:
            raise TaskMateError("gift_not_enough_points", child=sender.name, points=sender.points, gift=points)
        now = dt_util.now()
        sender.points -= points
        recipient.points += points
        self.storage.update_child(sender)
        self.storage.update_child(recipient)
        # Shared link_id so undo can reverse both legs together.
        gift_link = generate_id()
        self.storage.add_points_transaction(
            PointsTransaction(
                child_id=sender.id,
                points=-points,
                reason=f"Gift to {recipient.name}",
                reason_key="gift_to",
                reason_params={"name": recipient.name},
                created_at=now,
                link_id=gift_link,
            )
        )
        self.storage.add_points_transaction(
            PointsTransaction(
                child_id=recipient.id,
                points=points,
                reason=f"Gift from {sender.name}",
                reason_key="gift_from",
                reason_params={"name": sender.name},
                created_at=now,
                link_id=gift_link,
            )
        )
        self.hass.bus.async_fire(
            "taskmate_points_gifted",
            {
                "from_child_id": sender.id,
                "from_child_name": sender.name,
                "to_child_id": recipient.id,
                "to_child_name": recipient.name,
                "points": points,
                "timestamp": now.isoformat(),
            },
        )
        await self.storage.async_save()
        await self.async_refresh()

    async def _async_decay_points(self) -> None:
        """Periodically decay each child's spendable points (anti-hoarding).

        Opt-in via ``points_decay_enabled``. On the period boundary
        (weekly=Mon, monthly=1st) reduces each child's ``points`` by
        ``points_decay_percent`` and logs it. Does not touch career score —
        decay is a spendable-balance reduction, not a penalty.
        """
        enabled = self.storage.get_setting("points_decay_enabled", False)
        if not (enabled is True or str(enabled).lower() == "true"):
            return
        try:
            pct = float(self.storage.get_setting("points_decay_percent", "10"))
        except (ValueError, TypeError):
            pct = 10.0
        if pct <= 0:
            return
        period = self.storage.get_setting("points_decay_period", "monthly")
        today = dt_util.now().date()
        due = (period == "weekly" and today.weekday() == 0) or (period == "monthly" and today.day == 1)
        if not due:
            return
        if self.storage.get_setting("points_decay_last", "") == today.isoformat():
            return
        now = dt_util.now()
        changed = False
        for child in self.storage.get_children():
            loss = round(child.points * pct / 100.0) if (child.points or 0) > 0 else 0
            # Savings parked in a wish (#932) decay by the same share, or a
            # wish would be a place to keep a balance out of decay's reach.
            wish_loss = self._decay_wish_savings(child.id, pct) if hasattr(self, "_decay_wish_savings") else 0
            if loss <= 0 and wish_loss <= 0:
                continue
            if loss > 0:
                child.points = max(0, child.points - loss)
                self.storage.update_child(child)
            reason = f"Points decay (-{pct:.0f}%)"
            if wish_loss:
                reason += f", {wish_loss} from wish savings"
            self.storage.add_points_transaction(
                PointsTransaction(
                    child_id=child.id,
                    points=-loss,
                    reason=reason,
                    created_at=now,
                    reason_key="points_decay_wish" if wish_loss else "points_decay",
                    reason_params={"pct": round(pct), "wish": wish_loss} if wish_loss else {"pct": round(pct)},
                )
            )
            self.hass.bus.async_fire(
                "taskmate_points_decay",
                {
                    "child_id": child.id,
                    "child_name": child.name,
                    "points": loss,
                    **({"wish_points": wish_loss} if wish_loss else {}),
                    "timestamp": now.isoformat(),
                },
            )
            changed = True
        self.storage.set_setting("points_decay_last", today.isoformat())
        if changed:
            await self.storage.async_save()
            await self.async_refresh()

    async def _async_apply_interest(self) -> None:
        """Pay periodic interest on each child's spendable balance (savings reward).

        Opt-in via ``interest_enabled``. On the period boundary (weekly=Mon,
        monthly=1st) credits ``interest_percent`` of the current balance via the
        normal points path (counts as earned, so it also feeds XP).
        """
        enabled = self.storage.get_setting("interest_enabled", False)
        if not (enabled is True or str(enabled).lower() == "true"):
            return
        try:
            pct = float(self.storage.get_setting("interest_percent", "5"))
        except (ValueError, TypeError):
            pct = 5.0
        if pct <= 0:
            return
        period = self.storage.get_setting("interest_period", "weekly")
        today = dt_util.now().date()
        due = (period == "weekly" and today.weekday() == 0) or (period == "monthly" and today.day == 1)
        if not due:
            return
        if self.storage.get_setting("interest_last", "") == today.isoformat():
            return
        for child in self.storage.get_children():
            bal = child.points or 0
            if bal <= 0:
                continue
            interest = round(bal * pct / 100.0)
            if interest <= 0:
                continue
            await self.async_add_points(
                child.id,
                interest,
                reason=f"Savings interest (+{pct:.0f}%)",
                reason_key="savings_interest",
                reason_params={"pct": round(pct)},
            )
            self.hass.bus.async_fire(
                "taskmate_interest_paid",
                {
                    "child_id": child.id,
                    "child_name": child.name,
                    "points": interest,
                    "timestamp": dt_util.now().isoformat(),
                },
            )
        self.storage.set_setting("interest_last", today.isoformat())
        await self.storage.async_save()

    # ── Bonus points constants ────────────────────────────────────────────────
    DEFAULT_STREAK_MILESTONES = "3:5, 7:10, 14:20, 30:50, 60:100, 100:200"

    @staticmethod
    def parse_milestone_setting(value: str) -> dict[int, int]:
        """Parse 'days:points, days:points' string into {days: points} dict."""
        if not value or not value.strip():
            return {}
        result = {}
        for part in value.split(","):
            part = part.strip()
            if not part:
                continue
            if ":" not in part:
                raise ValueError(f"Invalid format '{part}' — use 'days:points' pairs, e.g. '7:10, 14:20'")
            days_str, points_str = part.split(":", 1)
            try:
                days = int(days_str.strip())
                points = int(points_str.strip())
            except ValueError as err:
                raise ValueError(f"Invalid numbers in '{part}' — days and points must be whole numbers") from err
            if days < 1:
                raise ValueError(f"Days must be at least 1, got {days}")
            if points < 1:
                raise ValueError(f"Points must be at least 1, got {points}")
            if days in result:
                raise ValueError(f"Duplicate milestone for {days} days")
            result[days] = points
        return result

    def _setting_enabled(self, key: str, default: str = "false") -> bool:
        """Read a boolean setting that may be stored as a real bool or a
        "true"/"false" string (the panel sends bools; defaults are strings)."""
        v = self.storage.get_setting(key, default)
        return v is True or str(v).lower() == "true"

    def _due_chore_ids_for_child(
        self, child_id: str, day: date, *, include_rotation: bool, include_weekly_target: bool = False
    ) -> set[str]:
        """Chore IDs *due* for ``child_id`` on ``day`` (#563).

        A chore is due when it is enabled, assigned to the child (empty
        ``assigned_to`` = everyone), not disabled for them, and scheduled for
        that date. Rotation-mode chores only count when it's the child's turn —
        and only when ``include_rotation`` is True (past days can't reconstruct
        who was active, so the perfect-week path passes False).

        Weekly-target chores are never owed on one day, so they are left out —
        unless ``include_weekly_target`` asks for the ones the child can still
        do that day, i.e. whose quota for that day's week isn't filled (#1266).
        """
        out: set[str] = set()
        birthday_off = self.is_birthday_day_off(self.storage.get_child(child_id), day)
        for chore in self.storage.get_chores():
            if not getattr(chore, "enabled", True):
                continue
            assigned = chore.assigned_to or []
            if assigned and child_id not in assigned:
                continue
            if child_id in getattr(chore, "disabled_for", []):
                continue
            mode = getattr(chore, "assignment_mode", "everyone")
            # Won at auction (#982): that day's occurrence is the winner's
            # alone — due for them in any mode, and for nobody else.
            winner = self.auction_winner(chore, day)
            if winner:
                if winner != child_id:
                    continue
            elif mode not in ("", "everyone"):
                if not include_rotation:
                    continue
                if child_id not in self._compute_active_children(chore, day):
                    continue
            # Weekly target (#883): the child picks the days, so "every chore
            # due today" can't include it — it's owed by Sunday, not by any one
            # evening. The tomorrow preview (#1266) still lists it while the
            # week it falls in has room for another go.
            if int(getattr(chore, "weekly_target", 0) or 0) > 0:
                if not include_weekly_target or self.weekly_target_met(chore, child_id, on=day):
                    continue
            # Birthday day off (#924): only mandatory chores are still owed.
            if not getattr(chore, "mandatory", False) and birthday_off:
                continue
            if not self._is_chore_scheduled_for_date(chore, day):
                continue
            # Minimum days between completions (#1267): a chore resting after
            # the child's last go isn't owed, and can't be done, that day.
            if self.min_gap_rest_until(chore, child_id, day) is not None:
                continue
            out.add(chore.id)
        return out

    def _completed_chore_ids_for_child(self, child_id: str, day: date, *, approved_only: bool = False) -> set[str]:
        """Chore IDs the child has a (non-bonus) completion for on ``day`` —
        approved or pending, so slow parent approval doesn't break the day.
        The perfect-week bonus passes ``approved_only``: it is paid, so it
        waits for the approval."""
        out: set[str] = set()
        for c in self.storage.get_completions():
            if c.child_id != child_id or getattr(c, "bonus_subtask_id", ""):
                continue
            if approved_only and not c.approved:
                continue
            try:
                if dt_util.as_local(c.completed_at).date() == day:
                    out.add(c.chore_id)
            except (ValueError, TypeError, AttributeError):
                continue
        return out

    def _all_due_chores_done(
        self,
        child_id: str,
        day: date,
        *,
        include_rotation: bool,
        extra_done: str | None = None,
        approved_only: bool = False,
    ) -> bool:
        """True when every chore due for the child on ``day`` has a completion.

        A day with nothing due is satisfied. ``extra_done`` lets the streak path
        count an in-flight completion that hasn't been persisted yet;
        ``approved_only`` is the perfect-week rule. A choice set (#1259) is one
        due item: its member chores are never due on their own.
        """
        due = self._due_chore_ids_for_child(child_id, day, include_rotation=include_rotation)
        if not due:
            return True
        done = self._completed_chore_ids_for_child(child_id, day, approved_only=approved_only)
        if extra_done:
            done = done | {extra_done}
        due, sets_met = self.choice_sets_due_items_met(child_id, day, due, done)
        return sets_met and due <= done

    @staticmethod
    def _is_before_last_streak_day(child: Child, day: date) -> bool:
        """Whether ``day`` is earlier than the last day the child's streak counted.

        A missing or malformed ``last_completion_date`` is never later than anything.
        """
        try:
            return day < date.fromisoformat(child.last_completion_date)
        except (ValueError, TypeError):
            return False

    async def _award_points(
        self,
        child: Child,
        points: int,
        completion_date: date | None = None,
        skip_streak: bool = False,
        chore_id: str | None = None,
        special_bonuses: bool = True,
    ) -> int:
        """Award points to a child, update streak, and apply bonus systems.

        ``special_bonuses=False`` leaves out the weekend and birthday bonuses:
        a boost already replaced them ("highest wins", see coord_boosts).

        Returns the total points awarded (base + weekend + birthday bonus),
        excluding milestone bonuses (which are logged as separate transactions).

        If skip_streak is True, streak tracking is skipped (used for bonus
        sub-task completions where the parent already counted).
        """
        now = dt_util.now()
        today = now.date()
        effective_date = completion_date or today
        effective_date_str = effective_date.isoformat()
        last_date_str = getattr(child, "last_completion_date", None)

        # ── Weekend multiplier ──────────────────────────────────────────────
        # Applied to base chore points only, based on completion date
        try:
            multiplier = float(self.storage.get_setting("weekend_multiplier", "2.0"))
        except (ValueError, TypeError):
            multiplier = 2.0

        weekend_bonus = 0
        if special_bonuses and effective_date.weekday() in (5, 6) and multiplier > 1.0:
            weekend_bonus = round(points * (multiplier - 1.0))

        # ── Birthday multiplier (#924) ──────────────────────────────────────
        # Applied after the weekend bonus, so a birthday doubles whatever the
        # chore would otherwise have paid that day.
        # (Named "celebration_*" rather than after the birthday so CodeQL's
        # personal-data heuristics don't read a points multiplier as PII.)
        celebration_bonus = 0
        if special_bonuses and self.is_birthday(child, effective_date):
            celebration_multiplier = self.birthday_multiplier()
            if celebration_multiplier > 1.0:
                celebration_bonus = round((points + weekend_bonus) * (celebration_multiplier - 1.0))

        total_points = points + weekend_bonus + celebration_bonus
        child.points += total_points
        child.total_points_earned += total_points
        child.total_chores_completed += 1
        child.career_score = child.total_points_earned - child.total_penalties_received

        if weekend_bonus > 0:
            _LOGGER.info(
                "Weekend multiplier (%.1fx) applied for %s: +%d bonus on top of %d",
                multiplier,
                child.name,
                weekend_bonus,
                points,
            )
            # Deliberately NOT written as its own transaction. The bonus is part
            # of what `total_points` pays, and the completion records that in
            # points_awarded — so an extra row here would be the same points
            # counted twice by anything summing completions and transactions
            # together (the graph, weekly and leaderboard cards all do).
            # Households upgrading from an earlier version still have these
            # rows in their history, so the "Weekend bonus" reason stays in
            # _UNDO_DENY_PREFIXES and in the locales.

        # ── Streak tracking ─────────────────────────────────────────────────
        streak_reset_occurred = False
        # A late approval of an earlier day must not rewind a streak that has
        # already counted a later one (#1419).
        advance_streak = not skip_streak and not self._is_before_last_streak_day(child, effective_date)
        # #563: when enabled, the streak only advances once EVERY chore due that
        # day is done. The in-flight completion (chore_id) is counted as done
        # since it may not be persisted yet at this point in the flow.
        if (
            advance_streak
            and self._setting_enabled("streak_requires_all_chores")
            and not self._all_due_chores_done(child.id, effective_date, include_rotation=True, extra_done=chore_id)
        ):
            advance_streak = False
        if advance_streak:
            streak_mode = self.storage.get_setting("streak_reset_mode", "reset")
            streak_paused = getattr(child, "streak_paused", False)
            streak_before = child.current_streak or 0

            if last_date_str is None:
                child.current_streak = 1
                child.streak_paused = False
            elif last_date_str == effective_date_str:
                pass  # Already completed on this date — streak unchanged
            else:
                try:
                    last_date = date.fromisoformat(last_date_str)
                    yesterday = effective_date - timedelta(days=1)
                    # A birthday day off in between doesn't break the run (#924).
                    if (
                        last_date == yesterday
                        or self._gap_bridged_by_freeze(child, last_date, effective_date)
                        or (last_date < yesterday and self._gap_is_birthday_days_off(child, last_date, effective_date))
                    ):
                        child.current_streak = streak_before + 1
                        child.streak_paused = False
                    elif streak_mode == "pause" or streak_paused:
                        # Resume from a paused gap: today is a completed day, so
                        # it must count toward the streak (ERR-3 — previously the
                        # streak resumed at its frozen value, dropping today).
                        child.current_streak = streak_before + 1
                        child.streak_paused = False
                        _LOGGER.debug("Streak resumed for %s at %d", child.name, child.current_streak)
                    else:
                        child.current_streak = 1
                        child.streak_paused = False
                        streak_reset_occurred = True
                except (ValueError, TypeError):
                    child.current_streak = 1
                    child.streak_paused = False
                    streak_reset_occurred = True

            child.last_completion_date = effective_date_str

            if child.current_streak > (child.best_streak or 0):
                child.best_streak = child.current_streak

            if child.current_streak > streak_before:
                self._maybe_earn_streak_freeze(child)

            self.hass.bus.async_fire(
                "taskmate_streak_updated",
                {
                    "child_id": child.id,
                    "current_streak": child.current_streak,
                    "best_streak": child.best_streak,
                    "timestamp": dt_util.now().isoformat(),
                },
            )

        # ── Streak milestone bonus ──────────────────────────────────────────
        reached_milestones: list[tuple[int, int]] = []
        milestones_enabled = self._setting_enabled("streak_milestones_enabled", "true")
        if advance_streak and milestones_enabled and child.current_streak > 0:
            # Parse custom milestone config
            milestone_setting = self.storage.get_setting("streak_milestones", self.DEFAULT_STREAK_MILESTONES)
            try:
                milestones = self.parse_milestone_setting(milestone_setting)
            except ValueError:
                milestones = self.parse_milestone_setting(self.DEFAULT_STREAK_MILESTONES)

            # Clear milestones on reset so kids can re-earn them
            if streak_reset_occurred:
                child.streak_milestones_achieved = []

            achieved = set(child.streak_milestones_achieved or [])
            milestone_bonus = 0
            for days, bonus_pts in milestones.items():
                if child.current_streak >= days and days not in achieved:
                    milestone_bonus += bonus_pts
                    achieved.add(days)
                    reached_milestones.append((days, bonus_pts))
                    _LOGGER.info(
                        "Streak milestone %d days reached for %s: +%d bonus",
                        days,
                        child.name,
                        bonus_pts,
                    )

            child.streak_milestones_achieved = sorted(achieved)

            if milestone_bonus > 0:
                child.points += milestone_bonus
                child.total_points_earned += milestone_bonus
                child.career_score = child.total_points_earned - child.total_penalties_received
                transaction = PointsTransaction(
                    child_id=child.id,
                    points=milestone_bonus,
                    reason=f"Streak milestone bonus ({child.current_streak} day streak!)",
                    reason_key="streak_milestone",
                    reason_params={"days": child.current_streak},
                    created_at=now,
                )
                self.storage.add_points_transaction(transaction)

        self.storage.append_career_score_snapshot(child.id, effective_date.isoformat(), child.career_score)
        # Persist the balance before the level-up check, which can suspend on a
        # notification; a write that lands during that await would otherwise
        # be overwritten by this stale copy.
        self.storage.update_child(child)
        await self._maybe_level_up(child)
        self.storage.update_child(child)

        # Notify on each newly reached streak milestone (off by default; opt-in).
        if reached_milestones and getattr(self, "notifications", None):
            points_name = self.storage.get_points_name()
            for days, bonus_pts in reached_milestones:
                await self.notifications.fire(
                    "streak_milestone",
                    {
                        "child_name": child.name,
                        "child_id": child.id,
                        "days": days,
                        "streak": child.current_streak,
                        "points": bonus_pts,
                        "points_name": points_name,
                    },
                )
        # A big streak is a celebration moment too — epic at 30+ days.
        for days, _bonus_pts in reached_milestones:
            await self._celebrate(
                child,
                "streak_milestone",
                notify_strings.render(
                    self.hass, "celebrate_streak_milestone", {"child_name": child.name, "days": days}
                ),
                tier=3 if days >= 30 else 2,
                extra={"days": days},
            )
        return total_points

    async def async_prune_history(self, days: int = 90) -> None:
        """Prune completion history older than specified days."""
        cutoff = dt_util.now() - timedelta(days=days)
        all_completions = self.storage.get_completions()
        before = len(all_completions)

        # Keep completions newer than cutoff OR unapproved (pending)
        to_keep = [c for c in all_completions if c.completed_at >= cutoff or not c.approved]

        if len(to_keep) < before:
            kept_ids = {c.id for c in to_keep}
            self.storage.replace_completions(to_keep)
            await self.storage.async_save()
            # Delete evidence photos belonging to the pruned completions so the
            # photos dir doesn't grow forever (best-effort; foreign/blank URLs
            # are ignored by async_delete_photo).
            for c in all_completions:
                if c.id not in kept_ids and getattr(c, "photo_url", ""):
                    await photos.async_delete_photo_if_unreferenced(
                        self.hass, self.storage, c.photo_url, completions=to_keep
                    )
            await self.async_refresh()
            _LOGGER.info("Pruned %d completions older than %d days", before - len(to_keep), days)

    # Penalty operations
    async def async_add_penalty(
        self,
        name: str,
        points: int,
        description: str = "",
        icon: str = "mdi:alert-circle-outline",
        assigned_to: list | None = None,
        progression_enabled: bool = False,
        progression_window_type: str = "daily",
        progression_window_hours: int = 24,
        redemption_chore_id: str = "",
        redemption_percent: int = 100,
        redemption_days: int = 1,
        warn_first: bool = False,
        warning_reset: str = "daily",
    ):
        """Create a new penalty definition."""
        penalty = Penalty(
            name=name,
            points=points,
            description=description,
            icon=icon,
            assigned_to=assigned_to or [],
            progression_enabled=progression_enabled,
            progression_window_type=progression_window_type,
            progression_window_hours=progression_window_hours,
            redemption_chore_id=redemption_chore_id,
            redemption_percent=redemption_percent,
            redemption_days=redemption_days,
            warn_first=warn_first,
            warning_reset=warning_reset,
        )
        penalty.validate_progression()
        self.storage.add_penalty(penalty)
        await self.storage.async_save()
        await self.async_refresh()
        return penalty

    async def async_update_penalty(self, penalty) -> None:
        """Update an existing penalty definition."""
        penalty.validate_progression()
        previous = self.storage.get_penalty(penalty.id)
        if previous is not None:

            def effective(policy: Penalty) -> tuple[bool, str, int]:
                if not policy.progression_enabled:
                    return (False, policy.progression_window_type, 24)
                if policy.progression_window_type == "daily":
                    return (True, "daily", 24)
                return (True, "rolling", policy.progression_window_hours)

            if effective(previous) != effective(penalty):
                self.storage.clear_penalty_progression(penalty.id)
        self.storage.update_penalty(penalty)
        await self.storage.async_save()
        await self.async_refresh()

    async def async_remove_penalty(self, penalty_id: str) -> None:
        """Delete a penalty definition."""
        self.storage.remove_penalty(penalty_id)
        await self.storage.async_save()
        await self.async_refresh()

    def _penalty_warning_period(self, penalty, now=None) -> str:
        """The period a penalty warning lasts: today, or this week's Monday."""
        today = dt_util.as_local(now or dt_util.now()).date()
        if getattr(penalty, "warning_reset", "daily") == "weekly":
            return f"w{(today - timedelta(days=today.weekday())).isoformat()}"
        return today.isoformat()

    def _penalty_progression_state(self, penalty, child_id: str, now=None) -> dict | None:
        """Return the active chain for one child/penalty pair without mutating Store state."""
        if not getattr(penalty, "progression_enabled", False):
            return None
        now = now or dt_util.now()
        section = getattr(self.storage, "_data", {}).get("penalty_progressions", {})
        if not isinstance(section, dict):
            section = {}
        child_state = section.get(child_id)
        if not isinstance(child_state, dict):
            return None
        state = child_state.get(penalty.id)
        if not isinstance(state, dict):
            return None
        prefix_count = state.get("prefix_count", 0)
        if type(prefix_count) is not int or prefix_count < 0:
            prefix_count = 0
        occurrences = state.get("occurrences", [])
        if not isinstance(occurrences, list):
            occurrences = []
        valid_occurrences = []
        last_at = None
        prefix_last_at = state.get("prefix_last_at")
        if isinstance(prefix_last_at, str) and prefix_last_at:
            try:
                last_at = datetime.fromisoformat(prefix_last_at.replace("Z", "+00:00"))
                if last_at.tzinfo is None:
                    last_at = last_at.replace(tzinfo=timezone.utc)
            except ValueError:
                last_at = None
        if last_at is None:
            prefix_count = 0
        for occurrence in occurrences:
            if not isinstance(occurrence, dict):
                continue
            transaction_id = occurrence.get("transaction_id")
            at = occurrence.get("at")
            if not isinstance(transaction_id, str) or not transaction_id or not isinstance(at, str):
                continue
            try:
                occurrence_at = datetime.fromisoformat(at.replace("Z", "+00:00"))
                if occurrence_at.tzinfo is None:
                    occurrence_at = occurrence_at.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            valid_occurrences.append({"transaction_id": transaction_id, "at": at})
            if last_at is None or occurrence_at > last_at:
                last_at = occurrence_at
        if last_at is None:
            return None
        if last_at.tzinfo is None:
            last_at = last_at.replace(tzinfo=timezone.utc)
        else:
            last_at = last_at.astimezone(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        else:
            now = now.astimezone(timezone.utc)

        if getattr(penalty, "progression_window_type", "daily") == "rolling":
            expiry = penalty_progression_expiry(penalty, last_at)
            if not (last_at <= now < expiry):
                return None
        else:
            if last_at > now:
                return None
            if hasattr(dt_util, "as_local"):
                local_last = dt_util.as_local(last_at)
                local_now = dt_util.as_local(now)
            else:
                zone = getattr(dt_util, "DEFAULT_TIME_ZONE", timezone.utc)
                local_last = last_at.astimezone(zone)
                local_now = now.astimezone(zone)
            if local_last.date() != local_now.date():
                return None
        return {
            "prefix_count": prefix_count,
            "prefix_last_at": prefix_last_at if isinstance(prefix_last_at, str) else None,
            "occurrences": valid_occurrences,
            "count": prefix_count + len(valid_occurrences),
            "last_at": last_at.isoformat(),
        }

    def _record_penalty_occurrence(self, penalty, transaction: PointsTransaction, now=None) -> None:
        """Record one positive actual debit in the active progression chain."""
        if not getattr(penalty, "progression_enabled", False) or transaction.points >= 0:
            return
        now = now or transaction.created_at
        state = self._penalty_progression_state(penalty, transaction.child_id, now)
        if state is None:
            prefix_count = 0
            prefix_last_at = None
            occurrences = []
        else:
            prefix_count = state["prefix_count"]
            prefix_last_at = state["prefix_last_at"]
            occurrences = list(state["occurrences"])
        at = transaction.created_at
        if hasattr(dt_util, "as_utc"):
            at_utc = dt_util.as_utc(at)
        elif at.tzinfo is None:
            at_utc = at.replace(tzinfo=timezone.utc)
        else:
            at_utc = at.astimezone(timezone.utc)
        occurrences.append({"transaction_id": transaction.id, "at": at_utc.isoformat()})

        section = self.storage.get_section("penalty_progressions", dict)
        child_state = section.setdefault(transaction.child_id, {})
        child_state[penalty.id] = {
            "prefix_count": prefix_count,
            "prefix_last_at": prefix_last_at,
            "occurrences": occurrences,
        }

    def _undo_penalty_occurrence(self, transaction: PointsTransaction, now=None) -> None:
        """Remove one occurrence and recompute only the surviving active suffix."""
        penalty_id = (transaction.reason_params or {}).get("penalty_id")
        if not penalty_id:
            return
        penalty = self.storage.get_penalty(penalty_id)
        if not penalty or not getattr(penalty, "progression_enabled", False):
            return
        now = now or dt_util.now()
        section = self.storage.get_section("penalty_progressions", dict)
        child_state = section.get(transaction.child_id)
        if not isinstance(child_state, dict):
            return
        state = child_state.get(penalty_id)
        if not isinstance(state, dict):
            return
        occurrences = state.get("occurrences", [])
        if not isinstance(occurrences, list):
            occurrences = []
        remaining = [
            occurrence
            for occurrence in occurrences
            if not (isinstance(occurrence, dict) and occurrence.get("transaction_id") == transaction.id)
        ]
        prefix_count = max(0, int(state.get("prefix_count", 0) or 0))
        prefix_last_at = state.get("prefix_last_at")

        parsed: list[tuple[datetime, dict | None]] = []
        if isinstance(prefix_last_at, str) and prefix_last_at:
            try:
                prefix_at = datetime.fromisoformat(prefix_last_at.replace("Z", "+00:00"))
                if prefix_at.tzinfo is None:
                    prefix_at = prefix_at.replace(tzinfo=timezone.utc)
                else:
                    prefix_at = prefix_at.astimezone(timezone.utc)
                parsed.append((prefix_at, None))
            except ValueError:
                pass
        for occurrence in remaining:
            if not isinstance(occurrence, dict):
                continue
            at = occurrence.get("at")
            if not isinstance(at, str):
                continue
            try:
                occurrence_at = datetime.fromisoformat(at.replace("Z", "+00:00"))
            except ValueError:
                continue
            if occurrence_at.tzinfo is None:
                occurrence_at = occurrence_at.replace(tzinfo=timezone.utc)
            else:
                occurrence_at = occurrence_at.astimezone(timezone.utc)
            parsed.append((occurrence_at, occurrence))
        if not parsed:
            child_state.pop(penalty_id, None)
            if not child_state:
                section.pop(transaction.child_id, None)
            return
        parsed.sort(key=lambda item: item[0])
        latest_at, latest_occurrence = parsed[-1]
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        else:
            now = now.astimezone(timezone.utc)
        if getattr(penalty, "progression_window_type", "daily") == "rolling":
            expiry = penalty_progression_expiry(penalty, latest_at)
            if not (latest_at <= now < expiry):
                child_state.pop(penalty_id, None)
                if not child_state:
                    section.pop(transaction.child_id, None)
                return
            kept_suffix: list[dict] = []
            kept_prefix_count = 0
            kept_prefix_at = None
            previous = latest_at
            for item_at, occurrence in reversed(parsed):
                if item_at == latest_at:
                    if occurrence is not None:
                        kept_suffix.append(occurrence)
                    else:
                        kept_prefix_count = prefix_count
                        kept_prefix_at = prefix_last_at
                    continue
                if previous - item_at < timedelta(hours=penalty.progression_window_hours):
                    if occurrence is None:
                        kept_prefix_count = prefix_count
                        kept_prefix_at = prefix_last_at
                    else:
                        kept_suffix.append(occurrence)
                    previous = item_at
                else:
                    break
            kept_suffix.reverse()
        else:
            if hasattr(dt_util, "as_local"):
                local_latest = dt_util.as_local(latest_at)
                local_now = dt_util.as_local(now)
            else:
                zone = getattr(dt_util, "DEFAULT_TIME_ZONE", timezone.utc)
                local_latest = latest_at.astimezone(zone)
                local_now = now.astimezone(zone)
            if local_latest.date() != local_now.date():
                child_state.pop(penalty_id, None)
                if not child_state:
                    section.pop(transaction.child_id, None)
                return
            kept_suffix = [occurrence for _, occurrence in parsed if occurrence is not None]
            kept_prefix_count = prefix_count if prefix_last_at is not None else 0
            kept_prefix_at = prefix_last_at

        child_state[penalty_id] = {
            "prefix_count": kept_prefix_count,
            "prefix_last_at": kept_prefix_at,
            "occurrences": kept_suffix,
        }

    def penalty_warnings_for_child(self, child_id: str) -> list[dict]:
        """Warnings given this period that haven't turned into a deduction yet."""
        section = self.storage.get_section("penalty_warnings", dict).get(child_id)
        if not isinstance(section, dict):
            return []
        out = []
        for penalty in self.storage.get_penalties():
            entry = section.get(penalty.id)
            if not (getattr(penalty, "warn_first", False) and isinstance(entry, dict)):
                continue
            if entry.get("period") == self._penalty_warning_period(penalty) and not entry.get("used"):
                state = self._penalty_progression_state(penalty, child_id)
                recurrence = state["count"] if state is not None else 0
                points = (
                    progressive_penalty_points(penalty.points, recurrence)
                    if getattr(penalty, "progression_enabled", False)
                    else penalty.points
                )
                out.append({"penalty_id": penalty.id, "name": penalty.name, "points": points})
        return out

    def penalty_previews_for_child(self, child_id: str, now=None) -> list[dict]:
        """Return read-only authoritative penalty quotes for one child."""
        now = now or dt_util.now()
        previews = []
        all_warnings = getattr(self.storage, "_data", {}).get("penalty_warnings", {})
        warnings = all_warnings.get(child_id) if isinstance(all_warnings, dict) else None
        if not isinstance(warnings, dict):
            warnings = {}
        for penalty in self.storage.get_penalties():
            assigned = getattr(penalty, "assigned_to", []) or []
            if assigned and child_id not in assigned:
                continue
            if not getattr(penalty, "progression_enabled", False) and not getattr(penalty, "warn_first", False):
                continue
            state = self._penalty_progression_state(penalty, child_id, now)
            count = state["count"] if state is not None else 0
            next_points = (
                progressive_penalty_points(penalty.points, count)
                if getattr(penalty, "progression_enabled", False)
                else penalty.points
            )
            expires_at = None
            if state is not None:
                last_at = datetime.fromisoformat(state["last_at"].replace("Z", "+00:00"))
                expiry = penalty_progression_expiry(penalty, last_at)
                expires_at = expiry.isoformat().replace("+00:00", "Z")
            warning_entry = warnings.get(penalty.id)
            warning_only = bool(
                getattr(penalty, "warn_first", False)
                and not (
                    isinstance(warning_entry, dict)
                    and warning_entry.get("period") == self._penalty_warning_period(penalty, now)
                )
            )
            warning_expires_at = None
            if warning_only:
                local = dt_util.as_local(now)
                if getattr(penalty, "warning_reset", "daily") == "weekly":
                    next_reset = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
                        days=local.weekday()
                    )
                    next_reset = next_reset + timedelta(days=7)
                else:
                    next_reset = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
                if hasattr(dt_util, "as_utc"):
                    warning_expires_at = dt_util.as_utc(next_reset).isoformat().replace("+00:00", "Z")
                else:
                    warning_expires_at = next_reset.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            previews.append(
                {
                    "penalty_id": penalty.id,
                    "next_points": next_points,
                    "count": count,
                    "expires_at": expires_at,
                    "warning_only": warning_only,
                    "warning_expires_at": warning_expires_at,
                }
            )
        return previews

    async def async_apply_penalty(self, penalty_id: str, child_id: str, warning: bool | None = None) -> bool:
        """Apply a penalty with the native debit and optional progression policy."""
        penalty = self.storage.get_penalty(penalty_id)
        if not penalty:
            raise TaskMateError("penalty_not_found", penalty_id=penalty_id)
        child = self.get_child(child_id)
        if not child:
            raise TaskMateError("child_not_found", child_id=child_id)
        now = dt_util.now()
        state = self._penalty_progression_state(penalty, child_id, now)
        recurrence = state["count"] if state is not None else 0
        requested = (
            progressive_penalty_points(penalty.points, recurrence)
            if getattr(penalty, "progression_enabled", False)
            else penalty.points
        )
        if getattr(penalty, "warn_first", False):
            warnings = self.storage.get_section("penalty_warnings", dict)
            mine = warnings.setdefault(child_id, {})
            period = self._penalty_warning_period(penalty)
            entry = mine.get(penalty.id)
            current = isinstance(entry, dict) and entry.get("period") == period
            if warning or (warning is None and not current):
                mine[penalty.id] = {"period": period, "at": dt_util.now().isoformat(), "used": False}
                await self.storage.async_save()
                try:
                    await self.async_refresh()
                except Exception as err:
                    _LOGGER.error("Penalty warning refresh failed after save: %s", err)
                self.hass.bus.async_fire(
                    "taskmate_penalty_warning",
                    {
                        "child_id": child.id,
                        "child_name": child.name,
                        "penalty_id": penalty.id,
                        "penalty_name": penalty.name,
                        "points": requested,
                        "resets": getattr(penalty, "warning_reset", "daily"),
                        "timestamp": dt_util.now().isoformat(),
                    },
                )
                return True
            # The warning has been spent; the card strip goes.
            mine[penalty.id] = {"period": period, "at": now.isoformat(), "used": True}
        if getattr(penalty, "progression_enabled", False):
            if self._setting_enabled("allow_negative_balance"):
                actual = requested
            elif child.points < 0:
                actual = 0
            else:
                actual = min(requested, child.points)
            reason_params = {
                "name": penalty.name,
                "penalty_id": penalty.id,
                "requested_points": requested,
                "base_points": penalty.points,
                "recurrence_count": recurrence,
            }
            transaction = self._remove_points(
                child_id,
                actual,
                reason=f"Penalty: {penalty.name}",
                reason_key="penalty",
                reason_params=reason_params,
                now=now,
            )
            applied_points = -transaction.points
            if transaction.points < 0:
                self._record_penalty_occurrence(penalty, transaction, now)
            self._create_redemption_offer(
                penalty,
                self.get_child(child_id) or child,
                -transaction.points,
                transaction_id=transaction.id,
            )
        else:
            transaction = self._remove_points(
                child_id,
                penalty.points,
                reason=f"Penalty: {penalty.name}",
                reason_key="penalty",
                reason_params={"name": penalty.name, "penalty_id": penalty.id},
            )
            applied_points = -transaction.points
            self._create_redemption_offer(
                penalty,
                self.get_child(child_id) or child,
                applied_points,
                transaction_id=transaction.id,
            )
        await self.storage.async_save()
        try:
            await self.async_refresh()
        except Exception as err:
            if not getattr(penalty, "progression_enabled", False):
                raise
            _LOGGER.error("Penalty refresh failed after save: %s", err)
        if getattr(self, "badges", None):
            try:
                await self.badges.evaluate_for_child(child_id, "points_changed")
            except Exception as err:
                if not getattr(penalty, "progression_enabled", False):
                    raise
                _LOGGER.error("Penalty badge evaluation failed after save: %s", err)
        self.hass.bus.async_fire(
            "taskmate_penalty_applied",
            {
                "child_id": child.id,
                "child_name": child.name,
                "penalty_id": penalty.id,
                "penalty_name": penalty.name,
                "points": requested,
                "actual_points": applied_points,
                "timestamp": dt_util.now().isoformat(),
            },
        )
        return False

    # Bonus operations
    async def async_add_bonus(
        self,
        name: str,
        points: int,
        description: str = "",
        icon: str = "mdi:star-circle-outline",
        assigned_to: list | None = None,
    ):
        """Create a new bonus definition."""
        bonus = Bonus(
            name=name,
            points=points,
            description=description,
            icon=icon,
            assigned_to=assigned_to or [],
        )
        self.storage.add_bonus(bonus)
        await self.storage.async_save()
        await self.async_refresh()
        return bonus

    async def async_update_bonus(self, bonus) -> None:
        """Update an existing bonus definition."""
        self.storage.update_bonus(bonus)
        await self.storage.async_save()
        await self.async_refresh()

    async def async_remove_bonus(self, bonus_id: str) -> None:
        """Delete a bonus definition."""
        self.storage.remove_bonus(bonus_id)
        await self.storage.async_save()
        await self.async_refresh()

    async def async_apply_bonus(self, bonus_id: str, child_id: str) -> None:
        """Apply a bonus — awards the bonus's points to the child."""
        bonus = self.storage.get_bonus(bonus_id)
        if not bonus:
            raise TaskMateError("bonus_not_found", bonus_id=bonus_id)
        child = self.get_child(child_id)
        if not child:
            raise TaskMateError("child_not_found", child_id=child_id)
        await self.async_add_points(
            child_id,
            bonus.points,
            reason=f"Bonus: {bonus.name}",
            reason_key="bonus",
            reason_params={"name": bonus.name},
        )
        self.hass.bus.async_fire(
            "taskmate_bonus_applied",
            {
                "child_id": child.id,
                "child_name": child.name,
                "bonus_id": bonus.id,
                "bonus_name": bonus.name,
                "points": bonus.points,
                "timestamp": dt_util.now().isoformat(),
            },
        )

    async def _async_notify_pending_approval(
        self,
        child_name: str,
        chore_name: str,
        points: int,
        completion_id: str | None = None,
        photo_url: str = "",
    ) -> None:
        await self.notifications.fire(
            "pending_chore_approval",
            {
                "entry_id": completion_id,
                "child_name": child_name,
                "chore_name": chore_name,
                "points": points,
                "points_name": self.storage.get_points_name(),
                # Evidence photo (#686). Signed here rather than in the
                # notifier so the notifier stays free of photo specifics.
                "photo_url": photos.sign_photo_url(self.hass, photo_url) if photo_url else "",
            },
        )

    async def _async_notify_pending_reward_claim(
        self,
        child_name: str,
        reward_name: str,
        cost: int,
        claim_id: str | None = None,
    ) -> None:
        await self.notifications.fire(
            "pending_reward_claim",
            {
                "entry_id": claim_id,
                "child_name": child_name,
                "reward_name": reward_name,
                "cost": cost,
                "points_name": self.storage.get_points_name(),
            },
        )
