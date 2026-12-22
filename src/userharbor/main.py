from collections.abc import Callable
from datetime import timedelta
from typing import Generic

from .exceptions import (
    EmailAlreadyExistsError,
    EmailAlreadyVerifiedError,
    InvalidCredentialsError,
    InvalidEmailError,
    InvalidPasswordResetTokenError,
    InvalidPermissionError,
    InvalidRoleError,
    InvalidSessionTokenError,
    InvalidUsernameError,
    InvalidVerificationTokenError,
    PermissionDeniedError,
    UnknownEmailError,
    UnknownPermissionError,
    UnknownRoleError,
    UnverifiedUserError,
    UsernameAlreadyExistsError,
    WeakPasswordError,
)
from .interfaces import CreateUserRequest, EmailSender, UserStore, UserT, UserToken
from .normalizations import normalize_email
from .rbac import PermissionManager, RoleManager
from .security import (
    generate_token,
    hash_password,
    hash_token,
    verify_password,
)
from .users import UserManager
from .utils import as_aware_utc, utcnow
from .validations import (
    default_password_validator,
    default_username_validator,
    is_email_valid,
    is_permission_valid,
    is_role_valid,
)


class UserHarbor(Generic[UserT]):
    def __init__(
        self,
        secret_key: str,
        store: UserStore[UserT],
        email_sender: EmailSender,
        email_verification_token_ttl: timedelta = timedelta(hours=24),
        password_reset_token_ttl: timedelta = timedelta(hours=1),
        session_token_ttl: timedelta = timedelta(days=30),
        session_refresh_threshold: timedelta | None = timedelta(days=7),
        username_validator: Callable[[str], bool] = default_username_validator,
        password_validator: Callable[[str], bool] = default_password_validator,
    ) -> None:
        self._secret_key = secret_key
        self._store = store
        self._email_sender = email_sender
        self._email_verification_token_ttl = email_verification_token_ttl
        self._password_reset_token_ttl = password_reset_token_ttl
        self._session_token_ttl = session_token_ttl
        self._session_refresh_threshold = session_refresh_threshold
        self._username_validator = username_validator
        self._password_validator = password_validator
        self.users = UserManager(store)
        self.roles = RoleManager(store)
        self.permissions = PermissionManager(store)

    def register(self, username: str, email: str, password: str) -> None:
        email = normalize_email(email)
        self._validate_username(username)
        if not is_email_valid(email):
            raise InvalidEmailError("Invalid email")
        self._validate_password(password)
        if self._store.get_user_by_username(username):
            raise UsernameAlreadyExistsError("Username already exists")
        if self._store.get_user_by_email(email):
            raise EmailAlreadyExistsError("Email already exists")

        verification_token = generate_token()
        self._store.create_user(
            CreateUserRequest(
                username=username,
                email=email,
                password_hash=hash_password(password),
                verification_token_hash=hash_token(
                    verification_token, self._secret_key
                ),
                expires_at=utcnow() + self._email_verification_token_ttl,
            )
        )
        self._email_sender.send_verification(username, email, verification_token)

    def verify_email(self, verification_token: str) -> None:
        expired = False
        user = None
        with self._store.transaction():
            verification = self._store.get_email_verification(
                hash_token(verification_token, self._secret_key)
            )
            if not verification:
                raise InvalidVerificationTokenError("Invalid verification token")
            if utcnow() > as_aware_utc(verification.expires_at):
                self._store.remove_email_verification(verification.token_hash)
                expired = True
            else:
                self._store.remove_email_verification(verification.token_hash)
                self._store.set_user_verified(verification.username)
                user = self._store.get_user_by_username(verification.username)
        if expired:
            raise InvalidVerificationTokenError("Verification token expired")
        if user:
            self._email_sender.send_email_verified(user.username, user.email)

    def resend_verification(self, email: str) -> None:
        email = normalize_email(email)
        user = self._store.get_user_by_email(email)
        if not user:
            raise UnknownEmailError("Unknown email")
        if user.verified:
            raise EmailAlreadyVerifiedError("Email already verified")
        verification_token = generate_token()
        self._store.set_email_verification(
            UserToken(
                username=user.username,
                token_hash=hash_token(verification_token, self._secret_key),
                expires_at=utcnow() + self._email_verification_token_ttl,
            )
        )
        self._email_sender.send_verification(
            user.username, user.email, verification_token
        )

    def login(self, username: str, password: str) -> str:
        user = self._store.get_user_by_username(username)
        if not user:
            raise InvalidCredentialsError("Invalid username or password")

        password_hash = self._store.get_password_hash(user.username)
        if not verify_password(password, password_hash):
            raise InvalidCredentialsError("Invalid username or password")

        if not user.verified:
            raise UnverifiedUserError("User email not verified")

        session_token = generate_token()
        self._store.add_session(
            UserToken(
                username=user.username,
                token_hash=hash_token(session_token, self._secret_key),
                expires_at=utcnow() + self._session_token_ttl,
            )
        )
        return session_token

    def verify_session(self, session_token: str) -> bool:
        try:
            self._get_valid_session(session_token)
            return True
        except InvalidSessionTokenError:
            return False

    def get_current_user(self, session_token: str) -> UserT:
        session = self._get_valid_session(session_token)
        if user := self._store.get_user_by_username(session.username):
            return user
        raise InvalidSessionTokenError("Invalid session token")

    def logout(self, session_token: str) -> None:
        session = self._get_valid_session(session_token)
        self._store.remove_session(session.token_hash)

    def logout_all(self, session_token: str) -> None:
        session = self._get_valid_session(session_token)
        self._store.remove_all_sessions(session.username)

    def send_password_reset(self, email: str) -> None:
        email = normalize_email(email)
        user = self._store.get_user_by_email(email)
        if not user:
            raise UnknownEmailError("Unknown email")
        reset_token = generate_token()
        self._store.set_password_reset(
            UserToken(
                username=user.username,
                token_hash=hash_token(reset_token, self._secret_key),
                expires_at=utcnow() + self._password_reset_token_ttl,
            )
        )
        self._email_sender.send_password_reset(user.username, user.email, reset_token)

    def reset_password(self, new_password: str, reset_token: str) -> None:
        reset_token_hash = hash_token(reset_token, self._secret_key)
        new_password_hash = hash_password(new_password)
        expired = False
        user = None
        with self._store.transaction():
            password_reset = self._store.get_password_reset(reset_token_hash)
            if not password_reset:
                raise InvalidPasswordResetTokenError("Invalid password reset token")
            if utcnow() > as_aware_utc(password_reset.expires_at):
                self._store.remove_password_reset(password_reset.token_hash)
                expired = True
            else:
                self._validate_password(new_password)
                user = self._store.get_user_by_username(password_reset.username)
                self._store.set_password_hash(
                    password_reset.username,
                    new_password_hash,
                )
                self._store.remove_all_sessions(password_reset.username)
                self._store.remove_password_reset(password_reset.token_hash)
        if expired:
            raise InvalidPasswordResetTokenError("Password reset token expired")
        if user:
            self._email_sender.send_password_changed(user.username, user.email)

    def change_password(
        self, old_password: str, new_password: str, session_token: str
    ) -> None:
        new_password_hash = hash_password(new_password)
        with self._store.transaction():
            session = self._get_valid_session(session_token)
            if not verify_password(
                old_password, self._store.get_password_hash(session.username)
            ):
                raise InvalidCredentialsError("Invalid old password")
            self._validate_password(new_password)
            user = self._store.get_user_by_username(session.username)
            self._store.set_password_hash(session.username, new_password_hash)
            self._store.remove_password_reset_for_user(session.username)
            self._store.remove_all_sessions(session.username)
        if user:
            self._email_sender.send_password_changed(user.username, user.email)

    def delete_account(self, password: str, session_token: str) -> None:
        with self._store.transaction():
            session = self._get_valid_session(session_token)
            if not verify_password(
                password, self._store.get_password_hash(session.username)
            ):
                raise InvalidCredentialsError("Invalid password")
            user = self._store.get_user_by_username(session.username)
            self._store.remove_all_sessions(session.username)
            self._store.delete_user(session.username)
        if user:
            self._email_sender.send_account_deleted(user.username, user.email)

    def grant_role(self, username: str, role: str) -> None:
        user = self._require_user(username)
        self._require_role(role)
        self._store.grant_role_to_user(user.username, role)

    def revoke_role(self, username: str, role: str) -> None:
        user = self._require_user(username)
        self._require_role(role)
        self._store.revoke_role_from_user(user.username, role)

    def get_roles(self, username: str) -> set[str]:
        user = self._require_user(username)
        return self._store.get_user_roles(user.username)

    def get_permissions(self, username: str) -> set[str]:
        user = self._require_user(username)
        return self._store.get_user_permissions(user.username)

    def has_role(self, session_token: str, role: str) -> bool:
        self._require_role(role)
        try:
            session = self._get_valid_session(session_token)
        except InvalidSessionTokenError:
            return False
        return role in self._store.get_user_roles(session.username)

    def has_permission(self, session_token: str, permission: str) -> bool:
        self._validate_permission(permission)
        try:
            session = self._get_valid_session(session_token)
        except InvalidSessionTokenError:
            return False
        return permission in self._store.get_user_permissions(session.username)

    def require_role(self, session_token: str, role: str) -> UserT:
        self._require_role(role)
        session = self._get_valid_session(session_token)
        user = self._get_session_user(session.username)
        if role not in self._store.get_user_roles(session.username):
            raise PermissionDeniedError("Permission denied")
        return user

    def require_permission(self, session_token: str, permission: str) -> UserT:
        self._validate_permission(permission)
        session = self._get_valid_session(session_token)
        user = self._get_session_user(session.username)
        if permission not in self._store.get_user_permissions(session.username):
            raise PermissionDeniedError("Permission denied")
        return user

    def _get_valid_session(self, session_token: str) -> UserToken:
        session = self._store.get_session(hash_token(session_token, self._secret_key))
        if not session:
            raise InvalidSessionTokenError("Invalid session token")
        now = utcnow()
        session_expires_at = as_aware_utc(session.expires_at)
        if session_expires_at < now:
            self._store.remove_session(session.token_hash)
            raise InvalidSessionTokenError("Session token expired")
        if (
            self._session_refresh_threshold
            and session_expires_at - now < self._session_refresh_threshold
        ):
            refreshed_expires_at = now + self._session_token_ttl
            self._store.refresh_session(session.token_hash, refreshed_expires_at)
            session.expires_at = refreshed_expires_at
        return session

    def _get_session_user(self, username: str) -> UserT:
        if user := self._store.get_user_by_username(username):
            return user
        raise InvalidSessionTokenError("Invalid session token")

    def _validate_username(self, username: str) -> None:
        if not self._username_validator(username):
            raise InvalidUsernameError("Invalid username")

    def _validate_password(self, password: str) -> None:
        if not self._password_validator(password):
            raise WeakPasswordError("Weak password")

    def _require_user(self, username: str) -> UserT:
        if user := self._store.get_user_by_username(username):
            return user
        raise InvalidUsernameError("Unknown username")

    def _require_role(self, role: str) -> None:
        self._validate_role(role)
        if not self._store.role_exists(role):
            raise UnknownRoleError("Unknown role")

    def _validate_role(self, role: str) -> None:
        if not is_role_valid(role):
            raise InvalidRoleError("Invalid role")

    def _validate_permission(self, permission: str) -> None:
        if not is_permission_valid(permission):
            raise InvalidPermissionError("Invalid permission")
        if not self._store.permission_exists(permission):
            raise UnknownPermissionError("Unknown permission")
