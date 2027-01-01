# Copyright (c) 2026-2027, Camptocamp SA
import hashlib
import hmac
import logging
from typing import TYPE_CHECKING, Annotated, Any

import c2casgiutils.auth
import c2casgiutils.config
from c2casgiutils.config import GitHubAccessType
from fastapi import Depends, Header, Request

from shared_config_manager import config

if TYPE_CHECKING:
    from shared_config_manager.configuration import SourceConfig

_LOG = logging.getLogger(__name__)


class User:
    """User object for the application."""

    auth_type: str
    login: str | None
    name: str | None
    url: str | None
    is_auth: bool
    token: str | None

    def __init__(
        self,
        auth_type: str,
        login: str | None = None,
        name: str | None = None,
        url: str | None = None,
        is_auth: bool = False,
        token: str | None = None,
        auth_info: c2casgiutils.auth.AuthInfo | None = None,
    ) -> None:
        self.auth_type = auth_type
        self.login = login
        self.name = name
        self.url = url
        self.is_auth = is_auth
        self.token = token
        self.auth_info = auth_info

    async def is_admin(self) -> bool:
        if self.token is None or self.auth_info is None:
            return False
        return await c2casgiutils.auth.check_access(
            self.auth_info,
            c2casgiutils.auth.AuthConfig(),
        )

    async def has_access(self, source_config: SourceConfig) -> bool:
        """Check if user has read access (pull permission) to the source repository."""
        if await self.is_admin():
            return True

        auth_data: dict[str, Any] = {}
        if "auth" in source_config:
            auth_config = source_config["auth"]
            # AuthConfig is a Pydantic model, convert to dict
            if hasattr(auth_config, "model_dump"):
                auth_data = auth_config.model_dump(exclude_none=True)
            else:
                auth_data = dict(auth_config)

        read_auth_config = c2casgiutils.auth.AuthConfig.model_validate(
            {
                "github_repository": auth_data.get("github_repository"),
                "github_access_type_read_only": auth_data.get(
                    "github_access_type_read_only",
                    GitHubAccessType.PULL,
                ),
            }
        )

        if read_auth_config.github_repository and self.auth_info is not None:
            return await c2casgiutils.auth.check_access(self.auth_info, read_auth_config)

        return False

    async def has_write_access(self, source_config: SourceConfig) -> bool:
        """Check if user has write access (push permission) to the source repository."""
        if await self.is_admin():
            return True

        auth_data: dict[str, Any] = {}
        if "auth" in source_config:
            auth_config = source_config["auth"]
            # AuthConfig is a Pydantic model, convert to dict
            if hasattr(auth_config, "model_dump"):
                auth_data = auth_config.model_dump(exclude_none=True)
            else:
                auth_data = dict(auth_config)

        write_auth_config = c2casgiutils.auth.AuthConfig.model_validate(
            {
                "github_repository": auth_data.get("github_repository"),
                "github_access_type_read_write": auth_data.get(
                    "github_access_type_read_write",
                    GitHubAccessType.PUSH,
                ),
            }
        )

        if write_auth_config.github_repository and self.auth_info is not None:
            return await c2casgiutils.auth.check_access(self.auth_info, write_auth_config)

        return False


async def get_identity(
    request: Request,
    auth_info: Annotated[c2casgiutils.auth.AuthInfo, Depends(c2casgiutils.auth.get_auth)],
    x_hub_signature_256: str | None = Header(default=None),
    x_scm_secret: str | None = Header(default=None),
) -> User | None:
    """
    FastAPI dependency to get the identity.
    """
    if c2casgiutils.config.settings.auth.test.username is not None:
        return User(
            auth_type="test_user",
            login=auth_info.user.login,
            name=auth_info.user.display_name,
            url=auth_info.user.url,
            is_auth=auth_info.is_logged_in,
            token=auth_info.user.token,
            auth_info=auth_info,
        )
    if x_hub_signature_256 is not None and config.settings.github_secret is not None:
        body = await request.body()
        our_signature = hmac.new(
            key=config.settings.github_secret.encode("utf-8"),
            msg=body,
            digestmod=hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(
            our_signature,
            x_hub_signature_256.split("=", 1)[1],
        ):
            return User("github_webhook", is_auth=True, auth_info=auth_info)
        _LOG.warning("Invalid GitHub signature")
        _LOG.debug(
            """Incorrect GitHub signature
GitHub signature: %s
Our signature: %s
Content length: %i
body:
%s
---""",
            x_hub_signature_256,
            our_signature,
            len(body),
            body,
        )

    elif x_scm_secret is not None and config.settings.secret is not None:
        if x_scm_secret == config.settings.secret:
            return User("scm_internal", is_auth=True, auth_info=auth_info)
        _LOG.warning("Invalid SCM secret")

    elif auth_info.is_logged_in:
        return User(
            "github_oauth",
            auth_info.user.login,
            auth_info.user.display_name,
            auth_info.user.url,
            auth_info.is_logged_in,
            auth_info.user.token,
            auth_info=auth_info,
        )

    return None


class Allowed:
    """Allowed access."""

    def __init__(self, reason: str) -> None:
        self.reason = reason


class Denied:
    """Denied access."""

    def __init__(self, reason: str) -> None:
        self.reason = reason


async def permits(
    identity: User | None,
    context: SourceConfig | None,
    permission: str,
    access_type: str = "read",
) -> Allowed | Denied:
    """Allow access to everything if signed in."""
    if identity is None:
        return Denied("User is not signed in.")
    if identity.auth_type in ("github_webhook", "scm_internal", "test_user"):
        return Allowed(f"All access auth type: {identity.auth_type}")
    if await identity.is_admin():
        return Allowed("The User is admin.")
    if permission == "all":
        return Denied("Root access is required.")
    if context is not None:
        # Check the appropriate access type based on the parameter
        if access_type == "write":
            has_access = await identity.has_write_access(context)
        else:
            has_access = await identity.has_access(context)

        if has_access:
            access_label = "write access" if access_type == "write" else "access"
            return Allowed(f"The User has {access_label} to source {permission}.")
    return Denied(f"The User has no {access_type} access to source {permission}.")
