"""An ``unknown`` turn nobody is waiting on settles as interrupted (#134889 GW-10, #139532).

A turn lost across an owner restart is fenced ``unknown`` and pauses its session's FIFO, because
only the person who sent it knows whether to resend it. An automation delivery has no such person:
a cron run (``CRON_PRINCIPAL_ID``), a process completion or heartbeat (``automation:<route>``,
``local_automation_v1``, a native envelope's ``automation`` block) or a webhook delivery
(``webhook_delivery``) or a Kanban card attempt (``kanban_card_v1``, set by the dispatcher). Pausing on it stalls every message queued behind it until an operator
notices (a Bot Chat sat ten hours behind one).

Such a row settles through the same fenced resolution a person's Discard uses
(``resolve_unknown_session_input``): terminal ``interrupted``, never requeued or replayed, with a
Hermes transcript notice committed in the same transaction. No second recovery store.
"""
from __future__ import annotations

import logging

from hermes_state_keys import is_unattended_admission
from hermes_cli.config_defaults import ADMISSIONS_STRANDED_MAX_AGE_S

logger = logging.getLogger(__name__)


def is_unattended(row) -> bool:
    """True for an admission no person submitted (so nobody can be asked to resend it)."""
    return is_unattended_admission(row)


def _unattended_unknown(rows):
    return [row for row in rows if row['status'] == 'unknown' and is_unattended(row)]


def settle_recovered_unattended(db, epoch) -> int:
    """Boot recovery, right after ``recover_session_inputs`` fenced lost turns ``unknown`` and before
    any FIFO is scheduled: settle every unattended one. Synchronous; runs off the owner loop."""
    from agent.turn_failure_copy import AUTOMATION_INTERRUPTED_NOTICE
    from gateway.session_ingress_media import release_admission_media
    from gateway.session_results import close_discarded_turn
    from hermes_state_runtime import RuntimeStoreError, _row, resolve_unknown_session_input
    with db._read_ctx() as conn:
        rows = [_row(r) for r in conn.execute(
            "SELECT * FROM session_admissions WHERE status='unknown' ORDER BY seq").fetchall()]
    settled = 0
    for row in _unattended_unknown(rows):
        try:
            resolve_unknown_session_input(
                db, epoch=epoch, admission_id=row['admission_id'], generation=row['generation'],
                _terminal_write=lambda conn, lost: close_discarded_turn(db, conn, lost, AUTOMATION_INTERRUPTED_NOTICE))
        except RuntimeStoreError as exc:
            logger.warning('Lost automation admission %s left unknown: %s', row['admission_id'], exc.reason)
            continue
        release_admission_media(db, row['admission_id'])
        settled += 1
        logger.info('Lost automation admission %s on session %s settled interrupted (not replayed)',
                    row['admission_id'], row['target_session_id'])
    return settled


async def settle_unattended_unknown(authority, ref) -> bool:
    """The drain found an ``unknown`` head (fenced in this owner, e.g. a lost managed worker):
    settle the unattended ones through the owner's resolution. True when any settled, so the
    drain re-reads its FIFO instead of pausing; a person's ``unknown`` row still pauses it."""
    import asyncio

    from agent.turn_failure_copy import AUTOMATION_INTERRUPTED_NOTICE
    from hermes_state_runtime import RuntimeStoreError, list_session_admissions
    rows = await asyncio.to_thread(list_session_admissions, authority.db, session_id=ref.session_id)
    settled = False
    for row in _unattended_unknown(rows):
        try:
            await authority.resolve_unknown_as_owner(ref, row['admission_id'], row['generation'],
                                                     notice=AUTOMATION_INTERRUPTED_NOTICE)
        except RuntimeStoreError as exc:
            logger.warning('Lost automation admission %s left unknown: %s', row['admission_id'], exc.reason)
            continue
        settled = True
    return settled


def stranded_max_age_s(runner) -> float:
    """Seconds a queued row may outlive its conversation before it is settled interrupted
    (``gateway.admissions_stranded_max_age_seconds`` overrides the default; 0 disables the reaper)."""
    config = getattr(runner, 'config', None)
    value = getattr(config, 'admissions_stranded_max_age_seconds', None)
    return float(ADMISSIONS_STRANDED_MAX_AGE_S) if value is None else max(float(value), 0.0)


def reap_recovered_stranded(db, epoch, *, max_age_s: float) -> int:
    """Boot sweep: settle the unattended queued rows of a conversation whose paused FIFO nobody will
    resolve. The drain's own reaper only runs when a drain runs, and an abandoned chat (transcript
    ended, FIFO paused on a person's lost ``unknown`` turn nobody comes back to answer) is never
    drained again -- so that case, the one the stranded-admissions alert kept firing on, is only
    reachable here. Runs after ``settle_recovered_unattended``: a session whose unattended head just
    settled has claimable followers and is not swept, only a session still holding an ``unknown`` row.
    """
    if max_age_s <= 0:
        return 0
    from gateway.session_ingress_media import release_admission_media
    from hermes_state_runtime import expire_stranded_admissions
    with db._read_ctx() as conn:
        targets = [row[0] for row in conn.execute(
            "SELECT DISTINCT target_session_id FROM session_admissions WHERE status='queued' "
            "AND target_session_id IN (SELECT target_session_id FROM session_admissions "
            "WHERE status='unknown')").fetchall()]
    if not targets:
        return 0
    rows = expire_stranded_admissions(db, epoch=epoch, targets=targets, max_age_s=max_age_s)
    for row in rows:
        logger.warning(
            'Stranded admission %s on session %s settled interrupted at boot: its conversation ended '
            'more than %.0fs ago and nothing drains it (%s)', row['admission_id'],
            row['target_session_id'], max_age_s, row['principal_id'])
        try:
            release_admission_media(db, row['admission_id'])
        except Exception:
            logger.exception('Releasing the media of stranded admission %s failed', row['admission_id'])
    return len(rows)
