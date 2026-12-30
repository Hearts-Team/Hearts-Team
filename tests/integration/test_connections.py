"""갱신 토큰의 암호화, 저장, 삭제. 토큰은 모두 지어낸 값이고 AWS에 연결하지 않는다."""

import json
from uuid import uuid4

import boto3
import pytest
import sqlalchemy as sa
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.stub import Stubber

from app.contracts import Scope
from app.integration.connections import (
    GMAIL,
    ConnectionStore,
    TokenCipher,
    TokenUnavailable,
    TokenUnreadable,
    connections,
    metadata,
)
from tests.proactivity.conftest import connect  # noqa: F401

ME = Scope(user_id=uuid4(), assistant_id=uuid4())
OTHER = Scope(user_id=uuid4(), assistant_id=uuid4())
CLIENT = "web.apps.example"


def error(code, operation="Decrypt"):
    return ClientError({"Error": {"Code": code, "Message": "made-up-secret"}}, operation)


class FakeKms:
    """맥락이 다르거나 모르는 암호문이면 실제 KMS처럼 거절한다."""

    def __init__(self):
        self.failure = None
        self._sealed = {}

    def encrypt(self, KeyId, Plaintext, EncryptionContext):
        if self.failure:
            raise self.failure
        blob = uuid4().bytes
        self._sealed[blob] = (KeyId, json.dumps(EncryptionContext, sort_keys=True), Plaintext)
        return {"CiphertextBlob": blob}

    def decrypt(self, KeyId, CiphertextBlob, EncryptionContext):
        if self.failure:
            raise self.failure
        key, context, plaintext = self._sealed.get(CiphertextBlob, (None, None, None))
        if (key, context) != (KeyId, json.dumps(EncryptionContext, sort_keys=True)):
            raise error("InvalidCiphertextException")
        return {"Plaintext": plaintext}


@pytest.fixture
def kms():
    return FakeKms()


@pytest.fixture
def engine(connect):  # noqa: F811
    engine = connect()
    metadata.create_all(engine)
    return engine


@pytest.fixture
def store(engine, kms):
    return ConnectionStore(engine, TokenCipher(kms, "fake-key"))


def token(store, owner=ME):
    return store.refresh_token(owner, GMAIL, store.load(owner, GMAIL))


def test_saved_token_comes_back_only_to_its_owner(store):
    store.save(ME, GMAIL, CLIENT, "fake-token")
    assert token(store) == "fake-token"
    assert store.load(ME, GMAIL).client_id == CLIENT
    assert store.load(OTHER, GMAIL) is None
    assert store.load(ME, "calendar") is None


def test_database_and_repr_never_hold_the_token(store, engine):
    store.save(ME, GMAIL, CLIENT, "fake-token")
    with engine.connect() as conn:
        row = conn.execute(sa.select(connections)).one()
    assert b"fake-token" not in row.encrypted_token
    assert "fake-token" not in str(row)


def test_reconnecting_replaces_the_token(store, engine):
    store.save(ME, GMAIL, CLIENT, "old")
    store.save(ME, GMAIL, CLIENT, "new")
    assert token(store) == "new"
    with engine.connect() as conn:
        assert conn.scalar(sa.select(sa.func.count()).select_from(connections)) == 1


def test_ciphertext_moved_to_another_user_does_not_open(store, engine):
    store.save(ME, GMAIL, CLIENT, "mine")
    store.save(OTHER, GMAIL, CLIENT, "theirs")
    with engine.begin() as conn:
        stolen = conn.scalar(
            sa.select(connections.c.encrypted_token).where(connections.c.user_id == ME.user_id)
        )
        conn.execute(
            connections.update()
            .where(connections.c.user_id == OTHER.user_id)
            .values(encrypted_token=stolen)
        )
    with pytest.raises(TokenUnreadable):
        token(store, OTHER)


def test_disconnecting_deletes_only_my_row(store):
    store.save(ME, GMAIL, CLIENT, "mine")
    store.save(OTHER, GMAIL, CLIENT, "theirs")
    assert store.delete(ME, GMAIL)
    assert store.load(ME, GMAIL) is None
    assert not store.delete(ME, GMAIL)
    assert token(store, OTHER) == "theirs"


@pytest.mark.parametrize(
    "failure",
    [
        error("ThrottlingException"),
        error("AccessDeniedException"),
        EndpointConnectionError(endpoint_url="https://kms.invalid"),
    ],
)
def test_kms_outage_keeps_the_connection_and_still_allows_disconnecting(store, kms, failure):
    store.save(ME, GMAIL, CLIENT, "old")
    kms.failure = failure
    with pytest.raises(TokenUnavailable) as caught:
        token(store)
    assert "made-up-secret" not in str(caught.value)
    with pytest.raises(TokenUnavailable):
        store.save(ME, GMAIL, CLIENT, "new")
    kms.failure = None
    assert token(store) == "old"
    kms.failure = failure
    assert store.delete(ME, GMAIL)


def test_requests_match_the_real_kms_api():
    """대역이 놓칠 수 있는 인자 이름과 형식을 botocore의 KMS 명세로 확인한다."""
    client = boto3.client(
        "kms", region_name="ap-northeast-2", aws_access_key_id="x", aws_secret_access_key="x"
    )
    context = {
        "user_id": str(ME.user_id),
        "assistant_id": str(ME.assistant_id),
        "service": GMAIL,
    }
    cipher = TokenCipher(client, "fake-key")
    with Stubber(client) as stub:
        stub.add_response(
            "encrypt",
            {"CiphertextBlob": b"sealed"},
            {"KeyId": "fake-key", "Plaintext": b"fake-token", "EncryptionContext": context},
        )
        stub.add_response(
            "decrypt",
            {"Plaintext": b"fake-token"},
            {"KeyId": "fake-key", "CiphertextBlob": b"sealed", "EncryptionContext": context},
        )
        assert cipher.encrypt(ME, GMAIL, "fake-token") == b"sealed"
        assert cipher.decrypt(ME, GMAIL, b"sealed") == "fake-token"
        stub.assert_no_pending_responses()
