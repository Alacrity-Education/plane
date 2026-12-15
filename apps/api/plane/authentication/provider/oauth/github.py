# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

# Python imports
import base64
import os
from datetime import datetime
from urllib.parse import urlencode

import pytz
import requests

from plane.authentication.adapter.error import (
    AUTHENTICATION_ERROR_CODES,
    AuthenticationException,
)

# Module imports
from plane.authentication.adapter.oauth import OauthAdapter
from plane.db.models import Workspace, WorkspaceMember
from plane.license.utils.instance_value import get_configuration_value


class GitHubOAuthProvider(OauthAdapter):
    org_membership_url = "https://api.github.com/orgs"

    provider = "github"

    def __init__(self, request, code=None, state=None, callback=None):
        GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET, GITHUB_ORGANIZATION_ID = get_configuration_value(
            [
                {
                    "key": "GITHUB_CLIENT_ID",
                    "default": os.environ.get("GITHUB_CLIENT_ID"),
                },
                {
                    "key": "GITHUB_CLIENT_SECRET",
                    "default": os.environ.get("GITHUB_CLIENT_SECRET"),
                },
                {
                    "key": "GITHUB_ORGANIZATION_ID",
                    "default": os.environ.get("GITHUB_ORGANIZATION_ID"),
                },
            ]
        )

        # Company SSO (Authentik) goes through this provider and is always on in this fork: the
        # instance reports GitHub as enabled unconditionally (license/api/views/instance.py), so
        # unlike upstream the IS_GITHUB_ENABLED switch is not required, only the client credentials.
        if not (GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET):
            raise AuthenticationException(
                error_code=AUTHENTICATION_ERROR_CODES["GITHUB_NOT_CONFIGURED"],
                error_message="GITHUB_NOT_CONFIGURED",
            )

        client_id = GITHUB_CLIENT_ID
        client_secret = GITHUB_CLIENT_SECRET
        self.organization_id = GITHUB_ORGANIZATION_ID

        # URL overrides for Authentik (or any OIDC provider); fall back to GitHub defaults.
        token_url = os.environ.get("AUTHENTIK_TOKEN_URL", "https://github.com/login/oauth/access_token")
        userinfo_url = os.environ.get("AUTHENTIK_USERINFO_URL", "https://api.github.com/user")
        authorize_base = os.environ.get("AUTHENTIK_AUTHORIZE_URL", "https://github.com/login/oauth/authorize")

        # Use OIDC scopes when redirecting to an external IdP; otherwise GitHub scopes.
        if os.environ.get("AUTHENTIK_AUTHORIZE_URL"):
            scope = os.environ.get("AUTHENTIK_SCOPE", "openid email profile")
        else:
            scope = "read:user user:email"
            if self.organization_id:
                scope += " read:org"
        self.scope = scope

        redirect_uri = f"""{"https" if request.is_secure() else "http"}://{request.get_host()}/auth/github/callback/"""
        url_params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": self.scope,
            "state": state,
            "response_type": "code",
        }
        auth_url = f"{authorize_base}?{urlencode(url_params)}"
        super().__init__(
            request,
            self.provider,
            client_id,
            self.scope,
            redirect_uri,
            auth_url,
            token_url,
            userinfo_url,
            client_secret,
            code,
            callback=callback,
        )

    def authenticate(self):
        user = super().authenticate()
        self._auto_join_workspace(user)
        return user

    def _auto_join_workspace(self, user):
        slug = os.environ.get("AUTO_JOIN_WORKSPACE_SLUG")
        if not slug:
            return
        try:
            workspace = Workspace.objects.get(slug=slug)
            _, created = WorkspaceMember.objects.get_or_create(
                workspace=workspace,
                member=user,
                defaults={"role": 15},  # Member
            )
            if created:
                self.logger.info(
                    "Auto-joined user to workspace",
                    extra={"user": user.email, "workspace": slug},
                )
        except Exception as e:
            self.logger.warning(
                "AUTO_JOIN_WORKSPACE_SLUG auto-join failed — login continues",
                extra={"slug": slug, "error": str(e)},
            )

    def set_token_data(self):
        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "code": self.code,
            "redirect_uri": self.redirect_uri,
            "grant_type": "authorization_code",
        }
        basic_credentials = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        token_response = self.get_user_token(
            data=data,
            headers={
                "Accept": "application/json",
                "Authorization": f"Basic {basic_credentials}",
            },
        )
        super().set_token_data(
            {
                "access_token": token_response.get("access_token"),
                "refresh_token": token_response.get("refresh_token", None),
                "access_token_expired_at": (
                    datetime.fromtimestamp(token_response.get("expires_in"), tz=pytz.utc)
                    if token_response.get("expires_in")
                    else None
                ),
                "refresh_token_expired_at": (
                    datetime.fromtimestamp(token_response.get("refresh_token_expired_at"), tz=pytz.utc)
                    if token_response.get("refresh_token_expired_at")
                    else None
                ),
                "id_token": token_response.get("id_token", ""),
            }
        )

    def __get_email(self, headers, user_info_response):
        # Standard OIDC (Authentik) provides email directly in the userinfo response.
        if user_info_response.get("email"):
            return user_info_response["email"]
        # Fall back to the GitHub-specific separate emails endpoint.
        try:
            emails_url = "https://api.github.com/user/emails"
            emails_response = requests.get(emails_url, headers=headers).json()
            if not isinstance(emails_response, list):
                self.logger.error("Unexpected response format from GitHub emails API")
                raise AuthenticationException(
                    error_code=AUTHENTICATION_ERROR_CODES["GITHUB_OAUTH_PROVIDER_ERROR"],
                    error_message="GITHUB_OAUTH_PROVIDER_ERROR",
                )
            # Require both primary AND verified — an unverified primary email can be
            # exploited to take over an existing account (GHSA-7j95-vh8g-f365).
            email = next(
                (e["email"] for e in emails_response if e.get("primary") and e.get("verified")),
                None,
            )
            if not email:
                self.logger.error("No primary verified email found for GitHub user")
                raise AuthenticationException(
                    error_code=AUTHENTICATION_ERROR_CODES["OAUTH_PROVIDER_UNVERIFIED_EMAIL"],
                    error_message="OAUTH_PROVIDER_UNVERIFIED_EMAIL",
                )
            return email
        except requests.RequestException:
            self.logger.warning("Error getting email from GitHub")
            raise AuthenticationException(
                error_code=AUTHENTICATION_ERROR_CODES["GITHUB_OAUTH_PROVIDER_ERROR"],
                error_message="GITHUB_OAUTH_PROVIDER_ERROR",
            )

    def is_user_in_organization(self, github_username):
        headers = {"Authorization": f"Bearer {self.token_data.get('access_token')}"}
        response = requests.get(
            f"{self.org_membership_url}/{self.organization_id}/memberships/{github_username}",
            headers=headers,
        )
        return response.status_code == 200  # 200 means the user is a member

    def set_user_data(self):
        user_info_response = self.get_user_response()
        headers = {
            "Authorization": f"Bearer {self.token_data.get('access_token')}",
            "Accept": "application/json",
        }

        email = self.__get_email(headers=headers, user_info_response=user_info_response)
        self.logger.debug("Email found", extra={"email": email})

        # All fields use safe .get() with OIDC claim fallbacks so no KeyError
        # can occur when Authentik omits GitHub-specific fields.
        provider_id = user_info_response.get("id") or user_info_response.get("sub")
        avatar = user_info_response.get("avatar_url") or user_info_response.get("picture") or ""
        display_name = (
            user_info_response.get("login")
            or user_info_response.get("preferred_username")
            or user_info_response.get("email")
            or ""
        )
        first_name = user_info_response.get("name") or ""
        last_name = user_info_response.get("family_name") or ""

        super().set_user_data(
            {
                "email": email,
                "user": {
                    "provider_id": provider_id,
                    "email": email,
                    "avatar": avatar,
                    "display_name": display_name,
                    "first_name": first_name,
                    "last_name": last_name,
                    "is_password_autoset": True,
                },
            }
        )
