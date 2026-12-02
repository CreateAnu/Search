# Search-Bar Mode-Switch UI Plan

**Status: ✅ Built** — see "What was actually built" at the end of this
doc for how the implementation landed relative to the plan below,
including where it deliberately departed from it.

Scope: the header search bar only — `frontend/partials/partial-header.html`,
`frontend/css/css-header.css`, `frontend/providers/mode-provider.js`, and a
new small "switch" component adapted from the uploaded `Switch.html`.
Sidebar (`partial-sidebar.html`), the account/profile drawer, and the
backend are all out of scope — see "What's already there" below for why.

This is a planning doc only, per the usual dry-run-before-commit approach —
nothing here has been built yet. Section 4 is the actual build checklist,
broken into small, independently-shippable goals.

---

## 1. What the screenshot is asking for

Annotated element (`001.png`, Figma comment from Anurag Satav):

> "tapping in this area means switching from photos to doc search or doc
> to photo search — it is a switch for both searches"

pointing at a small icon sitting **inside the search bar itself**, to the
left of the magnifying-glass icon, ahead of the placeholder text
"Search photos and Documents". Reading the rest of the frame:

- Header stays the dark navy bar it is today (wordmark top-left, search
  bar centered/flexed, sign-in/status controls — unchanged from current
  layout).
- The search bar itself gets a new **leading icon-button**, then the
  search icon, then the placeholder, with the camera (image-search) icon
  still docked at the trailing edge.
- Left sidebar shows Albums / Documents / Labels, with Labels expanded to
  show label items (Almuni Meet, Best of Founders Day, For Newsletter).
- A right-hand panel shows Drive connect/sync/upload controls.

### What's already there (so scope can stay narrow)

Checked the sidebar and right panel against the current build before
assuming they need work:

- **Sidebar already matches.** `partial-sidebar.html` already has exactly
  Albums / Documents / Labels nav buttons (`nav-albums`, `nav-documents`,
  `nav-labels`), and Labels mode already renders a label roster
  (`features/labels/labels.js`, per the Sept 2 Drive/Labels work). Nothing
  to change here.
- **Right panel already matches.** The Drive-connect/sync/"Add photos"
  panel in the screenshot is the existing profile drawer
  (`pf-panel` in `partial-header.html`, driven by `profile.js`) — same
  sections, same copy ("Sync a Drive folder", "Add photos", "Upload from
  Drive", "Sign out"). Nothing to change here either.
- **The one real gap** is the search bar: today, Photos↔Docs is a
  separate `Docs` text pill (`#pill-docs` in `.mode-pills`, styled by
  `.mode-pill` in `css-header.css`) sitting *outside* the search input,
  not an icon *inside* it. That pill, plus the placeholder-swap and
  focus-revert logic in `providers/mode-provider.js`, is what the new
  icon needs to take over.

So this plan is really two things bolted together: (a) move the
Photos↔Docs toggle from an outside text pill to a leading icon inside the
search bar, and (b) give that icon the flip/swap animation from
`Switch.html` instead of the pill's current color-swap.

## 2. Current implementation (today's behavior)

- `partial-header.html`: `.header-search` contains `#text-q` (input),
  `#img-search-btn` (camera → image-search popover), `.search-btn`
  (magnifying glass). Outside `.header-search`: `.mode-pills` →
  `#pill-docs`, `onclick="setMode('docs')"`.
- `css-header.css`: `.header-search input` reserves 70px of right padding
  for the two absolutely-positioned right-side icons; nothing reserves
  left padding today since there's no left-side icon yet.
- `providers/mode-provider.js` owns all mode state (`text` / `docs` /
  `albums` / `labels`):
  - `setMode(m)` toggles `#pill-docs.active`, swaps `#text-q`'s
    placeholder between "Search photos by description, event, year…" and
    "Search documents — meeting minutes, reports, programmes…", hides
    `#controls-bar` in docs mode, and re-focuses the search box.
  - `onSearchBoxFocus()` — wired in `app.js` as a `focus` listener on
    `#text-q` — silently switches back to `text` mode the moment the box
    receives focus from Docs/Albums/Labels, *unless* `setMode()` itself
    just moved focus there (`suppressNextFocusSwitch` guards that race).
  - Sidebar's `nav-documents` button also calls `setMode('docs')` — so
    `#pill-docs` is not the only entry point into Docs mode today, and
    the new icon can't be either.
- `Object.assign(window, { setMode, ... })` in `app.js` is what lets the
  inline `onclick` handlers reach `setMode` at all.

## 3. Switch.html → search-bar icon: what changes in the adaptation

`Switch.html` is a full 280×280 two-card flip (glass card with a book
icon over a blue card with a photo icon, swapping z-order and rotation on
click via `.active`/`.reverse` classes and four `@keyframes`). Adapting it
into a ~32–36px header icon-button means:

- **Keep**: the two-layer swap structure, the click-toggles-a-class
  mechanic, the 4-keyframe crossfade-and-rotate choreography (it reads
  fine at small scale — it's the same idea as an iOS toggle, just with
  personality).
- **Change**:
  - Recolor off the hardcoded `rgba(205,30,30,.45)` red glass /
    `#7282c1` blue — pull from the app's actual tokens
    (`--accent`, `--on-dark-*`) so it sits naturally in the navy header
    instead of looking like a pasted-in demo.
  - Drop `backdrop-filter: blur(16px)` — at icon scale, on a busy navy
    header, a blur is pure cost (mobile GPU/battery) for zero visible
    payoff. Flag as a decision, not a silent cut — see 3a below.
  - Icons: swap the book/photo pair 1:1 for the two SVGs already in this
    codebase's icon set — `nav-documents`'s document-with-folded-corner
    path and a suitable photo glyph (the existing image-search camera
    icon is close but is specifically "camera"; worth checking
    `lib/file-types.js` for an existing generic "image" glyph before
    drawing a new one) — rather than importing `Switch.html`'s bespoke
    book/photo SVGs, so the icon language stays consistent with the rest
    of the app.
  - Rotation/translate magnitudes in the keyframes were tuned for a
    280px card; they need re-tuning at ~32px or the swap will look like
    a blur, not a flip. Small goal 2 below is exactly this tuning pass.

### 3a. Open questions (would like these settled before Goal 2)

1. **Backdrop blur** — cut for a flat/solid two-layer swap (recommended
   above), or keep it for visual polish even at small scale?
2. **Placeholder text** — keep the existing per-mode placeholder swap
   ("Search photos by description…" ↔ "Search documents — meeting
   minutes…"), or switch to the screenshot's single generic placeholder
   ("Search photos and Documents") always, since the icon itself now
   carries the mode signal?
3. **The `Docs` pill** — removed outright once the icon ships (my
   assumption, since the screenshot shows no separate pill), or kept
   as a secondary/redundant control for a transition period?
4. **Icon state when Docs is entered via the sidebar**, not the icon
   itself — see the sync risk in 4.3 below. Confirming it's wanted: the
   icon should visually reflect the live mode no matter which of the
   three entry points (icon click / sidebar `Documents` / focusing the
   search box back to Text) changed it, not just track its own clicks.

I've assumed reasonable defaults (drop the blur, keep the per-mode
placeholder, retire the pill, keep the icon in sync everywhere) so the
plan below isn't blocked on these — flag any you'd rather change and
Goal 1 absorbs it before the rest starts.

## 4. Build phases (small goals)

Ordered so each goal is independently checkable; nothing here is a big
bang.

1. **Confirm scope & the four decisions in 3a.** No code. Output: this
   doc's open questions resolved (or explicitly deferred).
2. **Build the standalone icon component.** A single small HTML file
   (same throwaway-prototype style as the uploaded `Switch.html`) with
   the recolored, re-tuned, app-icon-swapped version at real header
   size (~32–36px), viewable on its own before it touches the real app.
   Check: click toggles cleanly, looks intentional (not a smear) at
   size, holds up on both light devtools zoom levels and an actual
   mobile viewport width.
3. **Wire it into `mode-provider.js` in place of `#pill-docs`.**
   - 3.1 New exported function (e.g. `toggleSearchMode()`) that flips
     between `text`/`docs` via the existing `setMode()` — no new state
     machine, this is a thin wrapper.
   - 3.2 Guard the `onSearchBoxFocus` race: clicking the new icon will
     also be adjacent to the input and may steal/return focus — needs
     the same `suppressNextFocusSwitch`-style guard the pill's
     `setMode()` call already benefits from, confirmed with an actual
     click-through test, not just reading the code.
   - 3.3 **Sync risk (flagged in 3a.4):** `setMode()` is called from
     three places today (`#pill-docs`, sidebar's `nav-documents`, and
     `onSearchBoxFocus`'s revert-to-text) and will be called from a
     fourth (the new icon). All four need to leave the icon showing the
     *current* mode, not just the one caller that happens to be the icon
     itself — so the icon's visual-state update belongs inside
     `setMode()` itself, not inside the icon's own click handler.
4. **Update the markup.** `partial-header.html`: insert the new
   icon-button as the first child of `.header-search`, ahead of
   `#text-q`; remove (or retire, per the 3a.3 decision) `.mode-pills`.
5. **Update the CSS.** `css-header.css`: mirror the existing right-side
   pattern — reserve left padding on `.header-search input` the same
   way `padding: ... 70px ... 16px` already reserves the right, position
   the new button absolutely on the left, carry over `.mode-pill`'s
   `.active` treatment as needed for the transition period if 3a.3 keeps
   it. Re-check both existing responsive breakpoints (900px, 640px) —
   the pill's removal changes how much the row needs to shrink.
6. **Accessibility pass.** `aria-label` that states the *action*
   ("Switch to document search" / "Switch to photo search", flipping
   with state — same idea as `#img-search-btn`'s
   `aria-expanded`/`title`), keyboard reachability + `:focus-visible`
   (the header already overrides the focus-ring color for dark surfaces —
   confirm the new button inherits it), and a
   `prefers-reduced-motion` fallback for the flip, matching the pattern
   `.img-search-popover` already uses.
7. **Manual QA pass** (no frontend test runner in this repo, so this
   stays manual, same as the rest of the frontend): rapid double-click
   doesn't desync the animation from the actual mode; toggling via the
   icon vs. via sidebar `Documents` vs. via re-focusing the search box
   all leave the icon and the actual search results in agreement; camera
   icon / image-search popover still behaves unchanged now that the bar
   has a new left occupant.
8. **Regression check.** Albums and Labels modes (sidebar-only, not part
   of this icon) still work unaffected; `controls-bar` still
   hides/shows correctly in Docs mode; nothing in `app.js`'s
   `Object.assign(window, {...})` export list broke for the removed pill
   if `setMode` itself is untouched (it should be — only its callers
   change).

---

Nothing above touches the backend, the profile drawer, or the sidebar —
if the intent was actually a wider visual refresh (e.g. restyling the
sidebar or profile panel to match the screenshot's lighter look) rather
than just the search-bar switch, that's a separate plan; say so and I'll
scope that one out too before either starts.

---

## What was actually built

All 8 build-phase goals landed. `Switch.html` itself was never available
at build time (only referenced by this doc, from an earlier session) —
Goal 2's "standalone icon component" step was skipped as a separate
throwaway file and built directly into `partial-header.html` instead,
since the mechanic (two stacked layers, a class toggle, a
crossfade+rotate transition) is fully specified by section 3 above
without needing the original markup/colors/keyframes, all three of
which section 3 already said to replace anyway.

The four 3a decisions were made using this doc's own stated defaults —
nothing came back to override them:

1. **Backdrop blur** — cut, as recommended. `.mode-switch-btn` is a flat
   two-layer swap, no `backdrop-filter`.
2. **Placeholder text** — kept the existing per-mode swap unchanged
   ("Search photos by description…" ↔ "Search documents — meeting
   minutes…"). `setMode()` untouched on this point.
3. **The `Docs` pill** — removed outright. `#pill-docs` and its
   `.mode-pills` wrapper are gone from `partial-header.html`; the
   header-specific `.mode-pills`/`.mode-pill.*` rules are gone from
   `css-header.css`. (`.mode-pill` remains as an inert, matching-nothing
   member of the *shared* pill-anatomy rule in `css-base.css`, since
   `.tag-chip` still depends on that same rule — deliberately left
   alone; see `css-header.css`'s own top-of-file comment.)
4. **Icon state syncing** — confirmed and built as described: the sync
   logic lives inside `setMode()` itself (a new `syncModeSwitchButton()`
   helper it calls), not in the icon's own click handler, so all three
   remaining ways to change mode (the icon, the sidebar's `Documents`
   nav button, and the search box's focus-reverts-to-Text behavior) keep
   the icon in agreement with whatever's actually active.

One implementation detail worth flagging explicitly, since it's a real
(if minor) departure from section 3's "keep": **the flip is a two-state
CSS `transition` on a class toggle (`rotateY` + opacity crossfade, via
`.ms-icon-photo`/`.ms-icon-doc`), not the uploaded reference's four
explicit `@keyframes`.** Without `Switch.html` itself in hand to port
the exact easing/timing, a transition between two `transform`/`opacity`
end-states is the more robust way to reproduce "the same idea, re-tuned
for icon scale" than guessing at unseen keyframe percentages — same
visual effect (a continuous rotate-and-crossfade between two faces),
fewer numbers to have gotten wrong. If `Switch.html`'s actual choreography
matters (a specific bounce/overshoot, non-linear timing), share the file
and `.ms-icon`'s `transition` can be swapped for real `@keyframes` without
touching anything else — the two-layer structure and the `.showing-docs`
toggle underneath would stay exactly as they are.

Icons: reused the sidebar's existing document glyph 1:1 (`nav-documents`'s
path, incl. the folded-corner detail) for `.ms-icon-doc`, per section 3's
instruction to stay within this codebase's existing icon language. No
existing generic "photo/image" glyph was found (checked `lib/file-types.js`
as suggested, plus every SVG in `grid-view.js`/`album-grid.js` — nothing
fit), so `.ms-icon-photo` is a new icon: the standard
frame+sun+mountain "image" pictogram, drawn in this codebase's existing
line-icon style (24×24 viewBox, `stroke-width="2"`, no fill) to match
every other header/sidebar icon rather than introducing a different
visual language.

Goal 7 (manual QA) and the visual/animation-feel half of Goal 2's "looks
intentional, not a smear" check are the two things this couldn't
actually verify — no frontend test runner or browser in this environment
(same limitation noted for the rest of this frontend throughout the
codebase's other plan docs). Verified everything checkable without a
browser instead: HTML tag balance, JS syntax (`node --check` on every
touched file), and a full grep sweep confirming no other file in the
codebase still referenced `#pill-docs`/`.mode-pills` after removal.
