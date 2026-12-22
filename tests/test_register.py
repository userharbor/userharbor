from datetime import timedelta

import pytest
from conftest import (
    SECRET_KEY,
    VALID_EMAIL,
    VALID_PASSWORD,
    VALID_USERNAME,
)

from userharbor.exceptions import (
    EmailAlreadyExistsError,
    InvalidEmailError,
    InvalidUsernameError,
    UsernameAlreadyExistsError,
    WeakPasswordError,
)
from userharbor.security import verify_password, verify_token
from userharbor.utils import utcnow


def test_register_creates_user_and_sends_verification(
    userharbor, store, email_sender
) -> None:
    before_register = utcnow()

    userharbor.register(VALID_USERNAME, VALID_EMAIL.upper(), VALID_PASSWORD)

    after_register = utcnow()

    stored_user = store.users[VALID_USERNAME]
    sent_verification = email_sender.sent_verifications[0]
    verification = store.email_verifications[stored_user.email_verification_token_hash]

    assert stored_user.username == VALID_USERNAME
    assert stored_user.email == VALID_EMAIL
    assert stored_user.password_hash != VALID_PASSWORD
    assert verify_password(VALID_PASSWORD, stored_user.password_hash)
    assert not stored_user.verified

    assert sent_verification.username == VALID_USERNAME
    assert sent_verification.email == VALID_EMAIL
    assert verify_token(
        sent_verification.verification_token,
        stored_user.email_verification_token_hash,
        SECRET_KEY,
    )
    assert verification.username == VALID_USERNAME
    assert before_register + timedelta(hours=24) <= verification.expires_at
    assert verification.expires_at <= after_register + timedelta(hours=24)


@pytest.mark.parametrize(
    "username",
    [
        "ab",
        "janek-123",
        "a" * 33,
    ],
)
def test_register_rejects_invalid_username(
    userharbor, store, email_sender, username
) -> None:
    with pytest.raises(InvalidUsernameError, match="Invalid username"):
        userharbor.register(username, VALID_EMAIL, VALID_PASSWORD)

    assert store.users == {}
    assert email_sender.sent_verifications == []


@pytest.mark.parametrize("username", ["a_b", "a" * 32])
def test_register_accepts_valid_username_at_default_validator_boundaries(
    userharbor, store, username
) -> None:
    userharbor.register(username, VALID_EMAIL, VALID_PASSWORD)

    assert username in store.users


def test_register_rejects_invalid_email(userharbor, store, email_sender) -> None:
    with pytest.raises(InvalidEmailError, match="Invalid email"):
        userharbor.register(VALID_USERNAME, "not-an-email", VALID_PASSWORD)

    assert store.users == {}
    assert email_sender.sent_verifications == []


def test_register_rejects_case_insensitive_existing_username(
    userharbor, store, email_sender, register_user
) -> None:
    registered_user = register_user()

    with pytest.raises(UsernameAlreadyExistsError, match="Username already exists"):
        userharbor.register(
            registered_user.username.upper(),
            "other@example.com",
            VALID_PASSWORD,
        )

    assert len(store.users) == 1
    assert len(email_sender.sent_verifications) == 1


def test_register_rejects_existing_email_with_different_case(
    userharbor, store, email_sender, register_user
) -> None:
    registered_user = register_user()

    with pytest.raises(EmailAlreadyExistsError, match="Email already exists"):
        userharbor.register("otheruser", registered_user.email.upper(), VALID_PASSWORD)

    assert list(store.users) == [registered_user.username]
    assert len(email_sender.sent_verifications) == 1


@pytest.mark.parametrize("error_type", [EmailAlreadyExistsError, UsernameAlreadyExistsError])
def test_register_propagates_conflict_at_insert(
    userharbor, store, email_sender, monkeypatch, error_type
) -> None:
    def reject_insert(request):
        raise error_type()

    monkeypatch.setattr(store, "create_user", reject_insert)

    with pytest.raises(error_type):
        userharbor.register(VALID_USERNAME, VALID_EMAIL, VALID_PASSWORD)

    assert email_sender.sent_verifications == []


@pytest.mark.parametrize(
    "password",
    [
        "Short1!",
        "nouppercase1!",
        "NOLOWERCASE1!",
        "NoNumber!",
        "NoSpecial1",
    ],
)
def test_register_rejects_weak_password(
    userharbor, store, email_sender, password
) -> None:
    with pytest.raises(WeakPasswordError, match="Weak password"):
        userharbor.register(VALID_USERNAME, VALID_EMAIL, password)

    assert store.users == {}
    assert email_sender.sent_verifications == []
