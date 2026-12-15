/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import { observer } from "mobx-react";
import { GlobeOutline, InfoOutline, LockOutline, MembersOutline, ShieldOutline } from "@makeplane/propel/icons";
// plane imports
import { Avatar } from "@makeplane/propel/components/avatar";
import { Icon } from "@makeplane/propel/components/icon";
import { Tooltip } from "@makeplane/propel/components/tooltip";
import { FavoriteStar } from "@plane/blocks/common";
import { EPageAccess } from "@plane/constants";
import { useTranslation } from "@plane/i18n";
import { renderFormattedDate, getFileURL } from "@plane/utils";
// hooks
import { useMember } from "@/hooks/store/use-member";
import { usePageOperations } from "@/hooks/use-page-operations";
// plane web hooks
import type { EPageStoreType } from "@/hooks/store";
// store
import type { TPageInstance } from "@/store/pages/base-page";
// local imports
import type { TPageActions, TPageActionsMenuItem } from "../dropdowns";
import { PageActions } from "../dropdowns";

const DEFAULT_OPTIONS_ORDER: TPageActions[] = [
  "open-in-new-tab",
  "copy-link",
  "make-a-copy",
  "toggle-lock",
  "toggle-access",
  "archive-restore",
  "delete",
];

type Props = {
  extraOptions?: TPageActionsMenuItem[];
  optionsOrder?: TPageActions[];
  page: TPageInstance;
  parentRef: React.RefObject<HTMLElement | null>;
  storeType: EPageStoreType;
};

export const BlockItemAction = observer(function BlockItemAction(props: Props) {
  const { extraOptions, optionsOrder = DEFAULT_OPTIONS_ORDER, page, parentRef, storeType } = props;
  // plane hooks
  const { t } = useTranslation();
  // store hooks
  const { getUserDetails } = useMember();
  // page operations
  const { pageOperations } = usePageOperations({
    page,
  });
  // derived values
  const { access, created_at, is_favorite, owned_by, canCurrentUserFavoritePage } = page;
  const ownerDetails = owned_by ? getUserDetails(owned_by) : undefined;

  return (
    <>
      {/* page access (admins-only and members-only exist for wiki pages only) */}
      <div
        className="grid size-(--control-height-sm) cursor-default place-items-center text-icon-secondary [--node-size:var(--control-glyph-sm)]"
        data-testid={
          access === EPageAccess.ADMIN
            ? "page-access-admins-only"
            : access === EPageAccess.MEMBERS
              ? "page-access-members-only"
              : undefined
        }
      >
        <Tooltip
          label={
            access === EPageAccess.ADMIN
              ? t("wiki.access.admins_only")
              : access === EPageAccess.MEMBERS
                ? t("wiki.access.members_only")
                : access === EPageAccess.PUBLIC
                  ? "Public"
                  : "Private"
          }
        >
          <Icon
            icon={
              access === EPageAccess.ADMIN
                ? ShieldOutline
                : access === EPageAccess.MEMBERS
                  ? MembersOutline
                  : access === EPageAccess.PUBLIC
                    ? GlobeOutline
                    : LockOutline
            }
          />
        </Tooltip>
      </div>
      {/* page details */}
      <div className="grid size-6 cursor-default place-items-center">
        <Tooltip label={`Owned by: ${ownerDetails?.display_name ?? ""}`} layout="stacked">
          <Avatar
            alt={ownerDetails?.display_name}
            fallback={ownerDetails?.display_name?.[0]?.toUpperCase()}
            src={getFileURL(ownerDetails?.avatar_url ?? "")}
            size="2xs"
          />
        </Tooltip>
      </div>
      {/* page info */}
      <div className="grid size-(--control-height-sm) cursor-default place-items-center text-icon-secondary [--node-size:var(--control-glyph-sm)]">
        <Tooltip label={`Created on ${renderFormattedDate(created_at)}`} layout="stacked">
          <Icon icon={InfoOutline} />
        </Tooltip>
      </div>

      {/* favorite/unfavorite */}
      {canCurrentUserFavoritePage && (
        <FavoriteStar
          onClick={(e) => {
            e.preventDefault();
            e.stopPropagation();
            pageOperations.toggleFavorite();
          }}
          selected={is_favorite}
        />
      )}

      {/* quick actions dropdown */}
      <PageActions
        extraOptions={extraOptions}
        optionsOrder={optionsOrder}
        page={page}
        parentRef={parentRef}
        storeType={storeType}
      />
    </>
  );
});
