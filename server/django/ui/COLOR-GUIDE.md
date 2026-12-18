# flownexus color guide

Source of truth for color in the fleet UI and customer apps.
Usability comes first: a color tells the user what something is or what to
do, it never decorates. Tokens live in `static/ui/tokens.css`.

## Rules at a glance

1. Components use `--fnx-*` tokens only. No raw hex, no Tabler color classes
   for meaning (`text-green`, `bg-yellow-lt`) in new code.
2. The accent marks interaction only. It is never a status or data color.
   Avatars and other neutral chrome never use the accent.
3. Each status has one color, one icon and one label, the same in every view.
   The values come from Tabler's `--tblr-{color}-text` and `--tblr-{color}-lt`
   through the `--fnx-status-*` tokens.
4. Never color alone: status is always icon + label + color. Exception: in
   dense tables (Operations, LwM2M) the status column may show the icon
   only, if the icons differ in shape and the label is in the tooltip and
   in visually hidden text.
5. Warning and alert icons (`alert-triangle`, `alert-circle`) are only for
   real warnings and errors, never for empty or good states.
6. Charts use the status colors only for status data. Other data uses the
   sequential or the categorical palette.
7. Customer branding can change accent and neutrals, never status colors or
   chart semantics.
8. KPI numbers (summary tiles, counters) always use the body text color.
   The status color is only on the icon and the share strip.

## Roles of color

| Role | Tokens | Use for | Never use for |
|---|---|---|---|
| Accent | `--fnx-accent`, `-fg`, `-hover`, `-text`, `-soft` | primary action, active nav, selection, focus ring, sort icon, checked control, link hover | status, chart data, warnings, decoration, resting links |
| Status | `--fnx-status-*` | endpoint state, operation and update state, live updates reconnecting (grey) or stopped (warning) | buttons other than danger, decoration |
| Chart | `--fnx-chart-seq-*`, `--fnx-chart-unknown` | data series | UI controls, status |
| Neutral | `--fnx-surface-*`, `--fnx-border`, `--fnx-text*`, `--fnx-notice-*`, `--fnx-link-underline` | surfaces, text, borders, active backgrounds, link underline, the "All sites" scope banner | meaning on their own |

Accent `#f59d18` reaches only 2.16:1 on white. Light mode still shows the
same orange wherever WCAG allows it (see "Accent in light mode"). Rules for
all modes:

- Derive accent shades in oklch: lower or raise the lightness and cap the
  chroma (`oklch(from var(--fnx-accent) min(l, 0.5) min(c, 0.11) h)`).
  Do not mix the accent with black, because orange then turns muddy brown.
- Every filled accent element (`btn-primary`, active page, filled chips)
  uses `--fnx-accent` as fill, `--fnx-accent-hover` as hover fill and
  `--fnx-accent-fg` as text. `--fnx-accent-fg` is dark text for the
  flownexus orange (8.22:1) and white for the "Customer test" teal (5.01:1).
  No ad-hoc text colors on accent fills.
- Tabler's `--tblr-primary-text`, `--tblr-primary-lt`, `--tblr-primary-fg`
  and `--tblr-primary-darken` map to the fnx accent tokens, so Tabler
  components do not derive their own shades from `--tblr-primary`.
- Links have body-colored text and a 1 px underline in
  `--fnx-link-underline` (`--fnx-control-border`, neutral grey, 3.95:1 on
  white) with an offset of 0.2 em. An orange underline at rest read as a
  warning marker and made links louder than buttons. On hover
  the underline grows to 2 px in `--fnx-link-underline-hover` (the
  accent) and the text changes to `--fnx-link-hover-text`
  (`--fnx-accent-text`, 6.18:1 on white in light mode, light orange in
  dark mode). `--tblr-link-hover-color` maps to the same token, so the
  hover color always differs from the link color.
- Focus uses `--fnx-focus-ring`: the accent in light mode, near-white
  (`oklch(96% 0 0)`) in dark mode. In dark mode orange marks only active
  states (pressed tile ring, active nav, fills), so a focused tile never
  looks like the active tile.
- `--fnx-accent-soft` is allowed only for row selection and the bulk
  selection bar in light mode. Everything else that is "active" uses a
  neutral surface plus an accent indicator (see "Dark mode").

### Accent in light mode

WCAG 1.4.11 asks for 3:1 only for visuals that are required to identify a
component or its state. If another cue already identifies the state (text
weight or color, an icon, a shape, a surface), the accent mark is a
redundant cue and can use `#f59d18` directly. Each accent use is in one of
these classes:

| Class | Examples | Token, value | Contrast |
|---|---|---|---|
| Fill | `btn-primary`, active page, checked checkbox and radio, pressed theme button | `--fnx-accent` fill, `--fnx-accent-hover` hover fill, `--fnx-accent-fg` text and check mark | mark or text on fill 8.22:1; the dark mark identifies the checked box |
| Redundant indicator | active nav bar and icon, pressed tile ring (2 px outside the card, so the status strip cannot cover it; the tile also shows an x icon in body color), active sort icon (label turns body color and bold, icon changes shape), pressed "never registered" toggle border | `--fnx-accent` | 2.16:1 on white, allowed because another cue carries the state |
| Essential non-text indicator | focus ring | 2 px `--fnx-focus-ring` outline (accent in light mode, near-white in dark mode), offset 1 px, outside a 1 px `--fnx-focus-inner` line; on tiles offset 3 px (4 px outside the ring of a pressed tile), so the focus ring stands apart from the pressed ring | inner line 17.7:1 on white, 8.2:1 against the accent |
| Text | links, other accent text | body text with the neutral `--fnx-link-underline`, accent only on hover; if orange text is necessary: `--fnx-accent-text` (oklch, `#8b5500`) | body text 15.5:1; `--fnx-accent-text` 6.18:1 on white, 5.64:1 on `--fnx-accent-soft` |

- Do not use `#f59d18` as the only cue for a state, and never for text.
- Hover is neutral: a tile gets a stronger grey border, a shadow and its
  hover icon in body color; a table row gets a grey tint and the chevron,
  and the endpoint name keeps body color without an underline. The accent
  is not a hover cue.
- The "n never registered" toggle on the All tile uses the link style
  (body text, neutral underline, link hover) and shows a `filter` icon on hover and
  focus, so it reads as a filter and not as a tooltip.
- Every summary tile shows its corner icon at rest: a chevron when it
  opens a list (Overview), a funnel when it filters in place (Endpoints),
  an x on the pressed filter tile.
- Neutral marks that identify a control use `--fnx-control-border`:
  checkbox borders and inactive sort icons (`--fnx-icon-subtle`), 3.95:1
  on white and 3.55:1 on the table header.
- In dark mode the accent is already at 7.52:1 on the dark card, so every
  class uses `--fnx-accent`; `--fnx-accent-text` is at least 78 %
  lightness (7.85:1).

## Status colors

Each status has two colors: `--fnx-status-<state>-text` for labels
(at least 4.5:1) and `--fnx-status-<state>-ui` for icons, status dots,
`.card-progress` strips and chart status segments (at least 3:1). The
pill tint is `--fnx-status-<state>-bg`.

| Meaning | Tokens | Hue | Icon | `-text` in pill, light / dark | `-ui` light: value, on card / on pill tint |
|---|---|---|---|---|---|
| Online, OK | `--fnx-status-ok-text`, `-ui` | green | `circle-check` | 5.57 / 5.89 | `#0d9a3f`, 3.68 / 3.19 |
| Sleeping (expected inactivity, queue mode) | `--fnx-status-sleeping-text`, `-ui` | azure | `zzz` | 5.89 / 5.67 | `#0486d3`, 3.92 / 3.42 |
| Offline, failed, error (action needed) | `--fnx-status-error-text`, `-ui` | red | `plug-connected-x`, `alert-triangle` | 6.41 / 5.25 | `#e4312f`, 4.39 / 3.81 |
| In progress, updating | `--fnx-status-progress-text`, `-ui` | purple (violet) | `refresh` | 6.55 / 5.17 | `#954ad8`, 4.94 / 4.28 |
| Warning, degraded | `--fnx-status-warning-text`, `-ui` | none (custom) | `alert-triangle` (mandatory) | 5.98 / 10.03 (on card) | `#9b8600`, 3.62 / 3.14 |
| Unknown, never registered, not reported, other | `--fnx-status-unknown-text`, `-ui` | grey | `circle-dashed` | 5.32 / 6.14 | `#808080`, 3.95 / 3.50 |

- `-text` maps to Tabler 1.8 `--tblr-{green,azure,red,purple}-text` and
  `-bg` to `--tblr-{color}-lt` (the 10 % pill tint). Tabler has no
  `--tblr-gray-text`, so "unknown" uses the secondary text color for
  `-text` and `--fnx-control-border` for `-ui`.
- Light `-ui` values are custom oklch colors at about 60 % lightness
  (`oklch(60% 0.17 148)`, `oklch(60% 0.15 245)`, `oklch(60% 0.215 27)`,
  `oklch(57% 0.21 305)`, `oklch(62% 0.13 98)`). The `-text` values are
  too dark for icons and 4 px strips: navy and wine red look alike. The
  Tabler base colors (`--tblr-red` and so on, 4.76 to 4.85:1 on white) are
  less saturated and were not used. In dark mode `-ui` is equal to `-text`.
- `-ui` measures at least 3.14:1 on the pill tint and at least 3.28:1 on
  the strip track (`--fnx-surface-muted`) in light mode. In a pill the
  label uses `-text`, the icon and dot use `-ui`.
- Contrast values above were measured in the browser on the card (white,
  dark card `#22201d`) or on the pill tint over the card.
- Do not use `-ui` or the base `--tblr-green` and so on for text: on the
  pill tint the base colors reach only 4.16 to 4.21:1 in light mode and
  3.54 to 3.59:1 in dark mode. Tabler's `.status-<color>` and
  `.bg-<color>-lt` classes are also not used for status; use
  one modifier class, `fnx-tone-<tone>`, on `.status`, `.badge` or an icon
  (`ok`, `sleeping`, `error`, `progress`, `warning`, `unknown`). It sets the
  `-text`, `-ui` and `-bg` tokens of that status.
- Only warning keeps a custom value: Tabler's yellow is too close to the
  accent hue (see below).
- One status object per state defines label, icon, tone and help text
  together (`STATES` in `ui/states.py`, rendered via `{% state_badge %}`).
  Views do not pick colors themselves.
- One token pair per status everywhere: the "Offline" pill, the "Update
  failed" pill and the Offline tile icon all use `--fnx-status-error-text`
  for the label and `--fnx-status-error-ui` for the icon.
- Red and green always carry different icon shapes, so a user with
  red-green color blindness can tell them apart.
- Danger red is also the color of destructive actions, but only on the
  confirm button of their dialog (`btn-danger`: delete, revoke, remove,
  cancel update, factory reset). The button that opens the dialog is
  neutral, see "Components". It is never decorative.

### Warning (decided)

Tabler's yellow (`oklch(77% 0.166 71)`, `#f59f00`) has almost the same hue
as the accent (hue 70), so a "warning" pill would read as "selected" or
"clickable". Decision (option A, by the user):

- Warning uses hue 98 (lemon yellow), clearly yellower than the accent. Text
  uses `--fnx-status-warning-text` (`#736300` light, `#e5cb45` dark),
  icons use `--fnx-status-warning-ui` (`#9b8600` light, `#e5cb45` dark),
  fills use `--fnx-status-warning-fill` (`#efd127`) under dark text. All
  warning tokens use hue 98 in both themes.
- One warning tint, `--fnx-status-warning-bg` (32 % of the fill), for the
  "unlisted" badge, warning pills and the "Live updates stopped" pill. Text
  on it is body text; the icon uses `--fnx-status-warning-ui` (3.14:1).
- The `alert-triangle` icon is mandatory, except for "Live updates stopped",
  which uses `cloud-off`.
- The accent never appears on a status element.
- Used for real warnings: the "unlisted" HW badge, the Anomalies tile and
  "Live updates stopped" (the data on the page is stale); later for stale
  device data and low battery.
- Anomalies use warning, not error. Red is only for errors and failures,
  for example the offline state and the "Update failed" pill in a row.
- Live update states show in the topbar only while live updates do not
  work; connected state shows nothing. "Reconnecting…" is transient and
  neutral: muted grey text and icon (`--fnx-status-unknown-text`,
  `loader-2`, slow spin, no spin with reduced motion). "Live updates
  stopped since 12:03" follows repeated failures or a 4xx and is a warning:
  `cloud-off` in `--fnx-status-warning-ui`, body text in a pill with the
  warning tint `--fnx-status-warning-bg`, and a "Reload" button.

The rejected option B showed warnings as neutral text with the
`alert-triangle` icon in `--fnx-status-unknown-text`.

## Icons

- `alert-triangle` and `alert-circle` mean "warning" or "error" only. Do not
  use them for empty states, placeholders, zero counts or other good states.
- Empty states and placeholders use a neutral icon for the subject in
  `--tblr-secondary-color` (`file-code` for coredumps, `chart-line` for
  metrics, `inbox` for an empty list). The Issues navigation entry uses
  `bug`.
- A counter for problems (the Anomalies tile) shows `alert-triangle` in the
  warning color only when the count is above zero; at zero it shows a
  neutral icon (`activity`) in grey. Its number stays in the body text
  color (rule 8).

## Components

Shape and emphasis follow the same idea as color: one form per meaning.

- **State = pill** (`.status` + `fnx-tone-*`): anything with a lifecycle,
  such as reachability, FOTA and update state, operation and token state,
  "Installed". Rendered via `{% state_badge %}` from `ui/states.py`, so
  the endpoint header, the list and the firmware tab show the same pill.
- **Tag = rounded rectangle** (`.badge`): metadata on a value, not a state:
  `newest`, roles (`fnx-chip`), "unlisted" HW, "Deleted" image. "Soon"
  (dashed) marks placeholders only.
- **Buttons**: `btn-primary` for the one main action of a view (Start
  update…, Upload image…, Create …). Everything else uses the neutral
  `btn`, also disruptive actions (Reboot, Cancel update, Execute). Only the
  confirm button in the dialog of a destructive action is `btn-danger`.
- **Card headers**: title, optional one-line subtitle, actions on the
  right as `btn-sm`, so headers of cards in one row stay level.
- **Timestamps**: one "As of" per page for data from one snapshot. A card
  shows its own time only if it refreshes on its own.
- **Placeholders**: a planned Overview widget is size S with title, "Soon"
  and one line of text; no empty-state block.
- **Numbers**: quantities with a unit use locale digit grouping
  (`10,116 h`, `3,923 readings`); unitless identifiers and codes (Cell ID,
  error codes) stay raw. A space separates number and unit (`57 %`). Coded
  LwM2M values show code and label (`U UDP`, `1 Success`).

## Contrast

- Text: at least 4.5:1 against its surface (WCAG AA), including status labels
  and chart legends.
- UI components and meaningful graphics (icons, focus rings, borders of
  inputs, chart marks): at least 3:1.
- Check new tokens on `--fnx-surface-card` and `--fnx-surface-page` in both
  themes. Status pills draw a 10 % tint of the status color behind the label;
  a stronger tint breaks the values in the status table.
- Chart series that fall below 3:1 by design (older versions on the
  sequential scale) need a text legend with values next to the chart and 2 px
  gaps between segments.

## Charts

The accent is never a chart or data color, also not to highlight one
series. For example, "orange for the main firmware version" is rejected; the
newest or target version gets `--fnx-chart-seq-1`.

**Single quantity** (readings per day) uses `--fnx-chart-seq-1`, the
same hue as the newest firmware version, so all data cards share one data
color. A partial period (today) uses the same color at lower opacity.

**Status charts** (reachability, update state) use `--fnx-status-*-ui` in the
order online, sleeping, offline, never registered.

**Ordinal data** (firmware versions by recency) uses the sequential scale:

- `--fnx-chart-seq-1` for the newest or target version, `-seq-2` to
  `-seq-5` for older versions, getting greyer. The steps are about 10 %
  lightness apart in both themes. Sort by semver, a pre-release below its
  release.
- Each bucket also gets a list row with its label, count and percent, so
  the label carries the meaning and the color is secondary.
- Show at most 4 versions; put the rest into "Other" (on `-seq-5`) only if
  at least 2 versions are left, else show the last version itself.
- "Not reported" uses `--fnx-chart-hatch` (grey hatch on
  `--fnx-chart-unknown`) and is always last.

**Categorical data** (HW variants, sites) has no palette yet; the first
categorical chart adds `--fnx-chart-cat-*` tokens, tuned on real data. The
palette must exclude the accent hue and the status hues, stay low in chroma
next to the warm neutrals, alternate lightness for color-blind users, and
pass 3:1 on the card in both themes.

- Assign colors by a stable key (for example a hash of the HW variant name
  modulo the palette size, or a stored index), never by rank, so a category keeps its color
  across views and sites.
- Unknown and "Other" use `--fnx-chart-unknown` and are always last. Group
  into "Other" only if at least 2 categories are left over.
- Always show a legend with labels and counts; color is never the only key.

A canvas chart reads the tokens through `getComputedStyle`; hatching needs a
canvas pattern built from `--fnx-chart-unknown`.

## Neutral surfaces

| Token | Light | Dark | Use |
|---|---|---|---|
| `--fnx-surface-sidebar` | 95 % | 17 % | sidebar |
| `--fnx-surface-page` | 97.6 % | 20.5 % | page background |
| `--fnx-surface-card` (= `-topbar`) | 100 % | 24.5 % | cards, topbar, dropdowns, active nav pill (light) |
| `--fnx-surface-muted` | 96.4 % | 30 % | table header, hover, tile progress track |
| `--fnx-border` | 91.5 % | 35 % | borders, dividers |
| `--fnx-text-muted` | 50 % | 75 % | secondary text, LwM2M paths, inactive steps |

Values are oklch lightness. `--fnx-n-h` and `--fnx-n-c` tint the light
neutrals, `--fnx-nd-h` and `--fnx-nd-c` the dark ones (customer palette).
Light neutrals are faintly warm (hue 75, chroma 0.004) and cards stay
white; body text is 26 % (15.5:1 on the card). Dark neutrals are slightly
warm (hue 75, chroma 0.006; body text 0.012) and lifted from near-black,
for softer contrast: body text 12.4:1 on the card.

## Dark mode

- Semantics stay the same; the tokens adapt through `light-dark()`.
- Active and selected states use a neutral surface (`--fnx-surface-muted`
  or white at 7 %, `--fnx-sidebar-active-bg`, `--fnx-selected-bg`) plus an
  accent indicator: the left bar and icon in the sidebar, the accent ring
  around a pressed tile, the checked box in a table row. No accent-tinted full
  fills.

## Customer branding

- A palette may override `--fnx-accent*`, `--fnx-n-h`, `--fnx-n-c`,
  surfaces, radius and font.
- A palette must not override `--fnx-status-*` or `--fnx-chart-*`. A
  customer accent must not be close to a status hue (check: hue distance of
  at least 30° in oklch to every status hue) and must meet the contrast rules
  above with its `-fg` and `-text` variants and the focus ring.
