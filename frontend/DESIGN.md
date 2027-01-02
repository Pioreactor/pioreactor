# Pioreactor Frontend Design Guidelines

This is the canonical visual and interaction design reference for the Pioreactor
frontend. It applies to route pages and shared components under `frontend/src/`.

The existing UI is evidence for these rules, but it is not automatically the
authority. Where the frontend currently uses several patterns for the same
thing, this document chooses one pattern and records the drift under
[Known inconsistencies](#known-inconsistencies).

## Rule language

- **Must** means new work should follow the rule.
- **Should** means follow the rule unless the feature has a concrete reason not
  to.
- **May** means the pattern is optional and context dependent.

## Design intent

The Pioreactor UI is an operational interface. It should feel calm, legible,
and predictable while still fitting useful information on screen.

1. The same meaning must use the same visual treatment.
2. Controls must look different from labels.
3. Interactive rows must look and behave differently from scan-only rows.
4. Status must never be communicated by color alone.
5. User actions must produce immediate visible feedback.
6. Dense information is acceptable; ambiguous information is not.

## Foundations

### Color

The MUI theme lives in `src/theme/index.js`. Shared non-MUI surface, navigation,
and status colours live in `src/theme/colors.js`; use `uiColors` rather than
repeating those literals. Data-series and illustration colours remain separate.

Use theme tokens where they exist. The values below define the intended visual
result and should be moved into the theme as repeated patterns are consolidated.

| Purpose | Value | Usage |
| --- | --- | --- |
| Page background | `#F6F6F7` | App canvas behind cards and content |
| Surface | `#FFFFFF` | Cards, table heads, controls |
| Zebra row | `#F7F7F7` | Odd rows in non-clickable tables and lists |
| Primary | `#5331CA` | Primary actions, links, focus, active navigation |
| Primary tint | `#5331CA14` | Selected navigation and low-emphasis selection |
| Destructive | `#DF1A0C` | Delete, stop, remove, and destructive text/actions |
| Primary text | `rgba(0, 0, 0, 0.87)` | Main text |
| Secondary text | `rgba(0, 0, 0, 0.60)` | Supporting metadata |
| Disabled text | `rgba(0, 0, 0, 0.38)` | Disabled state |
| Ready | `#176114` | Ready/on/active state, with text or an icon |
| Ready background | `#DDFFDC` | Ready/on status surface |
| Disconnected | `#585858` | Off/disconnected state |
| Lost | `#DE3618` | Lost/unreachable state |
| Inactive | `#99999B` | Inactive state |
| Error log fill | `#FF8F7B` | Error log rows or cells |
| Warning log fill | `#FFEFA4` | Warning log rows or cells |
| Notice log fill | `#ADDCAF` | Notice log rows or cells |
| Change highlight | `#B8E3FF` | New values in an unsaved-changes summary |

Do not introduce another near-white table color. The two table row colors are
exactly:

```text
Odd row:  #F7F7F7
Even row: #FFFFFF
```

### Appearance

The header's Appearance menu offers Light, Dark, and System. Light remains the
initial default; the browser remembers an explicit choice. System follows the
operating system, including changes while the UI is open. Changing appearance
must preserve page state and unsaved input.

MUI colour schemes own the palette and emit CSS variables. `uiColors` exposes
those variables for ordinary styles, SVGs, and module-level status definitions.
Use MUI palette tokens in `sx` and `uiColors` for the shared specialised colours.
The light values above remain the reference for light mode; dark mode uses:

| Purpose | Dark value |
| --- | --- |
| Page background | `#191A21` |
| Surface | `#22232B` |
| Zebra row | `#292A34` |
| Primary | `#B9A5FF` |
| Primary text | `#F1F0F5` |
| Secondary text | `#BDBBC9` |

Keep camera images faithful to their source. Diagram surfaces, outlines, and
labels follow the active scheme; liquid and active hardware colours retain their
meaning and use contrasting labels. Chart
axes, labels, tooltips, and controls follow the active scheme; series keep their
hue with a brightness lift in dark mode. PNG and SVG exports carry the active
chart colours and background so they remain readable outside the UI. Data-series colors
should maintain at least 3:1 contrast against the chart surface. Units take palette
colours in sorted order, so the first eight entries must stay clearly distinct from
each other, including under red-green colour blindness; keep the first three fixed
and put near-duplicates at the end. Sensor-partitioned
charts also encode angles with line patterns (90° solid, 45° long dash, 135° short
dash, 180° dash-dot) or scatter shapes (circle, triangle, square, diamond).
Legends always use circular color swatches, regardless of line or scatter rendering.

### Typography

- A route page must have exactly one semantic `h1`.
- The page title uses MUI `Typography` with `variant="h5"`, `component="h1"`,
  and bold weight.
- A major section uses `variant="h6"` and `component="h2"`.
- Smaller nested headings should continue the semantic order rather than
  choosing a heading level for its default size.
- Supporting metadata uses `body2` or `subtitle2` with `text.secondary`.
- Button and navigation labels use sentence case. Do not uppercase labels.
- `Button`, `Tab`, and `ToggleButton` sentence case is owned by the MUI theme.
  Do not repeat `textTransform: "none"` in component-level styles.
- A heading contains text, not form controls. Filters and selectors belong
  below the heading or in an adjacent toolbar.

### UI copy

- UI text must never use the middle dot (U+00B7). Use commas between fields,
  parentheses for details, or a colon between a label and its value.

- Page titles, section headings, dialog titles, and warning labels use sentence
  case. Preserve capitalization only for proper names such as Pioreactor.
- Write the product term as `Self-test` at the start of a label or title and
  `self-test` within a sentence. Use `self-tests` for the plural.
- Back-navigation labels use `Back to [destination]`, such as `Back to
  calibrations` or `Back to experiment profiles`. Avoid bare `Back` and
  collection labels such as `All calibrations` for the same action.
- Use `Create new [thing]` for a record created in the application and `Add new
  [thing]` for an entity being attached to an existing collection or system.
- Action labels name their object, destination, or status. Prefer `View
  homepage`, `Calibration status`, and `Download all snapshots` over bare
  `View`, `Status`, or `Download all`.
- Table column headings use a singular noun when each row contains one entity,
  such as `Pioreactor` rather than `Pioreactors`.
- Progress labels use three ASCII periods, such as `Loading...` and
  `Saving...`. Do not mix in the Unicode ellipsis character.

### Spacing

- Use MUI theme spacing in `sx` for layout. Prefer `1`, `1.5`, `2`, `3`, and
  `4` over one-off pixel values.
- The app shell owns the outer page gutters. Route pages must not add a second
  outer left or right margin.
- Use `16px` (`2` theme units) between major page regions.
- Use `8px` (`1` theme unit) between a title row and its divider.
- Fixed pixel values are acceptable when they describe a physical visual
  detail, such as a 1px border or a compact icon size.

## Page structure

The normal page order is:

1. Page header
2. Divider
3. Optional page-level explanation, status, or filters
4. Primary content
5. Optional documentation link or secondary help

Do not put the page title inside a `Card`. Cards contain page content; they do
not replace the page header.

### Page headers

There are three approved page header variants.

Use `src/components/PageHeader.jsx` for the title/action row and divider.
It owns the bold `h5`/`h1`, a 44px minimum row height, an 8px gap before the
divider, and 16px after it. The common row height aligns title-only pages with
pages that have buttons. Rows grow when titles or actions wrap.

Pass `title` and optional `actions` for ordinary pages. Pass `navigation`
instead of `title` for a detail toolbar, with the record `h1` below it. When a
parent Stack or Grid already supplies the 16px region gap, use `sx={{ mb: 0 }}`
to avoid doubling it. Sentence-style headers remain separate and omit the divider.

#### 1. Title and actions

Use this for collection, administration, and operational pages with actions.
Examples include Inventory, Pioreactors, Updates, and Export data.

```jsx
<PageHeader title="Inventory" actions={actions} />
```

Rules:

- The title is on the left and actions are on the right.
- Actions may wrap below the title on narrow screens.
- The header always ends with a horizontal divider.
- Use a vertical divider only to separate meaningfully different action
  groups, such as normal actions from destructive or overflow actions.
- Keep the primary page action closest to the title-side of the action group.

#### 2. Title only

Use this when a page has no page-level actions.

```jsx
<PageHeader title="Protocols" />
```

Do not omit the divider merely because the action group is empty.

#### 3. Detail page

Use this for a single calibration, estimator, Pioreactor, profile, or other
named record.

```jsx
<PageHeader
  navigation={(
    <Button component={Link} to="/calibrations">
      <ArrowBackIcon fontSize="small" sx={textIcon} /> Back to calibrations
    </Button>
  )}
  actions={actions}
/>
<Box sx={{ mb: 2 }}>
  <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
    <Typography variant="h5" component="h1" sx={{ fontWeight: "bold" }}>
      Calibration: media-pump-1
    </Typography>
    {status}
  </Box>
  <Typography variant="subtitle2" color="text.secondary">
    {parentMetadata}
  </Typography>
</Box>
```

Rules:

- A back link is navigation. It must not be the page's `h1`.
- Back-navigation Buttons render `ArrowBackIcon` inline before the label using
  the text-button icon treatment described under [Buttons and actions](#buttons-and-actions).
- The back link and page actions share a toolbar above the divider.
- The divider sits directly beneath that toolbar so its position does not
  change with the record title, status, or parent metadata.
- The record name is the `h1`.
- A short status chip may sit beside the title.
- The record title, status, and parent metadata appear below the divider.
- Breadcrumbs or parent metadata use links and text, not Chips.

### Header filters

Filters, target selectors, search, and sorting controls belong in one of these
locations:

- A filter toolbar immediately below the page header. This is the default.
- A section toolbar immediately above the content they affect.
- A sentence-style header, only for a single scope selector that completes a
  readable heading.

#### Filter toolbars

Use `src/components/FilterToolbar.jsx` for page-level filters and selectors
below the page header. Experiments, Export data, Experiment logs, and System
logs are reference implementations.

- The toolbar sits on the page canvas, not inside a `Card`, so the content
  below remains the only Card.
- Controls are small, outlined, and labelled. The toolbar gives outlined
  inputs and toggle groups the surface fill so they read as controls on the
  canvas.
- Text fields and selects use a fixed width, normally `320px` for a primary
  field such as a search or an experiment selector, with `maxWidth: "100%"`.
  Do not stretch a field to fill the row.
- Log level options keep their level glyphs: `− Only important`,
  `= Standard`, and `≡ Detailed`.
- A filter that changes which rows the content shows, such as `Include other
  experiments`, belongs in the toolbar as a labelled checkbox, not in a footer
  beneath the content.
- Controls sit 16px apart, wrap on narrow screens, and leave 16px before the
  content.

#### Sentence-style headers

Use a sentence-style header only when a single inline control completes a
readable operational heading. Plugins is the reference implementation: its
`Select` completes the Pioreactor scope described by the surrounding text.
Use a filter toolbar when a page has more than one filter.

Sentence-style headers must:

- read naturally with the current selections
- keep the page's purpose recognizable as selections change
- use compact standard-variant controls sized to match the heading
- give each control an accessible name
- wrap without overflowing on narrow screens
- omit the header divider

Use a filter toolbar when a filter does not form part of a readable heading.

## Entity labels and Chips

Use a small MUI `Chip` when a named domain entity appears in page content. The
icon makes the entity type recognizable and the Chip separates an identifier
from surrounding prose.

| Entity | Icon |
| --- | --- |
| Pioreactor | `PioreactorIcon` |
| All/multiple Pioreactors | `PioreactorsIcon` |
| Experiment | `PlayCircleOutlinedIcon` |
| Experiment collection | `ExperimentsIcon` |
| Calibration | `CalibrationIcon` |
| Estimator | `EstimatorIcon` |
| Plugin | `PluginIcon` |
| Plugin collection | `PluginsIcon` |
| Experiment profile | `ExperimentProfileIcon` |

Standard Pioreactor label:

```jsx
<Chip
  size="small"
  icon={<PioreactorIcon />}
  label={pioreactorUnit}
  data-pioreactor-unit={pioreactorUnit}
/>
```

When the entity navigates somewhere, the Chip itself should be the link:

```jsx
<Chip
  size="small"
  icon={<PioreactorIcon />}
  label={pioreactorUnit}
  clickable
  component={Link}
  to={`/pioreactors/${pioreactorUnit}`}
  data-pioreactor-unit={pioreactorUnit}
/>
```

Rules:

- Use `size="small"` for inline entity labels.
- Add `clickable` only when the Chip performs an action or navigation.
- Do not make a decorative Chip focusable.
- Keep labels selectable in copy-heavy tables such as logs.
- Use the singular `PioreactorIcon` for one unit and `PioreactorsIcon` for an
  aggregate target.
- When a raw entity icon and label appear together, the icon precedes the
  label. This applies to aggregate labels such as `PioreactorsIcon` followed by
  `All assigned Pioreactors`.
- Do not use a Chip for arbitrary prose.
- Tags use small `variant="outlined"` Chips and do not need entity icons.
- Use `src/components/PluginChip.jsx` for plugin attribution, such as
  `Installed by` or `Provided by` labels. The Chip links to the Plugins page
  for `unit` when a Pioreactor is in context, and for the leader otherwise.
- Log messages mark entity names with backticks, such as ``Saved calibration
  `od-cal-1` ``. `LogMessage` renders these as compact inline Chips: Pioreactors
  are recognized from the cluster's units or a preceding `Pioreactor`, `worker`,
  or `unit`; experiments, calibrations, estimators, and plugins from the
  preceding word `experiment`, `calibration`, `estimator`, or `plugin`, and
  experiments also by the row's experiment. Plugin Chips link to the Plugins
  page for the row's Pioreactor. Other backticked text renders as inline code.
  Calibration Chips link to the calibration page when the message supplies an
  built-in device key immediately before `calibration` (e.g. ``Saved media_pump
  calibration `pump-1` ``) and the row supplies a Pioreactor unit. Messages
  without a device and plugin device keys remain calibration labels.
  Copying a log row copies the raw message.

Exceptions:

- **Selects and dropdown options:** use plain text. An aggregate option may use
  `PioreactorsIcon` plus text, but not a Chip.
- **Page, card, and dialog titles:** use Typography. A raw icon may precede the
  title when it adds context, but do not put the title in a Chip.
- **Breadcrumbs:** use linked text so the hierarchy stays visually quiet.
- **Buttons:** render label icons inline using the text-button icon treatment;
  do not put a Chip inside a button.

### Status Chips

Use a status Chip for compact state such as Active, Ready, or Lost.

- Pair color with visible text and, where available, a state icon.
- Status Chips are not clickable unless changing the state is their explicit
  action.
- A transparent background is acceptable for a low-emphasis positive status,
  such as the current Active treatment.
- Do not use color alone for ready/lost/error distinctions.

## Tables and data lists

Choose the row treatment based on interaction, not on the page.

### Non-clickable tables

Tables whose rows are primarily scanned, selected as text, or contain separate
links/actions must be zebra striped.

Examples:

- Experiments table
- Paginated event and system log tables
- Passive inventory or summary tables

```jsx
const ZebraTableRow = styled(TableRow)(() => ({
  "&:nth-of-type(odd)": {
    backgroundColor: "#F7F7F7",
  },
  "&:nth-of-type(even)": {
    backgroundColor: "#FFFFFF",
  },
}));
```

Rules:

- Odd rows are `#F7F7F7`.
- Even rows are `#FFFFFF`.
- The table head is `#FFFFFF`; it is not part of the zebra sequence.
- Links and action buttons inside the row remain independently interactive.
- A row with a link in one cell is still a non-clickable row unless clicking
  the row background also navigates.

### Clickable-row tables

Do not zebra stripe a table when clicking anywhere on a row opens that row.
Use a white base with an explicit hover and keyboard-focus treatment.

Examples:

- Calibrations table
- Estimators table

```jsx
<TableRow
  hover
  tabIndex={0}
  sx={{
    cursor: "pointer",
    backgroundColor: "#FFFFFF",
    "&:hover": { backgroundColor: "#F7F7F7" },
    "&:focus-visible": {
      outline: "2px solid",
      outlineColor: "primary.main",
      outlineOffset: "-2px",
    },
  }}
  onClick={openRow}
  onKeyDown={(event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openRow();
    }
  }}
>
```

Rules:

- A clickable row must have `cursor: pointer`.
- Use `NavigableTableRow` from `src/components/TableRows.jsx` for shared
  row navigation, keyboard activation, hover, and focus styling. Put a real
  link in the identifying cell; nested controls keep their own interaction.
- Hover uses `#F7F7F7`.
- Keyboard focus must be visible.
- Enter and Space must activate the same navigation as click.
- Prefer a real link in the primary identifying cell even when the full row is
  clickable, so browser link behavior remains available.
- Nested controls must stop row navigation and remain keyboard accessible.
- Do not rely on hover alone; touch and keyboard users must receive equivalent
  behavior.

### Table structure

- Use semantic MUI table components: `TableContainer`, `Table`, `TableHead`,
  `TableBody`, `TableRow`, and `TableCell`.
- Use `size="small"` for operational data tables.
- Use a `TableContainer` with horizontal overflow so narrow viewports do not
  break the page.
- Use `stickyHeader` for tables that scroll vertically within a bounded area.
- Keep header labels short and use `UnderlineSpan` or a tooltip only when a
  term needs explanation.
- Align prose and identifiers left. Align numeric values right. Keep one
  alignment convention per column.
- Calibration protocol tables and recorded-data tables use up to three decimal
  places by default (including voltage, OD, duration, and volume), one for RPM,
  and two for duty-cycle percentages. Omit trailing zeroes so counts stay whole
  numbers. Show nonzero values smaller than the displayed decimal resolution
  in scientific notation with three significant digits.
  Editable cells show full precision while focused and compact values otherwise.
  Format only the display; retain full precision in input state, submitted and
  saved measurements, calculations, and downloads.
- Compact data rows normally use about `6px` vertical cell padding. Rows with
  descriptions may use about `10px`.
- Empty, loading, and error states occupy the table region; they must not cause
  the surrounding controls to jump unpredictably.
- A page whose primary content is one long scrolling table, such as the logs
  pages, wraps its content in `src/components/ViewportPage.jsx`. The table
  Card takes the remaining height and scrolls inside itself, so the page has
  no scrollbar of its own.

### Log severity

Severity fill overrides zebra fill:

1. Error: `#FF8F7B`
2. Warning: `#FFEFA4`
3. Notice: `#ADDCAF`
4. Other levels: inherit the zebra row background

Default log cells must use `backgroundColor: "inherit"` or no cell background.
Setting every normal cell to white hides the zebra pattern.

## Cards and sections

- Use a `Card` to group one conceptual region, such as a chart, editor,
  Pioreactor summary, or form.
- Cards use the default white MUI surface and default shape unless the feature
  has a specific visual reason to differ.
- The page header remains outside Cards.
- A Card title uses `h2` semantics, normally with `variant="h6"`.
- Use `CardActions` for actions that belong to the entire Card.
- Avoid stacking Cards solely to create padding. Use `Box`, `Stack`, or `Grid`
  for layout.
- Avoid custom shadows and corner radii for ordinary Cards.

## Buttons and actions

### Icon style

- Prefer outlined MUI variants for object icons and secondary controls, including
  cameras, settings, delete, files, cloud downloads, and save actions.
- Use `CameraAltOutlined` for camera navigation, capture actions, and manual
  snapshot metadata.
- Unknown or untested status uses `IndeterminateCheckBoxOutlined` so it does not
  visually outweigh successful or error states.
- Simple filled action glyphs such as Play, Edit, Download, and Upload are
  appropriate. Keep the filled `Cancel` icon for Stop actions and the filled
  `CheckCircle` for update-file selection confirmation.

### Text-button icons

Use `ControlIcon` for the Control and Control all Pioreactors actions that open
the activity controls.

Icons that are part of a text button label must be rendered inline immediately
before the label. Use the small icon size, vertically center the icon against
the text, and leave `3px` of horizontal space around it:

```jsx
import { textIcon } from "./theme"; // { verticalAlign: "middle", margin: "0px 3px" }

<Button variant="text" onClick={openSearch}>
  <SearchIcon fontSize="small" sx={textIcon} /> Search jobs and automations
</Button>
```

Import the shared `textIcon` style from `src/theme`; do not redefine it
locally. Do not use MUI's `startIcon` for this pattern.

Contained primary page actions may use MUI's `endIcon` for a conventional
commit or launch icon, such as Save, Export, Upload, Update, or Run. This
exception does not apply to text-button navigation or secondary toolbar
actions, whose icons remain inline before the label.

### Hierarchy

- **Contained primary:** the main commit action, such as Save, Start, Export,
  Upload, or Update.
- **Text primary:** navigation, secondary actions, and toolbar actions.
- **Secondary red:** destructive or interrupting actions, such as Delete,
  Remove, Stop, Clear, or Unassign.
- **IconButton:** compact universal actions only. It must have an `aria-label`
  and usually a tooltip.
- **Overflow menu:** a `MoreVert` (⋮) `IconButton` with `color="primary"` and
  `size="small"`, labelled `More actions for <name>`. It opens a `Menu` of
  plain-text `MenuItem`s; put destructive items last, after a `Divider`, with
  `sx={{ color: "secondary.main" }}`. Use it when a toolbar or table row has
  more secondary actions than fit.

### Time terminology

- Use **Local time** for a date and time entered or displayed in the browser's
  local time zone, including editable device-clock settings.
- Use **Clock time (local)** for a device's displayed clock value.
- Reserve **Timestamp** for a recorded event time or a chart mode that displays
  absolute times.
- Use two words and sentence case for `Local time`; avoid `localtime`.

Rules:

- Use sentence case.
- Use an icon plus a text label for unfamiliar or consequential actions.
- Omit an action when its destination or capability does not exist, such as a
  plugin without a homepage. Use a disabled action for a real action that is
  temporarily unavailable or waiting on a prerequisite.
- In setup and discovery flows, prefer a labeled action such as `Refresh` over
  an icon-only action with a tooltip.
- Disable an async action immediately after activation and show progress in or
  beside the control.
- A pending spinner replaces the action's normal icon and occupies the same
  side of the label. Do not show a Play, Save, Delete, or other stale action
  icon alongside a spinner after the action has started.
- If a disabled action's reason is not obvious, explain the unmet condition.
- Confirm destructive actions using the shared confirmation flow.
- Do not use color as the only indication that an action is destructive.

## Forms and filters

- Use `FormLabel` or a `TextField` label. Do not depend on placeholder text as
  the only label.
- Mark required fields before submission.
- Use small controls for filter toolbars and normal controls for primary forms.
- Page-level filters should update the affected region without moving the page
  title or action group.
- Meaningful filters, sorting, and pagination should be represented in the URL
  when users may need to bookmark, refresh, or share the view.
- Do not use Chips as `Select` values or `MenuItem` contents.
- Preserve user input after validation or server errors.

### Unsaved changes

Editors whose changes are committed with an explicit Save, such as the
configuration editor, may show what will change before it is saved.

- While there are edits, an `Unsaved changes` panel beside the editor lists
  only what changed; it is absent otherwise, so a read-only visit sees just the
  editor. New values use
  `uiColors.changeHighlight` behind the text; replaced and removed values are
  struck through in secondary text. Use `<ins>` and `<del>` with hidden
  `Added:` and `Removed:` labels so the change is not carried by colour alone.

## Dialogs

- Every dialog must have a visible close control in the top-right corner. Use
  `src/components/DialogCloseButton.jsx` inside the `DialogTitle`; it owns the
  `CloseIcon`, the `Close` accessible name, the default size, the position, and
  the `text.secondary` colour. Pass `onClick`, and `disabled` while an active
  operation blocks closing.
- Standard MUI Escape and backdrop dismissal should remain enabled unless the
  flow deliberately requires an explicit decision or an active operation must
  be aborted safely.
- A mandatory flow may disable implicit Escape and backdrop dismissal while
  retaining an explicit Close action when leaving the flow is supported.
- During an active operation that can only end through Abort, keep title and
  footer close controls visible but disabled, and leave the Abort action
  available.
- A destructive confirmation may restrict backdrop dismissal, but must still
  present explicit Cancel and Confirm actions.
- The dialog title is Typography, not a Chip.
- Optional Pioreactor context may appear as a small icon and secondary text
  above the dialog title.
- Dialog actions place Cancel before the primary action. Cancel uses
  `color="secondary"`; the primary commit uses the contained primary
  treatment.
- Calls to the shared confirmation flow that set `confirmationButtonProps`
  must include `{ color: "primary", variant: "contained" }`.
- Calls to the shared confirmation flow that set `cancellationButtonProps`
  must include `{ color: "secondary" }`.
- Long-running work must show immediate progress and prevent duplicate
  submission.
- Protocol dialogs disable all form fields, selectors, editable table cells,
  and inclusion checkboxes as soon as an operation starts. Keep Abort available;
  restore the entered values and controls if the operation fails.

## Feedback and state

- Report server errors that affect the current region with:

  ```jsx
  <Alert severity="error">{msg}</Alert>
  ```

- Use field `error` and `helperText` for validation errors that belong to one
  input.
- Use `frontend/src/components/RequirementsAlert.jsx` when the user must
  complete setup before using a feature, such as creating a calibration or
  completing a self-test.
- Error copy should say what failed and what the user can do next.
- Use the shared Snackbar wrapper for transient success or local action
  feedback. Snackbars must use the bottom-right position.
- `SnackbarProvider` in `App.jsx` owns the position. Callers should not repeat
  `anchorOrigin` or override it for live log notifications.
- A Pioreactor card may flash a subtle, brief primary-color halo around a pill
  when a live update changes the pill's visible value: state changes flash
  the activity status pill, and displayed setting changes flash that setting's
  value pill. Initial hydration, repeated values, and telemetry without a
  visible activity remain quiet; reduced-motion mode shows the
  updated text without the extra flash.
- Use `CircularProgress` when an operation takes seconds.
- Use a `Backdrop` only when the user truly must not interact with the page
  until the operation completes. Backdrops should be used very rarely.
- Reserve content space for loading states to avoid layout shifts.
- Overview cards use `LoadingState` for a centred spinner in a reserved area
  while fetching data. Show `EmptyState` only after a successful empty response,
  and an error `Alert` when fetching fails.
- Empty states should explain what is empty and, when useful, provide the next
  action.
- Use `src/components/EmptyState.jsx` for an empty page region, card, or
  table body: centred secondary `body2` text in a short reserved area. Put a
  next-action link inside the message. Inside a table, render it in a full-width
  cell. Do not use an info `Alert` for emptiness; Alerts report errors,
  warnings, and unmet requirements.
- A page whose primary content is empty may show an illustration above the same
  secondary `body2` text, as the logs pages do.

## Responsive and accessible behavior

- Page headers and action groups must wrap instead of overflowing.
- Tables must scroll horizontally inside their container, not widen the whole
  page.
- The permanent side navigation (230px) is visible from `md` (900px) up, so a
  `md` column split leaves each column about 300px narrower than the viewport
  suggests. Side-by-side page columns, such as the 7/5 chart and side-panel
  split, use `lg` (1200px). Below `lg` they stack, and controls that act on the
  stacked content move above it.
- The `main` element has `minWidth: 0`. Never let one wide child, such as a
  table or a `<pre>`, set the page width; give that child its own scroll
  container.
- Standalone touch controls should provide at least a 44px hit area.
- Dense table links and Chips may be visually compact, but must have clear
  spacing, visible keyboard focus, and must not be the only tiny target for a
  critical workflow.
- Do not remove focus indicators.
- The app theme enables MUI's `focusVisible` indicator with the default
  primary-color outline. Use this shared treatment for supported MUI controls.
- Anything available on hover must also be available through focus or tap.
- Do not use color as the sole carrier of state.
- Do not make an entire row clickable without keyboard activation and visible
  focus.
- Keep document heading order valid for screen-reader navigation.

## Implementation rules

- Prefer existing MUI components and `sx`.
- Use theme palette values for new work rather than new hex literals.
- When a visual rule repeats across pages, centralize it in the theme or a
  focused shared component.
- A shared component should encode a settled rule, not hide unresolved design
  differences.
- `PageHeader` owns standard page headers. `FilterToolbar` owns page-level
  filter rows. `ViewportPage` owns window-height pages. `DialogCloseButton` owns dialog
  close controls. `EmptyState` owns empty-region messages. `TableRows.jsx` owns zebra and
  navigable rows; `LogTableCells.jsx` owns log-cell spacing and severity fills.
  Log Source cells stay on one line; only Message cells break long tokens.
  Use zebra rows for log entries, leaving time-gap separators as plain rows.
- Do not inspect or edit `core/pioreactor/web/static/`; it is generated output.

## Reference implementations

These are useful current examples, even where surrounding code may still have
unrelated drift:

| Pattern | Reference |
| --- | --- |
| Zebra data table | `frontend/src/Experiments.jsx` |
| Zebra paginated logs | `frontend/src/components/PaginatedLogsTable.jsx` |
| Clickable rows | `frontend/src/Calibrations.jsx`, `frontend/src/Estimators.jsx` |
| Pioreactor entity Chip | `frontend/src/components/PaginatedLogsTable.jsx` |
| Detail metadata Chips | `frontend/src/SingleCalibrationPage.jsx`, `frontend/src/SingleEstimatorPage.jsx` |
| Title and actions header | `frontend/src/Inventory.jsx`, `frontend/src/Pioreactors.jsx` |
| Filter toolbar | `frontend/src/Experiments.jsx`, `frontend/src/ExportData.jsx`, `frontend/src/Logs.jsx`, `frontend/src/SystemLogs.jsx` |
| Sentence-style header | `frontend/src/Plugins.jsx` |
| Status colors | `frontend/src/utils/color.js` |
| App palette and canvas | `frontend/src/theme/index.js` |

## Known inconsistencies

These are design debt, not alternate approved patterns.

| Area | Intended rule | Current inconsistency |
| --- | --- | --- |
| Pioreactor labels | Pioreactor references in content use a small icon Chip | `MissingWorkerModelModal.jsx` and some operational lists use raw icon-plus-text labels outside title or Select contexts. |
| Heading construction | Typography owns its weight and semantics | Some section headings still use nested bold `Box` elements. |
| Spacing tokens | Layout uses theme spacing | Several editors and controls use one-off pixel margins and widths for ordinary layout. |

### Recommended cleanup order

1. Continue normalizing section heading levels.
2. Normalize Pioreactor entity labels outside titles, breadcrumbs, and Selects.
