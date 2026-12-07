import { useTranslation } from "react-i18next";

import { PRODUCT_NAME } from "../lib/product";
import { V2Logo } from "./Logo";

/**
 * The brand of the top bar (the console's and the sign-in pages'): the mark, the product's
 * name, and beside it a small tag saying which regions it is for. The name is the one
 * constant (`lib/product.ts`); the tag is `v2.brandRegion`, in the reader's language. The
 * whole sentence (`v2.brand`: the name with the note in brackets) is the element's title.
 */
export function V2Brand() {
  const { t } = useTranslation();
  return (
    <>
      <V2Logo className="v2-brand-logo" />
      {/* its own box: on a narrow window the name shortens, the bar never scrolls */}
      <span className="v2-brand-name">{PRODUCT_NAME}</span>
      <small className="v2-brand-region" data-testid="v2-brand-region">{t("v2.brandRegion")}</small>
    </>
  );
}
