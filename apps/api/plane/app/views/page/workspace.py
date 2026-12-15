# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""
Workspace wiki pages: project-less Page(is_global=True) rows served under
/api/workspaces/<slug>/wiki/. Mirrors the project page views in base.py, with
the ProjectMember checks replaced by WorkspaceMember roles.
"""

# Python imports
import json
import uuid
from datetime import datetime
from django.core.serializers.json import DjangoJSONEncoder

# Django imports
from django.db.models import (
    Case,
    Count,
    Exists,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    UUIDField,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce
from django.contrib.postgres.aggregates import ArrayAgg
from django.contrib.postgres.fields import ArrayField
from django.db import IntegrityError, transaction
from django.http import StreamingHttpResponse

# Third party imports
from rest_framework import status
from rest_framework.response import Response

# Module imports
from plane.app.permissions.wiki_page import (
    ADMIN,
    MEMBER,
    WIKI_ACCESS_LEVELS,
    WorkspacePagePermission,
    WorkspacePagePublishPermission,
    annotate_is_published,
    annotate_project_wiki,
    can_change_wiki_page_access,
    can_view_wiki_page,
    get_workspace_role,
    unpublish_wiki_pages,
    visible_wiki_pages_queryset,
    wiki_page_visibility_q,
    wiki_pages_queryset,
)
from plane.app.serializers.page import (
    PageBinaryUpdateSerializer,
    PageVersionDetailSerializer,
    PageVersionSerializer,
)
from plane.app.serializers.wiki_page import (
    WorkspacePageDetailSerializer,
    WorkspacePageSerializer,
)
from plane.app.views.base import BaseAPIView, BaseViewSet
from plane.app.views.page.base import unarchive_archive_page_and_descendants
from plane.bgtasks.copy_s3_object import copy_s3_objects_of_description_and_assets
from plane.bgtasks.page_transaction_task import page_transaction
from plane.bgtasks.page_version_task import track_page_version
from plane.bgtasks.recent_visited_task import recent_visited_task
from plane.db.models import (
    DeployBoard,
    Page,
    PageLog,
    PageVersion,
    UserFavorite,
    UserRecentVisit,
    Workspace,
)
from plane.utils.content_validator import validate_html_content
from plane.utils.error_codes import ERROR_CODES
from plane.utils.order_queryset import PAGE_ORDER_BY_ALLOWLIST, sanitize_order_by

# Payload keys the live server sends when it writes back the binary converted
# from description_html on the first open of a page


def _visible_wiki_pages(slug, user, role=None):
    return visible_wiki_pages_queryset(slug, user, role)


ACCESS_DENIED_ERROR = "Access cannot be updated since this page is owned by someone else"


def annotated_wiki_pages(slug, user, order_by=None):
    """
    Visible wiki pages annotated to match the project PageSerializer output
    (is_favorite, label_ids, project_ids=[]) plus the nesting fields.
    """
    role = get_workspace_role(user, slug)
    favorite_subquery = UserFavorite.objects.filter(
        user=user,
        entity_type="page",
        entity_identifier=OuterRef("pk"),
        workspace__slug=slug,
    )
    # Sub pages the user can see (archived and soft-deleted excluded)
    sub_pages_subquery = (
        Page.objects.filter(parent_id=OuterRef("pk"), archived_at__isnull=True)
        .filter(wiki_page_visibility_q(user, role))
        .order_by()
        .values("parent_id")
        .annotate(count=Count("id"))
        .values("count")
    )
    return (
        annotate_is_published(annotate_project_wiki(_visible_wiki_pages(slug, user, role)))
        .select_related("workspace")
        .select_related("owned_by")
        .prefetch_related("labels")
        .annotate(
            is_favorite=Exists(favorite_subquery),
            sub_pages_count=Coalesce(
                Subquery(sub_pages_subquery, output_field=IntegerField()),
                Value(0),
            ),
        )
        # Favourites stay pinned first; the sanitized user ordering is the
        # secondary sort, with id as a stable tiebreak.
        .order_by(
            "-is_favorite",
            sanitize_order_by(order_by, PAGE_ORDER_BY_ALLOWLIST, default="sort_order"),
            "id",
        )
        .annotate(
            label_ids=Coalesce(
                ArrayAgg(
                    "page_labels__label_id",
                    distinct=True,
                    filter=Q(
                        page_labels__label_id__isnull=False,
                        page_labels__deleted_at__isnull=True,
                    ),
                ),
                Value([], output_field=ArrayField(UUIDField())),
            ),
            # Wiki pages never belong to a project; keep the TPage shape
            project_ids=Cast(
                Value([], output_field=ArrayField(UUIDField())),
                output_field=ArrayField(UUIDField()),
            ),
        )
        .distinct()
    )


class WorkspacePageViewSet(BaseViewSet):
    serializer_class = WorkspacePageSerializer
    model = Page
    permission_classes = [WorkspacePagePermission]
    search_fields = ["name"]

    def get_queryset(self):
        return self.filter_queryset(
            annotated_wiki_pages(self.kwargs.get("slug"), self.request.user, self.request.GET.get("order_by"))
        )

    def _get_page(self, slug, page_id):
        return wiki_pages_queryset(slug).get(pk=page_id)

    def _serializer_context(self, slug, workspace_id=None):
        return {
            "slug": slug,
            "workspace_id": workspace_id,
            "owned_by_id": self.request.user.id,
            "request_user": self.request.user,
        }

    def list(self, request, slug):
        queryset = self.get_queryset()

        page_type = request.GET.get("type")
        if page_type == "all":
            queryset = queryset.filter(archived_at__isnull=True)
        elif page_type == "public":
            queryset = queryset.filter(access=Page.PUBLIC_ACCESS, archived_at__isnull=True)
        elif page_type == "private":
            queryset = queryset.filter(access=Page.PRIVATE_ACCESS, archived_at__isnull=True)
        elif page_type == "admins":
            queryset = queryset.filter(access=Page.ADMIN_ACCESS, archived_at__isnull=True)
        elif page_type == "members":
            queryset = queryset.filter(access=Page.MEMBERS_ACCESS, archived_at__isnull=True)
        elif page_type == "archived":
            queryset = queryset.filter(archived_at__isnull=False)

        parent = request.GET.get("parent")
        if parent is not None:
            if parent in ("", "null"):
                queryset = queryset.filter(parent__isnull=True)
            else:
                try:
                    queryset = queryset.filter(parent_id=uuid.UUID(parent))
                except ValueError:
                    return Response({"error": "Invalid parent"}, status=status.HTTP_400_BAD_REQUEST)

        pages = WorkspacePageSerializer(queryset, many=True).data
        return Response(pages, status=status.HTTP_200_OK)

    def create(self, request, slug):
        workspace = Workspace.objects.get(slug=slug)

        description_html = request.data.get("description_html") or "<p></p>"
        is_valid, error_message, sanitized_html = validate_html_content(description_html)
        if not is_valid:
            return Response({"description_html": [error_message]}, status=status.HTTP_400_BAD_REQUEST)
        if sanitized_html is not None:
            description_html = sanitized_html

        description_binary = None
        if request.data.get("description_binary"):
            binary_serializer = PageBinaryUpdateSerializer(
                data={"description_binary": request.data.get("description_binary")}
            )
            if not binary_serializer.is_valid():
                return Response(binary_serializer.errors, status=status.HTTP_400_BAD_REQUEST)
            description_binary = binary_serializer.validated_data.get("description_binary")

        serializer = WorkspacePageSerializer(
            data=request.data,
            context={
                **self._serializer_context(slug, workspace.id),
                "description_json": request.data.get("description_json") or {},
                "description_binary": description_binary,
                "description_html": description_html,
            },
        )

        if serializer.is_valid():
            page = serializer.save()
            # capture the page transaction
            page_transaction.delay(
                new_description_html=description_html,
                old_description_html=None,
                page_id=page.id,
            )
            page = self.get_queryset().get(pk=page.id)
            serializer = WorkspacePageDetailSerializer(page)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def partial_update(self, request, slug, page_id):
        page = self._get_page(slug, page_id)

        if page.is_locked:
            return Response({"error": "Page is locked"}, status=status.HTTP_400_BAD_REQUEST)

        # The owner sets any access; admins move pages between public / admins / members
        if "access" in request.data and not can_change_wiki_page_access(
            page, request.user, get_workspace_role(request.user, slug), request.data.get("access")
        ):
            return Response({"error": ACCESS_DENIED_ERROR}, status=status.HTTP_403_FORBIDDEN)

        serializer = WorkspacePageDetailSerializer(
            page,
            data=request.data,
            partial=True,
            context=self._serializer_context(slug, page.workspace_id),
        )
        page_description = page.description_html
        if serializer.is_valid():
            serializer.save()
            # Only public pages stay published
            if serializer.instance.access != Page.PUBLIC_ACCESS:
                unpublish_wiki_pages([page.id], page.workspace_id)
            # capture the page transaction
            if request.data.get("description_html"):
                page_transaction.delay(
                    new_description_html=serializer.instance.description_html,
                    old_description_html=page_description,
                    page_id=page_id,
                )

            page = self.get_queryset().get(pk=page_id)
            return Response(WorkspacePageDetailSerializer(page).data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def retrieve(self, request, slug, page_id=None):
        page = self.get_queryset().filter(pk=page_id).first()
        if page is None:
            return Response({"error": "Page not found"}, status=status.HTTP_404_NOT_FOUND)

        track_visit = request.query_params.get("track_visit", "true").lower() == "true"
        issue_ids = PageLog.objects.filter(page_id=page_id, entity_name="issue").values_list(
            "entity_identifier", flat=True
        )
        data = WorkspacePageDetailSerializer(page).data
        data["issue_ids"] = issue_ids
        if track_visit:
            recent_visited_task.delay(
                slug=slug,
                entity_name="page",
                entity_identifier=page_id,
                user_id=request.user.id,
                project_id=None,
            )
        return Response(data, status=status.HTTP_200_OK)

    def lock(self, request, slug, page_id):
        page = self._get_page(slug, page_id)
        page.is_locked = True
        page.save()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def unlock(self, request, slug, page_id):
        page = self._get_page(slug, page_id)
        page.is_locked = False
        page.save()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def access(self, request, slug, page_id):
        access = request.data.get("access", 0)
        if access not in WIKI_ACCESS_LEVELS:
            return Response({"error": "Invalid access"}, status=status.HTTP_400_BAD_REQUEST)

        page = self._get_page(slug, page_id)

        # The owner sets any access; admins move pages between public / admins / members
        if not can_change_wiki_page_access(page, request.user, get_workspace_role(request.user, slug), access):
            return Response({"error": ACCESS_DENIED_ERROR}, status=status.HTTP_403_FORBIDDEN)

        page.access = access
        page.save()

        # Only public pages stay published
        if access != Page.PUBLIC_ACCESS:
            unpublish_wiki_pages([page.id], page.workspace_id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _is_owner_or_admin(self, request, slug, page):
        return page.owned_by_id == request.user.id or get_workspace_role(request.user, slug) == ADMIN

    def archive(self, request, slug, page_id):
        page = self._get_page(slug, page_id)

        # only the owner or admin can archive the page
        if not self._is_owner_or_admin(request, slug, page):
            return Response(
                {"error": "Only the owner or admin can archive the page"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        UserFavorite.objects.filter(entity_type="page", entity_identifier=page_id, workspace__slug=slug).delete()

        # Archives the page and all its descendants
        unarchive_archive_page_and_descendants(page_id, datetime.now())

        # Archived pages can't stay published (the descendants were archived too)
        unpublish_wiki_pages(
            wiki_pages_queryset(slug).filter(archived_at__isnull=False).values("id"),
            page.workspace_id,
        )

        return Response({"archived_at": str(datetime.now())}, status=status.HTTP_200_OK)

    def unarchive(self, request, slug, page_id):
        page = self._get_page(slug, page_id)

        # only the owner or admin can un archive the page
        if not self._is_owner_or_admin(request, slug, page):
            return Response(
                {"error": "Only the owner or admin can un archive the page"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # if parent archived then page will be un archived breaking hierarchy
        if page.parent_id and page.parent.archived_at:
            page.parent = None
            page.save(update_fields=["parent"])

        # Restores the page and all its descendants
        unarchive_archive_page_and_descendants(page_id, None)

        return Response(status=status.HTTP_204_NO_CONTENT)

    def destroy(self, request, slug, page_id):
        page = self._get_page(slug, page_id)

        if page.archived_at is None:
            return Response(
                {"error": "The page should be archived before deleting"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not self._is_owner_or_admin(request, slug, page):
            return Response(
                {"error": "Only admin or owner can delete the page"},
                status=status.HTTP_403_FORBIDDEN,
            )

        # remove parent from all the children so they are not cascaded
        _ = Page.objects.filter(parent_id=page_id, workspace__slug=slug).update(parent=None)

        page.delete()
        unpublish_wiki_pages([page_id], page.workspace_id)
        # Delete the user favorite page
        UserFavorite.objects.filter(
            workspace__slug=slug,
            entity_identifier=page_id,
            entity_type="page",
        ).delete(soft=False)
        # Delete the page from recent visit
        UserRecentVisit.objects.filter(
            project_id__isnull=True,
            workspace__slug=slug,
            entity_identifier=page_id,
            entity_name="page",
        ).delete(soft=False)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def summary(self, request, slug):
        queryset = annotate_is_published(_visible_wiki_pages(slug, request.user))

        stats = queryset.aggregate(
            public_pages=Count(
                Case(
                    When(access=Page.PUBLIC_ACCESS, archived_at__isnull=True, then=1),
                    output_field=IntegerField(),
                )
            ),
            private_pages=Count(
                Case(
                    When(access=Page.PRIVATE_ACCESS, archived_at__isnull=True, then=1),
                    output_field=IntegerField(),
                )
            ),
            # Non-admins only count the admins-only pages they own
            admin_pages=Count(
                Case(
                    When(access=Page.ADMIN_ACCESS, archived_at__isnull=True, then=1),
                    output_field=IntegerField(),
                )
            ),
            # Guests only count the members-only pages they own
            members_pages=Count(
                Case(
                    When(access=Page.MEMBERS_ACCESS, archived_at__isnull=True, then=1),
                    output_field=IntegerField(),
                )
            ),
            archived_pages=Count(Case(When(archived_at__isnull=False, then=1), output_field=IntegerField())),
            published_pages=Count(Case(When(is_published=True, then=1), output_field=IntegerField())),
        )

        return Response(stats, status=status.HTTP_200_OK)


class WorkspacePagesDescriptionViewSet(BaseViewSet):
    permission_classes = [WorkspacePagePermission]

    def retrieve(self, request, slug, page_id):
        page = _visible_wiki_pages(slug, request.user).get(pk=page_id)
        binary_data = page.description_binary

        def stream_data():
            if binary_data:
                yield binary_data
            else:
                yield b""

        response = StreamingHttpResponse(stream_data(), content_type="application/octet-stream")
        response["Content-Disposition"] = 'attachment; filename="page_description.bin"'
        return response

    def partial_update(self, request, slug, page_id):
        page = _visible_wiki_pages(slug, request.user).get(pk=page_id)

        if page.is_locked:
            return Response(
                {
                    "error_code": ERROR_CODES["PAGE_LOCKED"],
                    "error_message": "PAGE_LOCKED",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if page.archived_at:
            return Response(
                {
                    "error_code": ERROR_CODES["PAGE_ARCHIVED"],
                    "error_message": "PAGE_ARCHIVED",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Store the old description_html before saving (needed for both tasks)
        old_description_html = page.description_html

        # Serialize the existing instance
        existing_instance = json.dumps({"description_html": old_description_html}, cls=DjangoJSONEncoder)

        # Use serializer for validation and update
        serializer = PageBinaryUpdateSerializer(page, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()

            # Capture the page transaction
            if request.data.get("description_html"):
                page_transaction.delay(
                    new_description_html=request.data.get("description_html", "<p></p>"),
                    old_description_html=old_description_html,
                    page_id=page_id,
                )

            # Run background tasks
            track_page_version.delay(
                page_id=page_id,
                existing_instance=existing_instance,
                user_id=request.user.id,
            )
            return Response({"message": "Updated successfully"})
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class WorkspacePageVersionEndpoint(BaseAPIView):
    permission_classes = [WorkspacePagePermission]

    def get(self, request, slug, page_id, pk=None):
        # Scope versions to a wiki page of the URL workspace the user can see
        page = _visible_wiki_pages(slug, request.user).get(pk=page_id)
        page_versions = PageVersion.objects.filter(workspace__slug=slug, page_id=page.id)
        if pk:
            page_version = page_versions.get(pk=pk)
            serializer = PageVersionDetailSerializer(page_version)
            return Response(serializer.data, status=status.HTTP_200_OK)

        serializer = PageVersionSerializer(page_versions, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class WorkspacePageDuplicateEndpoint(BaseAPIView):
    permission_classes = [WorkspacePagePermission]

    def post(self, request, slug, page_id):
        page = wiki_pages_queryset(slug).get(pk=page_id)

        # check for permission
        if not can_view_wiki_page(page, request.user, get_workspace_role(request.user, slug)):
            return Response({"error": "Permission denied"}, status=status.HTTP_403_FORBIDDEN)

        # The copy keeps parent, sort_order and is_global; no ProjectPage rows
        page.pk = None
        page.name = f"{page.name} (Copy)"
        page.description_binary = None
        page.owned_by = request.user
        page.created_by = request.user
        page.updated_by = request.user
        page.save()

        page_transaction.delay(
            new_description_html=page.description_html,
            old_description_html=None,
            page_id=page.id,
        )

        # Copy the s3 objects uploaded in the page
        copy_s3_objects_of_description_and_assets.delay(
            entity_name="PAGE",
            entity_identifier=page.id,
            project_id=None,
            slug=slug,
            user_id=request.user.id,
        )

        page = annotated_wiki_pages(slug, request.user).get(pk=page.id)
        serializer = WorkspacePageDetailSerializer(page)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class WorkspacePagePublishEndpoint(BaseAPIView):
    """
    Publish a wiki page to the docs site (POST) or unpublish it (DELETE).
    Published = a live DeployBoard(entity_name="page") row for the page; the
    v1 wiki feed read by the docs exporter only returns published pages.
    """

    permission_classes = [WorkspacePagePublishPermission]

    def _response(self, slug, request, page_id):
        page = annotated_wiki_pages(slug, request.user).get(pk=page_id)
        return Response(WorkspacePageDetailSerializer(page).data, status=status.HTTP_200_OK)

    def post(self, request, slug, page_id):
        page = _visible_wiki_pages(slug, request.user).get(pk=page_id)

        if page.access != Page.PUBLIC_ACCESS:
            return Response(
                {"error": "Only public pages can be published to the docs site"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if page.archived_at is not None:
            return Response(
                {"error": "Archived pages can't be published to the docs site"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not DeployBoard.objects.filter(
            entity_name="page", entity_identifier=page.id, workspace_id=page.workspace_id
        ).exists():
            try:
                with transaction.atomic():
                    DeployBoard.objects.create(
                        entity_name="page",
                        entity_identifier=page.id,
                        workspace_id=page.workspace_id,
                    )
            except IntegrityError:
                # Published concurrently: the row exists, which is all we need
                pass

        return self._response(slug, request, page.id)

    def delete(self, request, slug, page_id):
        page = _visible_wiki_pages(slug, request.user).get(pk=page_id)
        unpublish_wiki_pages([page.id], page.workspace_id)
        return self._response(slug, request, page.id)


class WorkspacePageLiveAccessEndpoint(BaseAPIView):
    """Tell the live server whether the session user may open a wiki page's collaboration socket.

    The wiki counterpart of PageLiveAccessEndpoint: Hocuspocus hands a loaded document to every
    later connection without fetching it again, so the live server asks here on every connection
    with the user's own cookie. The rules mirror WorkspacePagePermission: an active workspace
    member who can see the page (wiki_access_levels), and edits only for workspace admins and
    members or the page owner. A denial is always a 404 so it never confirms the page exists.

    `?action=view` answers {project_id: null, read_only}; `?action=edit` answers {project_id: null}
    only for a user who may change the page. Lock and archive are left to the editor, as for
    project pages.
    """

    def get(self, request, slug, page_id):
        action = request.query_params.get("action")
        if action not in ("view", "edit"):
            return Response({"error": "action must be view or edit"}, status=status.HTTP_400_BAD_REQUEST)

        not_found = Response({"error": "Page not found"}, status=status.HTTP_404_NOT_FOUND)
        role = get_workspace_role(request.user, slug)
        if not role:
            return not_found
        page = wiki_pages_queryset(slug).filter(pk=page_id).only("id", "owned_by_id", "access").first()
        if page is None or not can_view_wiki_page(page, request.user, role):
            return not_found

        read_only = page.owned_by_id != request.user.id and role not in (ADMIN, MEMBER)
        if action == "edit":
            return not_found if read_only else Response({"project_id": None})
        return Response({"project_id": None, "read_only": read_only})
