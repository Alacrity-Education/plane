# Removes the fork's workspace wiki (added by 0123_project_wiki .. 0125_page_members_access).
#
# Wiki pages are global pages with no project link (upstream never creates global pages). They are
# deleted the way Plane deletes a page: soft-deleted now and purged with their images, versions and
# logs by the hard-delete task after HARD_DELETE_AFTER_DAYS. Their images are marked deleted too.
# Favorites, recent visits and "publish to docs site" rows of those pages go now. The access levels
# only wiki pages used (admins only, members only) become private, so no page keeps a value upstream
# does not know.

from django.db import migrations, models
from django.db.models import Exists, OuterRef
from django.utils import timezone

ADMIN_ACCESS = 2
MEMBERS_ACCESS = 3
PRIVATE_ACCESS = 1


def delete_wiki_pages(apps, schema_editor):
    Page = apps.get_model("db", "Page")
    ProjectPage = apps.get_model("db", "ProjectPage")
    FileAsset = apps.get_model("db", "FileAsset")
    UserFavorite = apps.get_model("db", "UserFavorite")
    UserRecentVisit = apps.get_model("db", "UserRecentVisit")
    DeployBoard = apps.get_model("db", "DeployBoard")

    now = timezone.now()
    # Plain managers (soft-deleted rows included): a page with a deleted project link is a deleted
    # project page, not a wiki page
    wiki_pages = Page._base_manager.filter(is_global=True).exclude(
        Exists(ProjectPage._base_manager.filter(page_id=OuterRef("pk")))
    )
    page_ids = list(wiki_pages.values_list("id", flat=True))

    if page_ids:
        FileAsset._base_manager.filter(page_id__in=page_ids, is_deleted=False).update(is_deleted=True, deleted_at=now)
        UserFavorite._base_manager.filter(
            entity_type="page", entity_identifier__in=page_ids, deleted_at__isnull=True
        ).update(deleted_at=now)
        UserRecentVisit._base_manager.filter(entity_name="page", entity_identifier__in=page_ids).delete()
        DeployBoard._base_manager.filter(entity_name="page", entity_identifier__in=page_ids).delete()
        Page._base_manager.filter(id__in=page_ids, deleted_at__isnull=True).update(deleted_at=now)

    Page._base_manager.filter(access__in=[ADMIN_ACCESS, MEMBERS_ACCESS]).update(access=PRIVATE_ACCESS)


class Migration(migrations.Migration):
    dependencies = [
        ("db", "0126_merge_wiki_and_upstream"),
    ]

    operations = [
        # Deleted pages are not restored when the migration is reversed
        migrations.RunPython(delete_wiki_pages, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="page",
            name="access",
            field=models.PositiveSmallIntegerField(choices=[(0, "Public"), (1, "Private")], default=0),
        ),
        migrations.DeleteModel(
            name="ProjectWiki",
        ),
    ]
