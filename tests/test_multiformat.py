from pathlib import Path
from threading import Event

import pytest

import ebook_converter as ec
from webapp import create_app
from webapp.api import public_task


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(ec, 'find_engine', lambda: None)
    app = create_app(base_dir=tmp_path, testing=True)
    manager = app.extensions['task_manager']
    manager.resolve_engine = lambda: 'fake'
    uid = manager.store_upload('book.epub', data=b'book')['id']
    calls = []

    def convert(engine, src, dst, **kwargs):
        calls.append(dst.suffix)
        dst.write_bytes(Path(src).read_bytes())
        if dst.suffix == '.pdf' and calls.count('.pdf') == 1:
            return ec.STATUS_FAILED, 'failure'
        return ec.STATUS_OK, dst.name

    monkeypatch.setattr(ec, 'convert_file', convert)
    yield app.test_client(), manager, uid, tmp_path / 'converted', calls
    assert manager.wait_idle(5)


def test_order_partial_failure_and_single_retry(env):
    client, manager, uid, out, calls = env
    second = manager.store_upload('other.txt', data=b'other')['id']
    response = client.post('/api/convert', json={
        'upload_ids': [uid, second], 'formats': [' PDF ', 'epub', 'pdf', 'mobi']})
    assert response.status_code == 201
    assert manager.wait_idle(5)
    tasks = manager.snapshot()[1]
    assert [t['format_out'] for t in tasks] == ['pdf', 'epub', 'mobi'] * 2
    assert [t['status'] for t in tasks] == ['failed', 'skipped', 'done'] + ['done'] * 3
    assert not (out / 'book.pdf').exists()
    retry = client.post('/api/convert', json={'upload_ids': [uid], 'format': 'pdf'})
    assert manager.wait_idle(5)
    assert retry.get_json()['tasks'][0]['id'] not in {t['id'] for t in tasks}
    assert calls == ['.pdf', '.mobi', '.pdf', '.epub', '.mobi', '.pdf']
    assert (out / 'book.pdf').read_bytes() == b'book'


@pytest.mark.parametrize('body', [
    {'format': 'mobi', 'formats': ['pdf']}, {'formats': ['mobi', 'bad']},
    {'formats': 'pdf'}, {'formats': []}, {'format': ['pdf']}, {'formats': ['pdf', 1]},
    {'format': 'pdf', 'upload_ids': []}, {'format': 'mobi', 'overwrite': 'false'},
    {'format': 'pdf', 'preset': ''}, {'format': 'pdf', 'output_dir': []},
])
def test_invalid_batch_creates_nothing(env, body):
    client, manager, *_ = env
    assert client.post('/api/convert', json=body).status_code == 400
    assert manager.snapshot()[1] == []


@pytest.mark.parametrize('issue', ['missing', 'removed', 'conflict', 'file'])
def test_validation_is_atomic(env, issue):
    client, manager, uid, out, _ = env
    other = manager.store_upload('BOOK.txt', data=b'other')['id']
    body = {'format': 'mobi', 'upload_ids': [uid, other], 'overwrite': True}
    if issue == 'missing':
        body['upload_ids'] = [uid, 'missing']
    if issue == 'removed':
        manager.remove_uploads([other])
    if issue == 'file':
        out.write_bytes(b'existing')
        body['upload_ids'] = [uid]
    assert client.post('/api/convert', json=body).status_code == 400
    assert manager.snapshot()[1] == []


def test_overwrite_failure_preserves_previous_output(env):
    client, manager, _, out, _ = env
    out.mkdir()
    old = out / 'book.pdf'
    old.write_bytes(b'old')
    assert client.post('/api/convert', json={'format': 'pdf', 'overwrite': True}).status_code == 201
    assert manager.wait_idle(5)
    assert list(out.iterdir()) == [old]
    assert old.read_bytes() == b'old'


def test_same_name_new_upload_cannot_replace_success(env):
    _, manager, uid, out, _ = env
    manager.create_tasks([uid], 'mobi', out)
    assert manager.wait_idle(5)
    other = manager.store_upload('book.epub', data=b'other')['id']
    task, = manager.create_tasks([other], 'mobi', out, overwrite=True)
    assert manager.wait_idle(5)
    assert task['status'] == 'skipped'
    assert (out / 'book.mobi').read_bytes() == b'book'


def test_cancel_queued_and_late_engine_success(env, monkeypatch):
    client, manager, uid, out, calls = env
    started, release = Event(), Event()

    def slow(engine, src, dst, **kwargs):
        calls.append(dst.suffix)
        dst.write_bytes(b'partial')
        started.set()
        assert release.wait(5)
        return ec.STATUS_OK, 'ok'

    monkeypatch.setattr(ec, 'convert_file', slow)
    first, second, third = manager.create_tasks([uid], ['pdf', 'mobi', 'azw3'], out)
    try:
        assert started.wait(5)
        for task in (second, first):
            assert client.post('/api/cancel', json={'task_id': task['id']}).status_code == 200
        assert second['status'] == 'cancelled'
    finally:
        release.set()
    assert manager.wait_idle(5)
    assert [first['status'], third['status']] == ['cancelled', 'done']
    assert calls == ['.pdf', '.azw3']
    assert list(out.iterdir()) == [out / 'book.azw3']


@pytest.mark.parametrize('phase', ['before', 'poll', 'publish', 'exception'])
def test_usb_guard_fails_closed(env, tmp_path, monkeypatch, phase):
    _, manager, _, out, calls = env
    src = tmp_path / 'usb.txt'
    src.write_bytes(b'book')
    online = phase != 'before'

    def guard():
        if not online and phase == 'exception':
            raise OSError('gone')
        return online

    def convert(engine, source, dst, cancel_check, **kwargs):
        nonlocal online
        calls.append(dst.suffix)
        dst.write_bytes(b'partial')
        online = False
        if phase == 'poll':
            assert cancel_check()
            online = True
        return ec.STATUS_OK, 'ok'

    monkeypatch.setattr(ec, 'convert_file', convert)
    task, = manager.create_path_tasks([src], 'pdf', out, [tmp_path], device_id='A', guard=guard)
    assert manager.wait_idle(5)
    result = public_task(task)
    assert (result['source'], result['device_id'], result['status']) == ('usb', 'A', 'cancelled')
    assert calls == ([] if phase == 'before' else ['.pdf'])
    assert not out.exists() or not list(out.iterdir())


def test_no_clobber_when_destination_appears_during_conversion(env, monkeypatch):
    _, manager, uid, out, _ = env

    def convert(engine, src, dst, **kwargs):
        (out / 'book.mobi').write_bytes(b'external')
        dst.write_bytes(b'new')
        return ec.STATUS_OK, 'ok'

    monkeypatch.setattr(ec, 'convert_file', convert)
    task, = manager.create_tasks([uid], 'mobi', out)
    assert manager.wait_idle(5)
    assert task['status'] == 'skipped'
    assert (out / 'book.mobi').read_bytes() == b'external'


def test_overwrite_does_not_replace_another_input(env, tmp_path):
    _, manager, _, out, _ = env
    out.mkdir()
    source, other = tmp_path / 'a.txt', out / 'a.mobi'
    source.write_bytes(b'input')
    other.write_bytes(b'source')
    first, _ = manager.create_path_tasks([source, other], 'mobi', out, [tmp_path], overwrite=True)
    assert manager.wait_idle(5)
    assert first['status'] == 'skipped'
    assert other.read_bytes() == b'source'


def test_failed_source_does_not_reserve_destination(env):
    _, manager, uid, out, _ = env
    manager.create_tasks([uid], 'pdf', out)
    assert manager.wait_idle(5)
    other = manager.store_upload('book.txt', data=b'other')['id']
    task, = manager.create_tasks([other], 'pdf', out)
    assert manager.wait_idle(5)
    assert task['status'] == 'done'
    assert (out / 'book.pdf').read_bytes() == b'other'


def test_guard_checked_again_after_engine_lookup(env, tmp_path):
    _, manager, _, out, calls = env
    src = tmp_path / 'source.txt'
    src.write_bytes(b'input')
    lookups = []

    def lookup():
        lookups.append('resolve')
        return 'fake'

    manager.resolve_engine = lookup
    task, = manager.create_path_tasks([src], 'mobi', out, [tmp_path], device_id='A',
                                      guard=lambda: len(lookups) < 2)
    assert manager.wait_idle(5)
    assert task['status'] == 'cancelled'
    assert not calls
    assert not out.exists()


def test_guard_failure_during_engine_exception_is_cancellation(env, tmp_path, monkeypatch):
    _, manager, _, out, _ = env
    src = tmp_path / 'source.txt'
    src.write_bytes(b'input')
    online = True

    def disconnected(engine, source, dst, **kwargs):
        nonlocal online
        online = False
        dst.write_bytes(b'partial')
        raise RuntimeError('disconnected')

    monkeypatch.setattr(ec, 'convert_file', disconnected)
    task, = manager.create_path_tasks([src], 'mobi', out, [tmp_path], guard=lambda: online)
    assert manager.wait_idle(5)
    assert task['status'] == 'cancelled'
    assert not list(out.iterdir())


def test_assistant_collision_only_skips_conflicting_item(env, tmp_path):
    client, manager, _, out, calls = env
    paths = [tmp_path / name for name in ('first.epub', 'book.txt', 'book.epub')]
    for path in paths:
        path.write_bytes(b'input')
    response = client.post('/api/assistant/convert', json={
        'paths': [str(path) for path in paths] + ['relative'], 'format': 'mobi', 'overwrite': True})
    assert response.status_code == 201
    assert len(response.get_json()['accepted']) == 3
    assert len(response.get_json()['rejected']) == 1
    assert manager.wait_idle(5)
    assert [t['status'] for t in manager.snapshot()[1]] == ['done', 'done', 'skipped']
    assert calls == ['.mobi', '.mobi']


@pytest.mark.parametrize('route', ['/api/convert', '/api/assistant/convert', '/api/ocr'])
def test_nested_upload_directory_rejected(env, route, monkeypatch):
    client, manager, *_ = env
    monkeypatch.setattr('webapp.ocr.ocr_available', lambda: True)
    dst = manager.upload_dir / 'subdir'
    src = manager.upload_dir / 'book.pdf'
    src.write_bytes(b'input')
    response = client.post(route, json={'format': 'pdf', 'output_dir': str(dst),
                                        'paths': [str(src)]})
    assert response.status_code == 400
    assert not manager.snapshot()[1] and not dst.exists()


def test_unusable_destination_rejected_before_enqueue(env, monkeypatch):
    client, manager, _, out, _ = env
    mkdir = Path.mkdir

    def deny(path, *args, **kwargs):
        if path == out:
            raise PermissionError('read-only')
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'mkdir', deny)
    assert client.post('/api/convert', json={'format': 'pdf'}).status_code == 400
    assert not manager.snapshot()[1]
