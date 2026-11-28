"""认证故障注入；不连接数据库、Redis 或任何外部服务。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, OperationalError, TimeoutError

from app.core import security
from app.core.exceptions import BusinessException, register_exception_handlers
from app.crud import user as user_crud
from app.schemas.auth import LoginIn, RegisterIn
from app.services import auth_service


def db_error(code=2013, invalidated=True):
    return OperationalError('SELECT secret', {'password': 'must-not-leak'},
                            Exception(code, 'private-host'), connection_invalidated=invalidated)


def session():
    return SimpleNamespace(
        execute=AsyncMock(), invalidate=AsyncMock(), close=AsyncMock(),
        commit=AsyncMock(), rollback=AsyncMock(), refresh=AsyncMock(), add=Mock(),
        in_transaction=Mock(return_value=False), new=[], dirty=[], deleted=[],
    )


@pytest.mark.parametrize('lookup,arg', [(user_crud.get_by_username, 'fixture'), (user_crud.get_by_id, 1)])
def test_disconnected_auth_read_recovers_once(lookup, arg):
    async def run():
        db = session()
        user = object()
        db.execute.side_effect = [db_error(), Mock(scalar_one_or_none=Mock(return_value=user))]
        assert await lookup(db, arg) is user
        assert db.execute.await_count == 2
        db.invalidate.assert_awaited_once()
    asyncio.run(run())


def test_persistent_failure_is_not_retried_forever():
    async def run():
        db = session()
        db.execute.side_effect = db_error()
        with pytest.raises(OperationalError):
            await user_crud.get_by_username(db, 'fixture')
        assert db.execute.await_count == 2
    asyncio.run(run())


@pytest.mark.parametrize('existing_transaction,code', [(True, 2013), (False, 1054)])
def test_existing_transaction_and_sql_errors_are_never_replayed(existing_transaction, code):
    async def run():
        db = session()
        db.in_transaction.return_value = existing_transaction
        db.execute.side_effect = db_error(code, invalidated=code == 2013)
        with pytest.raises(OperationalError):
            await user_crud.get_by_username(db, 'fixture')
        assert db.execute.await_count == 1
        db.invalidate.assert_not_called()
    asyncio.run(run())


@pytest.mark.parametrize('exc,status', [(db_error(), 503), (TimeoutError('pool full'), 503), (db_error(1054, False), 500)])
def test_database_http_errors_are_classified_and_redacted(exc, status):
    app = FastAPI()
    register_exception_handlers(app)
    @app.get('/auth-fixture')
    async def endpoint():
        raise exc
    with TestClient(app) as client:
        response = client.get('/auth-fixture')
    assert response.status_code == status
    assert response.json()['code'] == status
    assert 'private-host' not in response.text and 'must-not-leak' not in response.text
    assert response.headers.get('retry-after') == ('3' if status == 503 else None)


def test_registration_race_is_a_conflict_and_does_not_retry_insert():
    async def run():
        db = session()
        conflict = IntegrityError('INSERT', {}, Exception(1062, 'duplicate'))
        with patch.object(user_crud, 'get_by_username', AsyncMock(return_value=None)), \
             patch.object(user_crud, 'create', AsyncMock(side_effect=conflict)) as create, \
             patch.object(auth_service.passwd_crypto, 'decrypt_password', return_value='fixture-password'), \
             patch.object(security, 'hash_password', return_value='hash'):
            with pytest.raises(BusinessException) as caught:
                await auth_service.register(db, RegisterIn(username='fixture', password='cipher'))
            assert caught.value.code == 409
            create.assert_awaited_once()
            db.rollback.assert_awaited_once()
    asyncio.run(run())


def test_registration_does_not_read_after_committing():
    async def run():
        db = session()
        user = object()
        assert await user_crud.create(db, user) is user
        db.commit.assert_awaited_once()
        db.refresh.assert_not_called()
        db.execute.assert_not_called()
    asyncio.run(run())


def test_registration_commit_failure_is_not_replayed():
    async def run():
        db = session()
        db.commit.side_effect = db_error()
        with pytest.raises(OperationalError):
            await user_crud.create(db, object())
        db.commit.assert_awaited_once()
    asyncio.run(run())


def test_long_unicode_password_is_a_validation_error():
    async def run():
        with patch.object(user_crud, 'get_by_username', AsyncMock(return_value=None)), \
             patch.object(auth_service.passwd_crypto, 'decrypt_password', return_value='密' * 25):
            with pytest.raises(BusinessException) as caught:
                await auth_service.register(session(), RegisterIn(username='fixture', password='cipher'))
            assert caught.value.code == 400
    asyncio.run(run())


def test_long_password_and_invalid_hash_do_not_raise_500():
    assert security.verify_password('密' * 25, 'invalid') is False
    assert security.verify_password('password', 'invalid') is False
    hashed = security.hash_password('fixture-password')
    assert security.verify_password('fixture-password', hashed)
    assert not security.verify_password('wrong', hashed)


def test_login_returns_connection_before_password_check():
    async def run():
        db = session()
        user = SimpleNamespace(id=1, hashed_password='hash')
        def verify(*args):
            db.close.assert_awaited_once()
            return True
        with patch.object(user_crud, 'get_by_username', AsyncMock(return_value=user)), \
             patch.object(auth_service.passwd_crypto, 'decrypt_password', return_value='password'), \
             patch.object(security, 'verify_password', side_effect=verify), \
             patch.object(auth_service.rate_limit, 'check_login_allowed', AsyncMock()), \
             patch.object(auth_service.rate_limit, 'clear_login_failures', AsyncMock()):
            token = await auth_service.login(db, LoginIn(username='fixture', password='cipher'), '127.0.0.1')
            assert security.decode_access_token(token) == 1
    asyncio.run(run())


def test_created_user_can_be_serialized_without_refresh():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.models.user import User
    from app.schemas.user import UserOut

    async def run():
        engine = create_engine('sqlite://')
        User.__table__.create(engine)
        try:
            with Session(engine, expire_on_commit=False) as actual:
                async def commit():
                    actual.commit()
                db = SimpleNamespace(add=actual.add, commit=commit)
                user = await user_crud.create(db, User(
                    username='fixture', hashed_password='hash', nickname='fixture',
                ))
                actual.expunge(user)
                result = UserOut.model_validate(user)
                assert result.id == 1 and result.created_at is not None
                assert result.email is None and result.avatar_url is None
        finally:
            engine.dispose()
    asyncio.run(run())
