# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""The live server asks this endpoint on every wiki page socket whether the user may open the page.

Same visibility as the wiki access matrix; editing for workspace admins and members or the owner.
"""

import uuid

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from plane.db.models import Page, Project, ProjectPage, User, WorkspaceMember

ROLES = {"admin": 20, "member": 15, "guest": 5}
LEVELS = {
    "public": Page.PUBLIC_ACCESS,
    "private": Page.PRIVATE_ACCESS,
    "admins": Page.ADMIN_ACCESS,
    "members": Page.MEMBERS_ACCESS,
}
# role -> levels visible on pages owned by someone else (see test_wiki_access_matrix)
VISIBLE = {
    "admin": {"public", "admins", "members"},
    "member": {"public", "members"},
    "guest": {"public"},
}


def _url(slug, page_id, action="view"):
    return f"/api/workspaces/{slug}/wiki/pages/{page_id}/live-access/?action={action}"


def _user(prefix="u"):
    unique = uuid.uuid4().hex[:8]
    return User.objects.create(email=f"{prefix}-{unique}@plane.so", username=f"{prefix}_{unique}")


def _member(workspace, role):
    user = _user(role)
    WorkspaceMember.objects.create(workspace=workspace, member=user, role=ROLES[role])
    return user


def _client_for(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _wiki_page(workspace, owner, access=Page.PUBLIC_ACCESS):
    return Page.objects.create(workspace=workspace, owned_by=owner, is_global=True, access=access, name="Wiki page")


@pytest.mark.contract
@pytest.mark.django_db
class TestWikiPageLiveAccess:
    @pytest.mark.parametrize("role", ["admin", "member", "guest"])
    @pytest.mark.parametrize("level", list(LEVELS))
    def test_pages_of_others(self, workspace, create_user, role, level):
        page = _wiki_page(workspace, create_user, LEVELS[level])
        client = _client_for(_member(workspace, role))

        response = client.get(_url(workspace.slug, page.id))

        if level not in VISIBLE[role]:
            assert response.status_code == status.HTTP_404_NOT_FOUND
            return
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"project_id": None, "read_only": role == "guest"}

    @pytest.mark.parametrize("role", ["admin", "member", "guest"])
    @pytest.mark.parametrize("level", list(LEVELS))
    def test_owner_may_always_edit(self, workspace, role, level):
        owner = _member(workspace, role)
        page = _wiki_page(workspace, owner, LEVELS[level])
        client = _client_for(owner)

        view = client.get(_url(workspace.slug, page.id))
        edit = client.get(_url(workspace.slug, page.id, "edit"))

        assert view.status_code == status.HTTP_200_OK
        assert view.json() == {"project_id": None, "read_only": False}
        assert edit.status_code == status.HTTP_200_OK
        assert edit.json() == {"project_id": None}

    @pytest.mark.parametrize("role,allowed", [("admin", True), ("member", True), ("guest", False)])
    def test_edit_action(self, workspace, create_user, role, allowed):
        page = _wiki_page(workspace, create_user)
        client = _client_for(_member(workspace, role))

        response = client.get(_url(workspace.slug, page.id, "edit"))

        if allowed:
            assert response.status_code == status.HTTP_200_OK
            assert response.json() == {"project_id": None}
        else:
            assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_non_member_denied(self, workspace, create_user):
        page = _wiki_page(workspace, create_user)

        response = _client_for(_user("outsider")).get(_url(workspace.slug, page.id))

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_inactive_member_denied(self, workspace, create_user):
        page = _wiki_page(workspace, create_user)
        member = _member(workspace, "member")
        WorkspaceMember.objects.filter(workspace=workspace, member=member).update(is_active=False)

        response = _client_for(member).get(_url(workspace.slug, page.id))

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_project_page_is_not_reachable_through_the_wiki(self, workspace, create_user):
        project = Project.objects.create(name="LWA", identifier="LWA", workspace=workspace)
        page = _wiki_page(workspace, create_user)
        ProjectPage.objects.create(workspace=workspace, project=project, page=page)

        response = _client_for(_member(workspace, "admin")).get(_url(workspace.slug, page.id))

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_deleted_page_denied(self, workspace, create_user):
        page = _wiki_page(workspace, create_user)
        Page.objects.filter(pk=page.pk).update(deleted_at=timezone.now())

        response = _client_for(_member(workspace, "admin")).get(_url(workspace.slug, page.id))

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_unknown_page_denied(self, workspace):
        response = _client_for(_member(workspace, "admin")).get(_url(workspace.slug, uuid.uuid4()))

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_page_of_another_workspace_denied(self, workspace, create_user):
        page = _wiki_page(workspace, create_user)
        member = _member(workspace, "admin")

        response = _client_for(member).get(_url("some-other-workspace", page.id))

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_unknown_action_rejected(self, workspace, create_user):
        page = _wiki_page(workspace, create_user)

        response = _client_for(_member(workspace, "admin")).get(_url(workspace.slug, page.id, "delete"))

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_anonymous_refused(self, workspace, create_user):
        page = _wiki_page(workspace, create_user)

        response = APIClient().get(_url(workspace.slug, page.id))

        assert response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)
