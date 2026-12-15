# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Migration 0127 deletes the pages of the removed workspace wiki and nothing else."""

from importlib import import_module

import pytest
from django.apps import apps as django_apps

from plane.db.models import (
    DeployBoard,
    FileAsset,
    Page,
    Project,
    ProjectPage,
    UserFavorite,
    UserRecentVisit,
)

delete_wiki_pages = import_module("plane.db.migrations.0127_remove_workspace_wiki").delete_wiki_pages


def _asset(workspace, page, name):
    return FileAsset.objects.create(
        attributes={"name": name, "type": "image/png", "size": 10},
        asset=f"{workspace.id}/{name}",
        size=10,
        workspace=workspace,
        page=page,
        entity_type=FileAsset.EntityTypeContext.PAGE_DESCRIPTION,
        is_uploaded=True,
    )


@pytest.mark.unit
@pytest.mark.django_db
class TestDeleteWikiPages:
    @pytest.fixture
    def project_page(self, workspace, create_user):
        project = Project.objects.create(name="P", identifier="PRJ", workspace=workspace)
        page = Page.objects.create(workspace=workspace, owned_by=create_user, name="Project page")
        ProjectPage.objects.create(project=project, page=page, workspace=workspace)
        return page

    @pytest.fixture
    def wiki_page(self, workspace, create_user):
        root = Page.objects.create(workspace=workspace, owned_by=create_user, is_global=True, name="Root")
        return Page.objects.create(
            workspace=workspace, owned_by=create_user, is_global=True, parent=root, access=3, name="Child"
        )

    def test_deletes_wiki_pages_and_keeps_project_pages(self, workspace, create_user, project_page, wiki_page):
        delete_wiki_pages(django_apps, None)

        assert not Page.objects.filter(is_global=True).exists()
        assert Page.all_objects.filter(is_global=True).count() == 2
        assert Page.objects.filter(pk=project_page.pk).exists()

    def test_marks_only_wiki_images_deleted(self, workspace, create_user, project_page, wiki_page):
        wiki_image = _asset(workspace, wiki_page, "wiki.png")
        project_image = _asset(workspace, project_page, "project.png")

        delete_wiki_pages(django_apps, None)

        wiki_image.refresh_from_db()
        project_image.refresh_from_db()
        assert wiki_image.is_deleted is True
        assert project_image.is_deleted is False

    def test_clears_favorites_recents_and_publish_rows(self, workspace, create_user, project_page, wiki_page):
        for page in (wiki_page, project_page):
            UserFavorite.objects.create(
                workspace=workspace, user=create_user, entity_type="page", entity_identifier=page.id
            )
            UserRecentVisit.objects.create(
                workspace=workspace, user=create_user, entity_name="page", entity_identifier=page.id
            )
        DeployBoard.objects.create(workspace=workspace, entity_name="page", entity_identifier=wiki_page.id)

        delete_wiki_pages(django_apps, None)

        assert list(UserFavorite.objects.values_list("entity_identifier", flat=True)) == [project_page.id]
        assert list(UserRecentVisit.objects.values_list("entity_identifier", flat=True)) == [project_page.id]
        assert not DeployBoard.objects.filter(entity_name="page").exists()

    def test_access_levels_of_the_wiki_become_private(self, workspace, create_user, wiki_page):
        delete_wiki_pages(django_apps, None)

        assert set(Page.all_objects.values_list("access", flat=True)) <= {Page.PUBLIC_ACCESS, Page.PRIVATE_ACCESS}

    def test_global_page_linked_to_a_deleted_project_link_is_kept(self, workspace, create_user):
        """A page whose project link was soft-deleted is a deleted project page, not a wiki page."""
        project = Project.objects.create(name="Q", identifier="QQQ", workspace=workspace)
        page = Page.objects.create(workspace=workspace, owned_by=create_user, is_global=True, name="Linked")
        link = ProjectPage.objects.create(project=project, page=page, workspace=workspace)
        link.delete()

        delete_wiki_pages(django_apps, None)

        assert Page.objects.filter(pk=page.pk).exists()
