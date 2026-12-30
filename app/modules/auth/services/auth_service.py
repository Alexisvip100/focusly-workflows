import hashlib
import logging
import time
from typing import Any
import jwt
import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.tokens import ACCESS, REFRESH, session_claims
from app.config import settings
from app.models import User
from app.redis import cache
from app.modules.user.repository import UsersRepository, _safe_attr
from app.modules.user.legal import terms_fields
from app.modules.storage.services.storage_service import resolve_avatar_url
from app.errors import UserError, NotFoundError, GoogleAuthError

logger = logging.getLogger(__name__)


class AuthService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def validate_google_token(
        self, code: str, redirect_uri: str | None = None
    ) -> dict[str, Any]:
        try:
            # Exchange code for Google tokens
            async with httpx.AsyncClient() as client:
                res = await client.post(
                    "https://oauth2.googleapis.com/token",
                    data={
                        "code": code,
                        "client_id": settings.GOOGLE_CLIENT_ID,
                        "client_secret": settings.GOOGLE_CLIENT_SECRET,
                        "redirect_uri": redirect_uri or settings.GOOGLE_REDIRECT_URI,
                        "grant_type": "authorization_code",
                    },
                )
                if res.status_code != 200:
                    raise ValueError(
                        f"Failed to exchange Google OAuth code: {res.text}"
                    )
                tokens = res.json()
                access_token = tokens.get("access_token")

                # Get user info
                user_res = await client.get(
                    "https://www.googleapis.com/oauth2/v3/userinfo",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                if user_res.status_code != 200:
                    raise ValueError("Failed to get Google user info")
                user_info = user_res.json()

            email = user_info.get("email")
            name = user_info.get("name")
            picture = user_info.get("picture")

            if not email:
                raise ValueError("Email not found in Google user info")

            user_repo = UsersRepository(self.db)
            user = await user_repo.get_by_email(email)

            refresh_token = tokens.get("refresh_token")

            # commit=True saves before caching: the cache never holds an
            # account that isn't in the database.
            if not user:
                import uuid

                user = User(
                    id=str(uuid.uuid4()),
                    email=email,
                    name=name,
                    picture=picture,
                    authProvider="google",
                    role="user",
                    subscriptionStatus="free",
                    googleRefreshToken=refresh_token,
                )
                user = await user_repo.create(user, commit=True)
            else:
                if refresh_token:
                    user.googleRefreshToken = refresh_token
                user = await user_repo.save(user, commit=True)

            jwt_data = self.generate_jwt(user)
            jwt_data["google_access_token"] = access_token
            return jwt_data
        except Exception as e:
            logger.exception("Error during Google OAuth token validation: %s", e)
            raise GoogleAuthError("Invalid Google OAuth Token") from e

    async def refresh_google_access_token(self, user_id: str) -> dict[str, Any]:
        user = await UsersRepository(self.db).get_by_id(user_id)

        if not user or not user.googleRefreshToken:
            raise GoogleAuthError("No valid refresh token found for this user")

        # An access token lasts about an hour: reuse it instead of asking
        # Google again on every calendar call (a single calendar load used to
        # do it up to three times). Keyed by the refresh token, so connecting
        # Google again starts a new entry.
        refresh_hash = hashlib.sha256(user.googleRefreshToken.encode()).hexdigest()
        key = f"google:access:{user_id}:{refresh_hash[:16]}"
        cached = await cache.get(key)
        if cached and cached.get("expiry_date", 0) > (time.time() + 60) * 1000:
            return cached

        async with httpx.AsyncClient() as client:
            res = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": settings.GOOGLE_CLIENT_ID,
                    "client_secret": settings.GOOGLE_CLIENT_SECRET,
                    "refresh_token": user.googleRefreshToken,
                    "grant_type": "refresh_token",
                },
            )
            if res.status_code != 200:
                logger.error("Google token refresh failed: %s", res.text)
                raise GoogleAuthError("Failed to refresh Google token")
            credentials = res.json()

        expires_in = int(credentials.get("expires_in", 3600))
        token_info = {
            "access_token": credentials.get("access_token"),
            "expiry_date": int(time.time() * 1000) + expires_in * 1000,
        }
        if token_info["access_token"] and expires_in > 300:
            await cache.set(key, token_info, expire_seconds=expires_in - 300)
        return token_info

    async def refresh_session(self, user_id: str) -> User:
        user = await UsersRepository(self.db).get_by_id(user_id)
        if not user:
            raise NotFoundError("User not found")
        return user

    def generate_jwt(self, user: User) -> dict[str, Any]:
        now = time.time()
        user_id = _safe_attr(user, "id")
        user_email = _safe_attr(user, "email")
        user_role = _safe_attr(user, "role")

        payload = {
            "email": user_email,
            "sub": user_id,
            "role": user_role,
            "iat": int(now),
        }

        # Access token: 15 minutes. Refresh token: 7 days.
        access_token = jwt.encode(
            session_claims(ACCESS, payload, now), settings.JWT_SECRET, algorithm="HS256"
        )
        refresh_token = jwt.encode(
            session_claims(REFRESH, payload, now),
            settings.JWT_SECRET,
            algorithm="HS256",
        )

        created_at = _safe_attr(user, "createdAt")
        updated_at = _safe_attr(user, "updatedAt")

        # Map to dict matches IUser interface
        user_dict = {
            "id": user_id,
            "email": user_email,
            "name": _safe_attr(user, "name"),
            "picture": resolve_avatar_url(_safe_attr(user, "picture")),
            "role": user_role,
            "bio": _safe_attr(user, "bio"),
            "authProvider": _safe_attr(user, "authProvider"),
            "subscriptionStatus": _safe_attr(user, "subscriptionStatus", "free"),
            "settings": _safe_attr(user, "settings"),
            "fcmToken": _safe_attr(user, "fcmToken"),
            **terms_fields(user),
            "createdAt": (
                created_at.isoformat()
                if created_at and hasattr(created_at, "isoformat")
                else (str(created_at) if created_at else None)
            ),
            "updatedAt": (
                updated_at.isoformat()
                if updated_at and hasattr(updated_at, "isoformat")
                else (str(updated_at) if updated_at else None)
            ),
        }

        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "user": user_dict,
        }

    def generate_magic_link_token(
        self, email: str, full_name: str | None = None
    ) -> str:
        now = time.time()
        payload = {
            "email": email.strip().lower(),
            "fullName": full_name,
            "purpose": "magic-link",
            "iat": int(now),
            "exp": int(now + 15 * 60),  # 15 minutes
        }
        return jwt.encode(payload, settings.JWT_SECRET, algorithm="HS256")

    async def send_magic_link(self, email: str, token: str) -> bool:
        """Emails the sign-in link. Returns whether the email went out (in
        local development without RESEND_API_KEY, the link is logged and
        that counts as sent)."""
        magic_link = f"{settings.FRONTEND_URL}/login?token={token}"

        if settings.RESEND_API_KEY:
            async with httpx.AsyncClient() as client:
                try:
                    response = await client.post(
                        "https://api.resend.com/emails",
                        headers={
                            "Authorization": f"Bearer {settings.RESEND_API_KEY}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "from": settings.EMAIL_FROM,
                            "to": email,
                            "subject": "Your Focusly Magic Link",
                            "html": f"""
                           <div style="font-family: sans-serif; padding: 20px; max-width: 600px; margin: 0 auto; border: 1px solid #eee; border-radius: 10px;">
                               <h2 style="color: #137fec;">Welcome to Focusly</h2>
                               <p>Click the button below to log in to your account. This link will expire in 15 minutes.</p>
                               <div style="margin: 30px 0;">
                                   <a href="{magic_link}" style="background-color: #137fec; color: white; padding: 12px 24px; text-decoration: none; border-radius: 5px; font-weight: bold; display: inline-block;">Log in to Focusly</a>
                               </div>
                               <p style="color: #666; font-size: 12px;">If you did not request this email, you can safely ignore it.</p>
                               <hr style="border: 0; border-top: 1px solid #eee;" />
                               <p style="color: #999; font-size: 10px;">If the button doesn't work, copy and paste this URL into your browser: <br/> {magic_link}</p>
                           </div>
                           """,
                        },
                    )
                    if response.status_code in (200, 201):
                        return True
                    logger.error(
                        "Failed to send magic link to %s. Resend responded with status %s: %s",
                        email,
                        response.status_code,
                        response.text,
                    )
                except Exception as e:
                    logger.exception("Error sending magic link to %s: %s", email, e)
            return False
        else:
            if not settings.IS_PRODUCTION:
                logger.warning(
                    "RESEND_API_KEY is not set. Magic link for %s: %s",
                    email,
                    magic_link,
                )
                return True
            else:
                logger.error(
                    "RESEND_API_KEY is not configured in production. Cannot deliver magic link to %s.",
                    email,
                )
                return False

    async def verify_magic_link_token(self, token: str) -> dict[str, Any]:
        try:
            decoded = jwt.decode(token, settings.JWT_SECRET, algorithms=["HS256"])
        except jwt.ExpiredSignatureError:
            raise UserError("Magic Link has expired", code="magic_link_expired")
        except jwt.InvalidTokenError:
            raise UserError("Invalid Magic Link token", code="magic_link_invalid")

        if decoded.get("purpose") != "magic-link":
            raise UserError("Invalid token purpose", code="magic_link_invalid")

        email = decoded.get("email")
        full_name = decoded.get("fullName")

        if not email:
            raise UserError("Email not found in token", code="magic_link_invalid")

        # Find or create user in Postgres
        user_repo = UsersRepository(self.db)
        user = await user_repo.get_by_email(email)

        if not user:
            import uuid

            user = User(
                id=str(uuid.uuid4()),
                email=email,
                name=full_name or email.split("@")[0].title(),
                authProvider="email",
                role="user",
                subscriptionStatus="free",
            )
            # commit=True saves before caching: the cache never holds an
            # account that isn't in the database.
            user = await user_repo.create(user, commit=True)

        return self.generate_jwt(user)
