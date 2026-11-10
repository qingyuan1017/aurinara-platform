"""OIDC authentication boundary."""

from dataclasses import dataclass
from typing import Protocol

import jwt
from jwt import PyJWKClient
from jwt.exceptions import PyJWTError

from aurinara_platform.core.config import Settings


class InvalidTokenError(RuntimeError):
    """Raised when an access token cannot be trusted."""


@dataclass(frozen=True, slots=True)
class Principal:
    issuer: str
    subject: str
    email: str | None = None
    display_name: str | None = None
    audience: str | None = None


class TokenVerifier(Protocol):
    def verify(self, token: str) -> Principal: ...

    def verify_user_access_token(self, token: str, principal: Principal) -> None: ...


class JwksTokenVerifier:
    """Validate an OIDC access token locally through the issuer's JWKS."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._jwks = PyJWKClient(settings.oidc_jwks_url, cache_keys=True)

    def verify(self, token: str) -> Principal:
        claims = self._decode(token)
        issuer = claims.get("iss")
        subject = claims.get("sub")
        if not isinstance(issuer, str) or not isinstance(subject, str) or not subject:
            raise InvalidTokenError("The bearer token has invalid identity claims")
        audience: str | None = None
        if claims.get("token_use") == "access":
            self._validate_service_token(claims, subject)
        else:
            audience = self._validate_user_token(claims)
        email = claims.get("email")
        display_name = claims.get("name") or claims.get("preferred_username")
        return Principal(
            issuer=issuer,
            subject=subject,
            email=email if isinstance(email, str) else None,
            display_name=display_name if isinstance(display_name, str) else None,
            audience=audience,
        )

    def verify_user_access_token(self, token: str, principal: Principal) -> None:
        claims = self._decode(token)
        if claims.get("token_use") != "access":
            raise InvalidTokenError("The AgentCore bearer token is not an access token")
        issuer = claims.get("iss")
        subject = claims.get("sub")
        client_id = claims.get("client_id")
        if issuer != principal.issuer or subject != principal.subject:
            raise InvalidTokenError("The AgentCore bearer token does not match the signed-in user")
        if (
            not isinstance(client_id, str)
            or principal.audience is None
            or client_id != principal.audience
            or client_id not in self._settings.oidc_user_audience_set
        ):
            raise InvalidTokenError("The AgentCore bearer token has an invalid client")

    def _decode(self, token: str) -> dict[str, object]:
        try:
            signing_key = self._jwks.get_signing_key_from_jwt(token)
            return jwt.decode(
                token,
                signing_key.key,
                algorithms=self._settings.oidc_algorithm_list,
                issuer=self._settings.oidc_issuer,
                options={"require": ["iss", "sub", "iat", "exp"], "verify_aud": False},
                leeway=self._settings.oidc_clock_skew_seconds,
            )
        except PyJWTError as error:
            raise InvalidTokenError("The bearer token is invalid or expired") from error

    def _validate_user_token(self, claims: dict[str, object]) -> str:
        audience = claims.get("aud")
        audiences = {audience} if isinstance(audience, str) else set(audience or [])
        matched = audiences.intersection(self._settings.oidc_user_audience_set)
        if not matched:
            raise InvalidTokenError("The bearer token has an invalid audience")
        if len(matched) != 1:
            raise InvalidTokenError("The bearer token has an ambiguous audience")
        token_use = claims.get("token_use")
        if token_use not in {None, "id"}:
            raise InvalidTokenError("The bearer token has an invalid token use")
        return next(iter(matched))

    def _validate_service_token(self, claims: dict[str, object], subject: str) -> None:
        client_id = claims.get("client_id")
        if (
            not isinstance(client_id, str)
            or client_id not in self._settings.oidc_service_client_id_set
            or subject != client_id
        ):
            raise InvalidTokenError("The service token has an invalid client")
        scopes = set(str(claims.get("scope", "")).split())
        if self._settings.oidc_service_scope not in scopes:
            raise InvalidTokenError("The service token is missing the required scope")
        expected_audience = self._settings.oidc_service_audience
        audience = claims.get("aud")
        if expected_audience and audience is not None:
            audiences = {audience} if isinstance(audience, str) else set(audience or [])
            if expected_audience not in audiences:
                raise InvalidTokenError("The service token has an invalid audience")
