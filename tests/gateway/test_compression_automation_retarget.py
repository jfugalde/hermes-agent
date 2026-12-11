"""Normal compression rotation keeps a queued local automation admissible on the continuation.

The LOCAL FIFO owner is the route's receipt id and survives a split, and the descriptor's
``target`` names the transcript the producer knew: ``check_local_automation`` accepts a row whose
target was compressed into the route's live session (``get_compression_tip``). So a process
completion queued before the split still delivers to the child, and no retarget write is needed on
a normal compression rotation (only the compression-EXHAUSTION reset rotates the owner and
retargets, ``_reset_and_retarget_local``). A user boundary is never followed.
"""
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, SessionStore
from gateway.session_authority import LiveSession, initialize_session_authority
from gateway.session_automation import check_local_automation, restore_local_automation
from gateway.session_contract import SessionRef
from hermes_state_runtime import RuntimeStoreError, admit_session_input

IDENTITY = '["completion","proc_1",1796862596]'


async def _local_authority(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(_session_db=store._db, session_store=store, _draining=False,
                             _handle_message=None, _adapter_for_source=lambda source: None)
    source = SessionSource(platform=Platform.LOCAL, chat_id='bot-chat')
    entry = store.get_or_create_session(source)
    authority = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
    authority.sessions[entry.session_id] = LiveSession(source, entry.session_key)
    return store, authority, entry


def _completion(db, epoch, entry, target):
    return admit_session_input(db, epoch=epoch, principal_id='automation:' + entry.session_key,
        session_id=entry.session_id, request_id=IDENTITY,
        payload={'text': 'PROCESS DONE', 'local_automation_v1': {
            'identity': IDENTITY, 'owner': entry.session_id, 'route': entry.session_key,
            'target': target}})


@pytest.mark.asyncio
async def test_a_completion_queued_before_a_compression_split_admits_on_the_child(tmp_path, monkeypatch):
    store, authority, entry = await _local_authority(tmp_path, monkeypatch)
    root = entry.session_id
    try:
        row = _completion(authority.db, authority.epoch, entry, root)
        # Compression: the route's transcript continues in a child; the root ends BY compression.
        authority.db.create_session('child', source='local', parent_session_id=root)
        authority.db.end_session(root, 'compression')
        entry.session_id = 'child'
        store._save()
        ref = SessionRef('p', root)
        assert authority.db.get_compression_tip(root) == 'child'
        check_local_automation(authority, ref, row)  # follows the tip: no retarget needed
        event = restore_local_automation(authority, ref, row)
        assert event.metadata['gateway_session_id'] == 'child'
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_user_boundary_rotation_is_never_followed(tmp_path, monkeypatch):
    store, authority, entry = await _local_authority(tmp_path, monkeypatch)
    try:
        row = _completion(authority.db, authority.epoch, entry, entry.session_id)
        authority.db.create_session('fresh', source='local')
        entry.session_id = 'fresh'
        store._save()
        with pytest.raises(RuntimeStoreError) as refused:
            check_local_automation(authority, SessionRef('p', root_of(row)), row)
        assert refused.value.reason == 'admission_conflict'
    finally:
        store.close_all_db_handles()


def root_of(row):
    return row['target_session_id']
