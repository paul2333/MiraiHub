"""Offline native-save and account-export regressions; no real dialogs/network."""
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from admin.export_files import atomic_stream_save
from admin.db import Base, get_db
from admin.models import Account
from admin.routers import accounts
from admin.security import require_admin
from desktop import export_files as native


def test_save_is_bounded_and_reports_real_path(tmp_path):
    class Source(io.BytesIO):
        def read(self, size=-1):
            assert size == 65536
            return super().read(size)
    content = b'a' * 200000
    target = tmp_path / 'backup.jsonl'
    result = atomic_stream_save(target, Source(content), len(content))
    assert target.read_bytes() == content
    assert result['path'] == str(target)
    assert result['directory'] == str(tmp_path)
    assert result['size'] == len(content)
    assert sorted(p.name for p in tmp_path.iterdir()) == ['backup.jsonl']


@pytest.mark.parametrize('kind', ['exception', 'truncated'])
def test_failed_save_preserves_old_backup_and_removes_partial(tmp_path, kind):
    target = tmp_path / 'backup.jsonl'
    target.write_bytes(b'previous-backup')
    source = io.BytesIO(b'short')
    if kind == 'exception':
        source = Mock()
        source.read.side_effect = [b'partial', OSError('disk failure')]
    with pytest.raises(OSError):
        atomic_stream_save(target, source, expected_size=100)
    assert target.read_bytes() == b'previous-backup'
    assert [p.name for p in tmp_path.iterdir()] == ['backup.jsonl']


def controller():
    return SimpleNamespace(_is_local_console_url=lambda: True,
                           current_generation=SimpleNamespace(ready=True, port=8790),
                           _confirm_ready=lambda generation: True,
                           _local_shell_token=lambda: 'synthetic-session', window=Mock())


def test_native_cancel_stops_before_download(monkeypatch):
    api = controller()
    monkeypatch.setattr(native, 'choose_export', lambda *args: None)
    opener = Mock()
    monkeypatch.setattr(native.urllib.request, 'build_opener', opener)
    assert native.save_account_export(api, 'a' * 32, 'backup.jsonl')['cancelled']
    opener.assert_not_called()


def test_native_download_then_reveal_tracks_only_successful_files(tmp_path, monkeypatch):
    api = controller()
    target = tmp_path / 'backup.jsonl'
    monkeypatch.setattr(native, 'choose_export', lambda *args: target)
    response = io.BytesIO(b'{"uid":"test"}\n')
    response.headers = {'Content-Length': str(len(response.getvalue()))}
    opener = Mock()
    opener.open.return_value = response
    monkeypatch.setattr(native.urllib.request, 'build_opener', lambda *args: opener)
    saved = native.save_account_export(api, 'a' * 32, 'backup.jsonl')
    assert saved['ok'] and saved['path'] == str(target)
    request = opener.open.call_args.args[0]
    assert request.full_url == 'http://127.0.0.1:8790/api/accounts/export-download?token=' + 'a' * 32
    assert request.get_header('X-admin-token') == 'synthetic-session'
    reveal = Mock(return_value=True)
    monkeypatch.setattr(native, 'reveal_file', reveal)
    assert native.reveal_export(api, str(target))['opened']
    assert not native.reveal_export(api, str(tmp_path / 'other.jsonl'))['opened']
    reveal.assert_called_once_with(target)


def test_native_rejects_non_console_and_changed_generation(monkeypatch):
    api = controller()
    picker = Mock()
    monkeypatch.setattr(native, 'choose_export', picker)
    api._is_local_console_url = lambda: False
    assert not native.save_account_export(api, 'a' * 32, 'a.jsonl')['ok']
    api._is_local_console_url = lambda: True
    api._confirm_ready = lambda generation: False
    assert not native.save_account_export(api, 'a' * 32, 'a.jsonl')['ok']
    picker.assert_not_called()


def test_restart_while_picker_is_open_does_not_download(monkeypatch, tmp_path):
    api = controller()
    def choose(*args):
        api.current_generation = SimpleNamespace(ready=True, port=8791)
        return tmp_path / 'backup.jsonl'
    monkeypatch.setattr(native, 'choose_export', choose)
    opener = Mock()
    monkeypatch.setattr(native.urllib.request, 'build_opener', opener)
    result = native.save_account_export(api, 'a' * 32, 'backup.jsonl')
    assert not result['ok']
    assert '重启' in result['error']
    opener.assert_not_called()


@pytest.fixture
def export_app(tmp_path, monkeypatch):
    engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    monkeypatch.setattr(accounts, 'SessionLocal', factory)
    monkeypatch.setattr(accounts, '_export_registry', {})
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    app = FastAPI()
    app.include_router(accounts.router)
    def db():
        with factory() as session:
            yield session
    app.dependency_overrides[get_db] = db
    app.dependency_overrides[require_admin] = lambda: True
    class Runner:
        def get(self, key): return None
        def start(self, key, total, worker, title):
            job = accounts.jobrunner.Job(key, total, title)
            job.result = worker(job)
            job.status = 'finished'
            return job
    monkeypatch.setattr(accounts.jobrunner, 'RUNNER', Runner())
    original = accounts.tempfile.mkstemp
    def mkstemp(**kw):
        kw.setdefault('dir', tmp_path)
        return original(**kw)
    monkeypatch.setattr(accounts.tempfile, 'mkstemp', mkstemp)
    with TestClient(app, client=('127.0.0.1', 10000)) as client:
        yield client, factory
    engine.dispose()


def test_export_roundtrip_multiline_large_ids_and_non_wb_client_format(export_app):
    client, factory = export_app
    with factory() as db:
        db.add_all([Account(name='test', uid=str(index), platform='qoder', auth_json=json.dumps(
            {'uid': 9007199254740993 + index, 'token': 'test'}, indent=2)) for index in range(503)])
        db.add(Account(name='broken', uid='broken', platform='qoder', auth_json='broken'))
        db.commit()
    response = client.post('/api/accounts/export-async', json={'all_platforms': True, 'format': 'client'})
    assert response.status_code == 200, response.text
    result = response.json()['result']
    assert result['count'] == 503 and result['skipped'] == 1
    assert result['filename'].endswith('.jsonl')
    download = client.get('/api/accounts/export-download', params={'token': result['file_token']})
    assert download.status_code == 200
    assert download.headers['cache-control'] == 'no-store'
    assert len(download.text.splitlines()) == 503
    records = accounts._parse_backup_records(download.text)
    assert len(records) == 503
    assert {row['uid'] for row in records} == set(range(9007199254740993, 9007199254741496))


def test_local_save_location_and_remote_server_guard(export_app, tmp_path, monkeypatch):
    client, _ = export_app
    source = tmp_path / 'source.jsonl'
    source.write_text('{"uid":"one"}\n', encoding='utf-8')
    token = accounts._export_register(str(source), 'accounts.jsonl')
    from admin import env_guard
    monkeypatch.setattr(env_guard, 'local_runtime', lambda: False)
    assert client.post('/api/accounts/export-save', json={'token': token}).status_code == 404
    monkeypatch.setattr(env_guard, 'local_runtime', lambda: True)
    response = client.post('/api/accounts/export-save', json={'token': token})
    assert response.status_code == 200, response.text
    result = response.json()
    assert Path(result['path']).parent == tmp_path / 'Downloads' / 'MiraiHub'
    assert Path(result['path']).read_bytes() == source.read_bytes()
    assert client.post('/api/accounts/export-save', json={'token': token, 'directory': str(tmp_path)}).status_code == 400
    assert client.post('/api/accounts/export-save', json={'token': 'expired'}).status_code == 404
    monkeypatch.setattr('admin.export_files.reveal_file', lambda path: True)
    assert client.post('/api/accounts/export-reveal', json={'token': token}).json()['opened']


def test_file_delivery_routes_require_admin():
    from inspect import signature
    from fastapi.params import Depends
    for handler in (accounts.export_save, accounts.export_reveal):
        assert any(isinstance(parameter.default, Depends) for parameter in signature(handler).parameters.values())


def test_legacy_raw_export_uses_canonical_backup(export_app):
    client, factory = export_app
    with factory() as db:
        db.add(Account(name='backup', uid='one', platform='qoder', auth_json='{"uid":"one"}'))
        db.commit()
    response = client.post('/api/accounts/export-async', json={'all_platforms': True, 'format': 'raw'})
    assert response.status_code == 200, response.text
    assert response.json()['result']['format'] == 'backup'
