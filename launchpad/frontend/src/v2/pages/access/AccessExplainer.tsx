import { useTranslation } from "react-i18next";

import "./access.css";

/**
 * What "users and roles" are for, in the three questions they answer: who may sign in,
 * what they may do to Agents, which data they may query. On top of the Users page (for the
 * administrator who decides them) and of "My access" (for the person they are about).
 */
export function AccessExplainer({ mine = false }: { mine?: boolean }) {
  const { t } = useTranslation();
  const scope = mine ? "mine" : "all";
  return (
    <section className="v2-access-explain" data-testid="v2-access-explain" aria-label={t(`v2.access.explain.${scope}.title`)}>
      <h2>{t(`v2.access.explain.${scope}.title`)}</h2>
      <ol>
        {(["who", "agent", "data"] as const).map((item) => (
          <li key={item}>
            <b>{t(`v2.access.explain.${item}.title`)}</b>
            <span>{t(`v2.access.explain.${scope}.${item}`)}</span>
          </li>
        ))}
      </ol>
    </section>
  );
}
