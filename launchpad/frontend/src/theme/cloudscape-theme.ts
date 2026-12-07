import type { Theme } from "@cloudscape-design/components/theming";

import { TOKENS as T } from "./tokens";

/**
 * The data pages (Cloudscape components) on the console's design variables. Cloudscape's
 * default look is its own product's (blue pill buttons, 16 px container corners); this
 * overrides the tokens its theming interface exposes with the console's values, so both
 * halves of the console read as one. Applied once, when the data pages' layout loads
 * (`coa-shell/CoaLayout.tsx`).
 *
 * What the interface does not reach (spacing, the height of a table row, the shape of a
 * status indicator) stays Cloudscape's.
 */
export const cloudscapeTheme: Theme = {
  tokens: {
    // type
    fontFamilyBase: T.font,
    fontFamilyMonospace: T.mono,
    // surfaces and lines
    colorBackgroundLayoutMain: T["bg-page"],
    colorBackgroundLayoutToolbar: T["bg-page"],
    colorBackgroundContainerContent: T["bg-surface"],
    colorBackgroundContainerHeader: T["bg-surface"],
    colorBackgroundCellShaded: T["bg-subtle"],
    colorBackgroundDropdownItemHover: T["bg-hover"],
    colorBackgroundItemSelected: T["bg-selected"],
    colorBackgroundDropdownItemSelected: T["bg-selected"],
    colorBorderDividerDefault: T.line,
    colorBorderDividerSecondary: T.line,
    colorBorderLayout: T.line,
    colorBorderContainerTop: T.line,
    colorBorderInputDefault: T["line-control"],
    colorBorderControlDefault: T["line-control"],
    colorBorderDropdownContainer: T["line-control"],
    // ink
    colorTextHeadingDefault: T["ink-heading"],
    colorTextHeadingSecondary: T["ink-3"],
    colorTextBodyDefault: T.ink,
    colorTextBodySecondary: T["ink-3"],
    colorTextFormDefault: T.ink,
    colorTextFormSecondary: T["ink-3"],
    colorTextLabel: T["ink-3"],
    colorTextGroupLabel: T["ink-3"],
    colorTextEmpty: T["ink-3"],
    colorTextCounter: T["ink-3"],
    colorTextInputPlaceholder: T["ink-3"],
    colorTextBreadcrumbCurrent: T["ink-3"],
    colorTextBreadcrumbIcon: T["ink-3"],
    colorTextInteractiveDefault: T["ink-2"],
    colorTextInteractiveHover: T["ink-heading"],
    colorTextInteractiveActive: T["ink-heading"],
    colorTextInteractiveDisabled: T["ink-4"],
    // the primary action: near black
    colorBackgroundButtonPrimaryDefault: T.action,
    colorBackgroundButtonPrimaryHover: T["action-hover"],
    colorBackgroundButtonPrimaryActive: T["action-hover"],
    colorBorderButtonPrimaryDefault: T.action,
    colorBorderButtonPrimaryHover: T["action-hover"],
    colorBorderButtonPrimaryActive: T["action-hover"],
    colorTextButtonPrimaryDefault: T["action-ink"],
    colorTextButtonPrimaryHover: T["action-ink"],
    colorTextButtonPrimaryActive: T["action-ink"],
    // every other button: an outline
    colorBackgroundButtonNormalDefault: T["bg-surface"],
    colorBackgroundButtonNormalHover: T["bg-hover"],
    colorBackgroundButtonNormalActive: T["bg-hover"],
    colorBorderButtonNormalDefault: T["line-control"],
    colorBorderButtonNormalHover: T["ink-2"],
    colorBorderButtonNormalActive: T["ink-2"],
    colorTextButtonNormalDefault: T["ink-2"],
    colorTextButtonNormalHover: T["ink-heading"],
    colorTextButtonNormalActive: T["ink-heading"],
    colorBackgroundButtonLinkHover: T["bg-hover"],
    colorBackgroundButtonLinkActive: T["bg-hover"],
    // the one blue: links, selection, focus
    colorTextLinkDefault: T.link,
    colorTextLinkHover: T["link-strong"],
    colorTextLinkButtonNormalDefault: T.link,
    colorTextLinkButtonNormalHover: T["link-strong"],
    colorTextLinkButtonNormalActive: T["link-strong"],
    colorTextButtonLinkDefault: T.link,
    colorTextButtonLinkHover: T["link-strong"],
    colorTextButtonLinkActive: T["link-strong"],
    colorTextLinkInfoDefault: T.link,
    colorTextLinkInfoHover: T["link-strong"],
    colorTextAccent: T.link,
    colorTextDropdownItemHighlighted: T["ink-heading"],
    colorBorderItemFocused: T.link,
    colorBorderInputFocused: T.link,
    colorBorderItemSelected: T.link,
    colorBorderDropdownItemFocused: T.link,
    colorBackgroundControlChecked: T.link,
    colorItemSelected: T.link,
    colorTextLayoutToggleSelected: T["action-ink"],
    colorBackgroundLayoutToggleSelectedDefault: T.action,
    colorBackgroundLayoutToggleSelectedHover: T["action-hover"],
    colorBackgroundLayoutToggleSelectedActive: T["action-hover"],
    colorBackgroundSegmentActive: T.link,
    // icons that act (a select's caret, an inline edit): ink, like the console's own
    colorTextButtonInlineIconDefault: T["ink-2"],
    colorTextButtonInlineIconHover: T["ink-heading"],
    colorBackgroundToggleCheckedDisabled: T["link-soft"],
    // links are told by their colour; the underline comes on hover
    colorTextLinkDecorationDefault: "transparent",
    // status
    colorTextStatusSuccess: T.ok,
    colorTextStatusError: T.err,
    colorTextStatusWarning: T.warn,
    colorTextStatusInfo: T.info,
    colorTextStatusInactive: T.idle,
    colorBackgroundStatusSuccess: T["ok-bg"],
    colorBackgroundStatusError: T["err-bg"],
    colorBackgroundStatusWarning: T["warn-bg"],
    colorBackgroundStatusInfo: T["info-bg"],
    colorBorderStatusSuccess: T.ok,
    colorBorderStatusError: T.err,
    colorBorderStatusWarning: T["warn-line"],
    colorBorderStatusInfo: T.info,
    // shape
    // a hairline on buttons; one more pixel of padding keeps them as tall as an input (32 px)
    borderWidthButton: "1px",
    spaceButtonVertical: "5px",
    borderRadiusContainer: T["radius-container"],
    borderRadiusButton: T["radius-control"],
    borderRadiusInput: T["radius-control"],
    borderRadiusDropdown: T["radius-control"],
    borderRadiusItem: T["radius-control"],
    borderRadiusAlert: T["radius-control"],
    borderRadiusBadge: T["radius-badge"],
    borderRadiusControlDefaultFocusRing: T["radius-control"],
    borderRadiusTabsFocusRing: T["radius-control"],
  },
};
