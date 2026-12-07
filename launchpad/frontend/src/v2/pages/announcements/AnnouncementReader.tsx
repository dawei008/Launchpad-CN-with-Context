import { useState } from "react";
import { useTranslation } from "react-i18next";

import { Icon } from "../../../components/Icon";
import { api } from "../../../lib/api";
import { formatApiTime } from "../../../lib/timestamps";
import { useLoad } from "../../hooks";
import { Alert, Card, PageHeader, Pager, Spin } from "../../ui";
import { AnnouncementPreview } from "./Preview";

const PAGE_SIZE = 10;

/**
 * What the bell in the top bar opens for somebody who is not an administrator: the
 * published announcements, newest first, to read. Nothing here writes, and nothing of the
 * manager (drafts, revisions) is asked for.
 */
export function AnnouncementReader() {
  const { t, i18n } = useTranslation();
  const [page, setPage] = useState(1);
  const offset = (page - 1) * PAGE_SIZE;
  const { data, loading, error, reload } = useLoad(
    () => api.listAnnouncements(PAGE_SIZE, offset),
    `announcement-reader:${offset}`,
  );
  const rows = data?.announcements ?? [];
  const total = data?.total ?? 0;
  const date = (iso: string) =>
    formatApiTime(iso, i18n.language, { year: "numeric", month: "short", day: "numeric" }) ?? iso;

  return (
    <>
      <PageHeader title={t("v2.home.board.title")} desc={t("announcements.readerDesc")} />
      <Card testId="v2-announcement-reader">
        {error && (
          <Alert tone="error">
            {error}{" "}
            <button type="button" className="v2-link" onClick={reload} data-testid="v2-announcement-reader-retry">
              {t("v2.common.retry")}
            </button>
          </Alert>
        )}
        {loading && !data && <Spin />}
        {data && rows.length === 0 && (
          <div className="v2-table-empty" data-testid="v2-announcement-reader-empty">
            <Icon name="announcement" size={28} />
            <div>{t("announcements.publicEmpty")}</div>
          </div>
        )}
        <div className="v2-announcements-reader">
          {rows.map((row) => (
            <article key={row.id} data-testid={`v2-announcement-${row.id}`}>
              <time dateTime={row.published_at}>{date(row.published_at)}</time>
              <AnnouncementPreview content={row} />
            </article>
          ))}
        </div>
        {total > PAGE_SIZE && (
          <Pager
            page={page}
            pages={Math.ceil(total / PAGE_SIZE)}
            total={total}
            onPage={setPage}
            testId="v2-announcement-reader-pager"
          />
        )}
      </Card>
    </>
  );
}
