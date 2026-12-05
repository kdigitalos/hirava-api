import hashlib
import hmac
import logging
import secrets
from datetime import timedelta
from functools import lru_cache

import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.access import has_role, resolve_roles
from app.core.models import User
from app.data.database import get_db, utcnow

bearer = HTTPBearer(auto_error=False)
logger = logging.getLogger(__name__)


# Accept tokens issued up to a minute "in the future" or just expired, so small clock differences between
# this server and the identity provider do not log people out.
CLOCK_SKEW_SECONDS = 60


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 600000).hex()
    return f"pbkdf2_sha256$600000${salt}${digest}"


def verify_password(password: str, encoded: str | None) -> bool:
    if not encoded:
        # Spend comparable work for nonexistent users.
        hash_password(password)
        return False
    try:
        algorithm, iterations, salt, expected = encoded.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iterations)).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def issue_token(user, settings):
    now = utcnow()
    return jwt.encode({
        "sub": user.id, "customer_id": user.customer_id, "ver": user.token_version,
        "iat": now, "exp": now + timedelta(minutes=settings.token_minutes),
        "iss": "hirava-api-local", "aud": "hirava-api", "jti": secrets.token_hex(16),
    }, settings.jwt_secret.get_secret_value(), algorithm="HS256")


@lru_cache(maxsize=8)
def jwks_client(domain):
    return jwt.PyJWKClient(f"https://{domain}/.well-known/jwks.json", timeout=5)


def current_user(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
                 db: Session = Depends(get_db)) -> User:
    unauthorized = HTTPException(401, "Invalid or expired credentials", headers={"WWW-Authenticate": "Bearer"})
    if credentials is None:
        logger.warning("Authentication rejected: missing bearer credentials")
        raise unauthorized
    settings = request.app.state.settings
    try:
        if settings.auth_mode == "local":
            claims = jwt.decode(credentials.credentials, settings.jwt_secret.get_secret_value(),
                                algorithms=["HS256"], audience="hirava-api", issuer="hirava-api-local",
                                options={"require": ["exp", "iat", "sub", "customer_id", "ver"]}, leeway=CLOCK_SKEW_SECONDS)
            if claims["customer_id"] != settings.customer_id:
                raise unauthorized
            query = select(User).where(User.id == claims["sub"], User.token_version == claims["ver"])
        else:
            key = jwks_client(settings.auth0_domain).get_signing_key_from_jwt(credentials.credentials)
            claims = jwt.decode(credentials.credentials, key.key, algorithms=["RS256"],
                                audience=settings.auth0_audience, issuer=f"https://{settings.auth0_domain}/",
                                options={"require": ["exp", "iat", "sub"]}, leeway=CLOCK_SKEW_SECONDS)
            query = select(User).where(User.auth_subject == claims["sub"])
        user = db.scalar(query.where(User.customer_id == settings.customer_id, User.active.is_(True)))
        if user is None:
            logger.warning("Authentication rejected: no active account for verified identity and customer")
            raise unauthorized
        user.effective_roles = resolve_roles(db, user)
        return user
    except jwt.PyJWTError as exc:
        # Exception types identify the failure without exposing tokens or claims.
        logger.warning("Authentication rejected: %s", type(exc).__name__)
        raise unauthorized from None


def require(*roles, module=None):
    def dependency(request: Request, user: User = Depends(current_user)):
        if module and not getattr(request.app.state.settings, f"{module}_enabled"):
            raise HTTPException(403, f"{module.upper()} module is disabled")
        # Administrators pass every check; others need any one of the listed responsibilities.
        if not has_role(user, "admin", *roles):
            raise HTTPException(403, "Insufficient permissions")
        return user
    return dependency
