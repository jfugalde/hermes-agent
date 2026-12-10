"""A queued admission whose conversation really ended can never be claimed.

Only unattended admissions are ever discarded: a cron fire, a LOCAL automation
delivery, a webhook delivery or a Kanban card attempt. A person's saved message
is never discarded -- the pause path announced it and its Discard admits it.
"""
import asyncio
import queue
import time
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, SessionStore
from gateway.session_authority import LiveSession, initialize_session_authority
from gateway.session_contract import SessionRef, Submission
from gateway.session_controls import AuthorityConnection
from hermes_state_runtime import (
    admit_session_input, begin_runtime_epoch, claim_session_input, expire_stranded_admissions,
    list_session_admissions,
)
from tests.waiting import async_wait_until

HOUR = 3600.0


class Peer:
    def __init__(self):
        self.frames = queue.Queue()

    def write(self, frame):
        self.frames.put(frame)
        return True


def _runner(tmp_path, monkeypatch, executed, config=None):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    store = SessionStore(tmp_path / 'sessions', config or GatewayConfig())

    async def answer(event):
        from gateway.session_results import execution_result
        executed.append(event.text)
        execution_result.get()['result'] = {'final_response': 'ACK_' + event.text, 'completed': True, 'messages': []}
        return 'ACK_' + event.text

    runner = SimpleNamespace(_session_db=store._db, session_store=store, _draining=False,
                             _handle_message=answer, _adapter_for_source=lambda source: None,
                             config=config or GatewayConfig())
    return store, runner


def _end_ago(db, session_id, reason, age_s):
    stamp = time.time() - age_s
    db._execute_write(lambda conn: conn.execute(
        "UPDATE sessions SET ended_at=?, end_reason=? WHERE id=?", (stamp, reason, session_id)))


def _statuses(db, session_id='s'):
    return {row['admission_id']: (row['status'], row['outcome'])
            for row in list_session_admissions(db, session_id=session_id, pending_only=False)}


def _queued(db, epoch, *, session_id='s', request_id='notice', principal='automation:agent:main:telegram:dm:s'):
    return admit_session_input(db, epoch=epoch, principal_id=principal,
                               session_id=session_id, request_id=request_id, payload={'text': 'NOTE'})


def _person(db, epoch, *, session_id='s', request_id='person'):
    return admit_session_input(db, epoch=epoch, principal_id='local:human',
                               session_id=session_id, request_id=request_id, payload={'text': 'NOTE'})


def test_ended_conversation_settles_queued_rows_interrupted(tmp_path, monkeypatch):
    store, _unused = _runner(tmp_path, monkeypatch, [])
    db = store._db
    db.create_session('s', source='telegram')
    try:
        epoch = begin_runtime_epoch(db, instance_id='owner-1')
        head = _queued(db, epoch, request_id='notice-1')
        claimed = claim_session_input(db, epoch=epoch, session_id='s')
        assert claimed['admission_id'] == head['admission_id']
        follower = _queued(db, epoch, request_id='notice-2')
        # The lost claim is a person's problem (``unknown``); the reaper never touches it.
        db._execute_write(lambda conn: conn.execute(
            "UPDATE session_admissions SET status='unknown' WHERE admission_id=?", (head['admission_id'],)))
        _end_ago(db, 's', 'user_exit', 2 * HOUR)
        expired = expire_stranded_admissions(db, epoch=epoch, targets=['s'], max_age_s=HOUR)
        assert [row['admission_id'] for row in expired] == [follower['admission_id']]
        statuses = _statuses(db)
        assert statuses[follower['admission_id']] == ('terminal', 'interrupted')
        assert statuses[head['admission_id']] == ('unknown', None)
    finally:
        store.close_all_db_handles()


def test_a_fresh_end_is_left_alone(tmp_path, monkeypatch):
    store, _unused = _runner(tmp_path, monkeypatch, [])
    db = store._db
    db.create_session('s', source='telegram')
    try:
        epoch = begin_runtime_epoch(db, instance_id='owner-1')
        row = _queued(db, epoch)
        _end_ago(db, 's', 'user_exit', 60)
        assert expire_stranded_admissions(db, epoch=epoch, targets=['s'], max_age_s=HOUR) == []
        assert _statuses(db)[row['admission_id']] == ('queued', None)
    finally:
        store.close_all_db_handles()


def test_a_compression_continuation_keeps_the_parents_queued_rows(tmp_path, monkeypatch):
    store, _unused = _runner(tmp_path, monkeypatch, [])
    db = store._db
    db.create_session('root', source='telegram')
    db.create_session('child', source='telegram', parent_session_id='root')
    try:
        epoch = begin_runtime_epoch(db, instance_id='owner-1')
        row = _queued(db, epoch, session_id='root')
        _end_ago(db, 'root', 'compression', 3 * HOUR)
        assert expire_stranded_admissions(db, epoch=epoch, targets=['root'], max_age_s=HOUR) == []
        assert _statuses(db, 'root')[row['admission_id']] == ('queued', None)
    finally:
        store.close_all_db_handles()


def test_zero_age_disables_the_reaper(tmp_path, monkeypatch):
    store, _unused = _runner(tmp_path, monkeypatch, [])
    db = store._db
    db.create_session('s', source='telegram')
    try:
        epoch = begin_runtime_epoch(db, instance_id='owner-1')
        row = _queued(db, epoch)
        _end_ago(db, 's', 'user_exit', 2 * HOUR)
        assert expire_stranded_admissions(db, epoch=epoch, targets=['s'], max_age_s=0) == []
        assert _statuses(db)[row['admission_id']] == ('queued', None)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_paused_fifo_settles_an_unattended_row_of_an_ended_conversation(tmp_path, monkeypatch):
    executed = []
    store, runner = _runner(tmp_path, monkeypatch, executed)
    db = store._db
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='gw10')
    db.create_session('s', source='telegram')
    first = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
    first.sessions['s'] = LiveSession(source, 's')
    ref = SessionRef('p', 's')
    actor = AuthorityConnection(first, Peer(), {'user_id': 'human'}).actor
    first._schedule = lambda scheduled: None
    head = await first.submit(actor, Submission('head', ref, {'text': 'HEAD'}, 'queue'))
    stranded = _queued(db, first.epoch, session_id='s', request_id='notice-2')
    claimed = claim_session_input(db, epoch=first.epoch, session_id='s')
    assert claimed['admission_id'] == head.admission_id
    second = await initialize_session_authority(runner, profile_id='p', instance_id='owner-2')
    second.sessions['s'] = LiveSession(source, 's')
    try:
        # The conversation ended at a user boundary two hours ago; the person's lost turn still holds
        # the FIFO. The row queued behind it can never run, so the paused drain settles it.
        _end_ago(db, 's', 'user_exit', 2 * HOUR)
        second._schedule(ref)
        live = second.sessions['s']
        await async_wait_until(lambda: live.task is not None and live.task.done(), what='drain paused')
        assert executed == []
        statuses = _statuses(db)
        assert statuses[head.admission_id] == ('unknown', None)
        assert statuses[stranded['admission_id']] == ('terminal', 'interrupted')
    finally:
        store.close_all_db_handles()


def test_a_message_a_person_sends_after_the_end_is_kept(tmp_path, monkeypatch):
    store, _unused = _runner(tmp_path, monkeypatch, [])
    db = store._db
    db.create_session('s', source='telegram')
    try:
        epoch = begin_runtime_epoch(db, instance_id='owner-1')
        head = _queued(db, epoch, request_id='notice-1')
        claimed = claim_session_input(db, epoch=epoch, session_id='s')
        assert claimed['admission_id'] == head['admission_id']
        follower = _person(db, epoch, request_id='person-1')
        db._execute_write(lambda conn: conn.execute(
            "UPDATE session_admissions SET status='unknown' WHERE admission_id=?",
            (head['admission_id'],)))
        _end_ago(db, 's', 'user_exit', 2 * HOUR)
        expired = expire_stranded_admissions(db, epoch=epoch, targets=['s'], max_age_s=HOUR)
        assert expired == []
        statuses = _statuses(db)
        assert statuses[follower['admission_id']] == ('queued', None)
        assert statuses[head['admission_id']] == ('unknown', None)
    finally:
        store.close_all_db_handles()


def test_an_unattended_row_admitted_after_the_end_is_settled(tmp_path, monkeypatch):
    store, _unused = _runner(tmp_path, monkeypatch, [])
    db = store._db
    db.create_session('s', source='telegram')
    try:
        epoch = begin_runtime_epoch(db, instance_id='owner-1')
        head = _queued(db, epoch, request_id='notice-1')
        claimed = claim_session_input(db, epoch=epoch, session_id='s')
        assert claimed['admission_id'] == head['admission_id']
        follower = _queued(db, epoch, request_id='notice-2')
        db._execute_write(lambda conn: conn.execute(
            "UPDATE session_admissions SET status='unknown' WHERE admission_id=?",
            (head['admission_id'],)))
        _end_ago(db, 's', 'user_exit', 2 * HOUR)
        expired = expire_stranded_admissions(db, epoch=epoch, targets=['s'], max_age_s=HOUR)
        assert [row['admission_id'] for row in expired] == [follower['admission_id']]
        statuses = _statuses(db)
        assert statuses[follower['admission_id']] == ('terminal', 'interrupted')
        assert statuses[head['admission_id']] == ('unknown', None)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_paused_fifo_keeps_a_persons_row_of_an_ended_conversation(tmp_path, monkeypatch):
    executed = []
    store, runner = _runner(tmp_path, monkeypatch, executed)
    db = store._db
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='gw10')
    db.create_session('s', source='telegram')
    first = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
    first.sessions['s'] = LiveSession(source, 's')
    ref = SessionRef('p', 's')
    actor = AuthorityConnection(first, Peer(), {'user_id': 'human'}).actor
    first._schedule = lambda scheduled: None
    head = await first.submit(actor, Submission('head', ref, {'text': 'HEAD'}, 'queue'))
    stranded = _person(db, first.epoch, session_id='s', request_id='notice-2')
    claimed = claim_session_input(db, epoch=first.epoch, session_id='s')
    assert claimed['admission_id'] == head.admission_id
    second = await initialize_session_authority(runner, profile_id='p', instance_id='owner-2')
    second.sessions['s'] = LiveSession(source, 's')
    try:
        _end_ago(db, 's', 'user_exit', 2 * HOUR)
        second._schedule(ref)
        live = second.sessions['s']
        await async_wait_until(lambda: live.task is not None and live.task.done(), what='drain paused')
        assert executed == []
        statuses = _statuses(db)
        assert statuses[head.admission_id] == ('unknown', None)
        assert statuses[stranded['admission_id']] == ('queued', None)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_the_zero_knob_disables_the_reaper_at_the_drain(tmp_path, monkeypatch):
    executed = []
    config = GatewayConfig(admissions_stranded_max_age_seconds=0)
    store, runner = _runner(tmp_path, monkeypatch, executed, config=config)
    db = store._db
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='gw10')
    db.create_session('s', source='telegram')
    first = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
    first.sessions['s'] = LiveSession(source, 's')
    ref = SessionRef('p', 's')
    actor = AuthorityConnection(first, Peer(), {'user_id': 'human'}).actor
    first._schedule = lambda scheduled: None
    head = await first.submit(actor, Submission('head', ref, {'text': 'HEAD'}, 'queue'))
    stranded = _queued(db, first.epoch, session_id='s', request_id='notice-2')
    claimed = claim_session_input(db, epoch=first.epoch, session_id='s')
    assert claimed['admission_id'] == head.admission_id
    second = await initialize_session_authority(runner, profile_id='p', instance_id='owner-2')
    second.sessions['s'] = LiveSession(source, 's')
    try:
        _end_ago(db, 's', 'user_exit', 2 * HOUR)
        second._schedule(ref)
        live = second.sessions['s']
        await async_wait_until(lambda: live.task is not None and live.task.done(), what='drain paused')
        assert executed == []
        statuses = _statuses(db)
        assert statuses[head.admission_id] == ('unknown', None)
        assert statuses[stranded['admission_id']] == ('queued', None)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_media_release_failure_does_not_strand_the_rest(tmp_path, monkeypatch):
    executed = []
    store, runner = _runner(tmp_path, monkeypatch, executed)
    db = store._db
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='gw10')
    db.create_session('s', source='telegram')
    first = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
    first.sessions['s'] = LiveSession(source, 's')
    ref = SessionRef('p', 's')
    actor = AuthorityConnection(first, Peer(), {'user_id': 'human'}).actor
    first._schedule = lambda scheduled: None
    head = await first.submit(actor, Submission('head', ref, {'text': 'HEAD'}, 'queue'))
    stranded_one = _queued(db, first.epoch, session_id='s', request_id='notice-2')
    stranded_two = _queued(db, first.epoch, session_id='s', request_id='notice-3')
    claimed = claim_session_input(db, epoch=first.epoch, session_id='s')
    assert claimed['admission_id'] == head.admission_id
    second = await initialize_session_authority(runner, profile_id='p', instance_id='owner-2')
    second.sessions['s'] = LiveSession(source, 's')
    try:
        _end_ago(db, 's', 'user_exit', 2 * HOUR)

        def boom(*args, **kwargs):
            raise OSError('boom')
        monkeypatch.setattr('gateway.session_ingress_media.release_admission_media', boom)

        loop = asyncio.get_running_loop()
        fut_one = loop.create_future()
        fut_two = loop.create_future()
        second.waiters[stranded_one['admission_id']] = fut_one
        second.waiters[stranded_two['admission_id']] = fut_two

        second._schedule(ref)
        live = second.sessions['s']
        await async_wait_until(lambda: live.task is not None and live.task.done(), what='drain paused')
        assert executed == []
        statuses = _statuses(db)
        assert statuses[head.admission_id] == ('unknown', None)
        assert statuses[stranded_one['admission_id']] == ('terminal', 'interrupted')
        assert statuses[stranded_two['admission_id']] == ('terminal', 'interrupted')
        assert fut_one.done()
        assert fut_two.done()
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_the_boot_sweep_settles_an_abandoned_chat_without_a_drain(tmp_path, monkeypatch):
    executed = []
    store, runner = _runner(tmp_path, monkeypatch, executed)
    db = store._db
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='gw10')
    db.create_session('s', source='telegram')
    first = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
    first.sessions['s'] = LiveSession(source, 's')
    ref = SessionRef('p', 's')
    actor = AuthorityConnection(first, Peer(), {'user_id': 'human'}).actor
    first._schedule = lambda scheduled: None
    head = await first.submit(actor, Submission('head', ref, {'text': 'HEAD'}, 'queue'))
    stranded = _queued(db, first.epoch, session_id='s', request_id='notice-2')
    claimed = claim_session_input(db, epoch=first.epoch, session_id='s')
    assert claimed['admission_id'] == head.admission_id
    db._execute_write(lambda conn: conn.execute(
        "UPDATE session_admissions SET status='unknown' WHERE admission_id=?",
        (head.admission_id,)))
    _end_ago(db, 's', 'user_exit', 2 * HOUR)

    second = await initialize_session_authority(runner, profile_id='p', instance_id='owner-2')
    second.sessions['s'] = LiveSession(source, 's')
    try:
        statuses = _statuses(db)
        assert statuses[head.admission_id] == ('unknown', None)
        assert statuses[stranded['admission_id']] == ('terminal', 'interrupted')
    finally:
        store.close_all_db_handles()
