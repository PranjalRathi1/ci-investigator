# Design: CI Failure Investigator

Direction: **the bench instrument.** The app is a piece of test equipment for a red CI run: a ruled front panel with engraved legends, readout windows for data, status lamps that mean only state, and one coloured key for the action you take. Calm and dense, built for an engineer who wants the answer and the evidence behind it. It is an Operate surface: the task leads and the tool disappears into it.

All tokens live in one place: `app/globals.css` (CSS variables, mapped into the Tailwind theme with `@theme inline`). Components use the Tailwind names below, never raw colours.

## What it refuses

The category default for "AI agent investigates X" is a dark page, an indigo or violet accent, a gradient hero, glowing cards and sparkle icons. None of that appears here. Also refused: nested cards, eyebrow labels above headings, big-number "hero metric" blocks, decorative motion and monospace as a costume. Mono is used only for code, logs, test ids, SHAs, run ids and URLs.

## Typography

| Role | Face | Why |
|---|---|---|
| UI text, headings, labels | **Archivo** (variable, `wght` + `wdth`), via `next/font` | A grotesque made for both screen and print, sturdy at small sizes in dense UI. Its width axis lets labels run semi-condensed (`wdth` 87.5), like the engraved legends on an instrument panel, while body text stays at normal width. It has more character than Inter without drawing attention to itself. |
| Logs, test ids, SHAs, URLs, code | **JetBrains Mono** (variable), via `next/font` | Drawn for reading code for long stretches: tall x-height and unambiguous `0/O`, `1/l/I`. That matters when you compare SHAs and test ids character by character. |

Scale: a fixed rem scale with a ratio of about 1.15–1.2. There is no fluid type.

| Token | Size / line height | Use |
|---|---|---|
| `text-legend` | 12px / 16px, Archivo 600, `wdth` 87.5, uppercase, +0.06em | Field labels (legends) on data, event type labels. Never above a heading. |
| `text-mono-sm` | 12.5px / 20px | Log excerpt lines, chips |
| `text-sm` | 13px / 20px | Secondary text, metadata |
| `text-base` | 14px / 22px | Body UI text |
| `text-md` | 16px / 24px | Inputs, emphasised body |
| `text-lg` | 19px / 26px | Section titles, the Findings headline |
| `text-xl` | 23px / 30px | Page title (h1) |

Numbers that change or get compared (times, counts, line numbers, run ids) use `tabular-nums`.

## Colour

Strategy: **restrained.** Neutral base plus one accent. Light and dark follow the OS (`prefers-color-scheme`) from the same token names. The scene: an engineer's desk next to GitHub, at any time of day, so both themes are first-class. Neutrals are slightly cool (hue 250) so the accent sits in the same family.

| Token | Role |
|---|---|
| `bg` | Content surface |
| `panel` | Second neutral layer: top bar, run header, Findings, "How it works" strip |
| `sunken` | Readout windows: log excerpt, JSON, input field |
| `rule`, `rule-strong` | 1px hairlines (`rule`, also skeleton bars) and control borders (`rule-strong`, at least 3:1 against every surface in both themes) |
| `ink`, `ink-2`, `ink-3` | Primary, secondary and legend text (all ≥ 4.5:1 on `bg` and `panel`) |
| `accent`, `accent-hover`, `on-accent` | **Cobalt** (hue 252, not indigo). Primary action, links, focus ring, current selection. Never decoration. |
| `fail`, `fail-bg`, `fail-rule` | Red: failure only (failed status, error events, failing tests) |
| `pass`, `pass-bg`, `pass-rule` | Green: verified/passed only |
| `warn`, `warn-bg`, `warn-rule` | Amber: needs attention or approval only |
| `info`, `info-bg`, `info-rule` | Grey: neutral status (queued, stopped, notices) |
| `env`, `env-bg`, `env-rule`, `env-lamp` | Grey-blue: an **environment** classification only (the setup failed, not the code) |

Status colours carry meaning only. If something is not a failure, it is not red.

## Spacing and shape

- 4px base. Allowed steps: 4, 8, 12, 16, 24, 32, 48 (Tailwind `1, 2, 3, 4, 6, 8, 12`). Tight inside a group, generous between groups, more space above a heading than below it.
- Radius: 3px everywhere (`rounded-sm`): inputs, buttons, chips, pills, panels. Crisp, not pill-shaped.
- No shadows. Depth comes from the neutral layers (`bg` / `panel` / `sunken`) and 1px rules.
- Layout: content max width 80rem. The investigation page leads with the plain story in one column of at most 40rem (prose lines at most 65ch, `text-wrap: pretty`), then a hairline and "Technical details", a native `<details>` collapsed by default and remembered in localStorage. Inside it, from `lg`, two columns: the timeline, then a 24rem sticky Findings panel capped at the viewport height that scrolls on its own; one column below `lg`.
- Story. A status line (h2 with a lamp), then "What happened", "What we did" (a drawn check for done, a live lamp for now, with sr-only "Done:"/"Now:"), the approval card (`warn` tint, one question, one sentence, the buttons, the diff under "See the exact change") and "Result". Plain words only: no test ids, SHAs or rule names.

## Components

- **Legend + readout.** A legend (`text-legend`, `ink-3`) labels a value. Values that are identifiers are mono.
- **Status lamp.** An 8px square in a status colour, next to a text label. The lamp is never the only signal; the text always says the state. A live (queued/running) lamp blinks slowly. This is the only motion that runs on its own, it signals "live", and it stops under `prefers-reduced-motion`.
- **Status pill.** Lamp + label inside a 1px status-coloured rule, on the status background.
- **Buttons.** Primary: filled `accent`, `on-accent` text. Secondary: transparent with a `rule-strong` border and `ink` text. Each has hover, active, focus-visible, disabled and busy states. Stop is a secondary button with a drawn square stop glyph; it is not red, because stopping is not a failure.
- **Timeline row.** A fixed grid: a head line with seq number (`#01`, mono, `ink-3`), type legend and time (tabular, right), then the content below it, spanning from the legend column to the right edge so logs get the full width. Every cell aligns to the top of the row. Rows are separated by hairlines. A state change restyles a row; it never reflows the grid. Unknown event types render a generic row with the type and pretty-printed JSON.
- **Readout window.** `sunken` background, 1px `rule`, mono text, a line-number gutter that can't be selected. Long excerpts (over 30 lines) start collapsed (native `<details>`).
- **Classification badge.** Lamp + label in a 24px status rule: regression `fail`, flaky / suspected flaky `warn`, environment `env`, insufficient evidence `info`.
- **Finding card.** One Findings section per failing test: mono test id, badge + confidence, explanation, "Adjusted by evidence rules because …" when the rules changed the AI's proposal, commit and file:lines links as legend + readout, the rule checks as a drawn check / cross list: the mark goes with the rule's condition (met `pass`, not met `ink-3`: an unmet check is not a failure), then the observed fact in `ink-2`, and the recommended action as text.
- **Usage line.** Mono, tabular: "N AI calls · N tool calls · ~X tokens (~R reasoning) · ~$Y" under the summary. The reasoning part (the model's hidden reasoning, already inside the total) shows only when the model reported some.
- **Chips.** Mono test ids in a 1px rule; failing ones use the `fail` colours. Long ids wrap only after `/`, `::` or `_` (`<wbr>` via `BreakableId`), never mid-word, and copy back unchanged.
- **Labels vs controls.** Only controls get an outlined border. A read-only fact such as the mode ("Actions enabled" / "Read-only") is a flat `sunken` label at the same 32px height as the pill and the Stop button.
- **Notices.** Inline, never modal: a lamp, one sentence that names the problem, and the recovery action.
- **Focus.** A 2px `accent` outline with a 2px offset on every interactive element (`:focus-visible`).
- **Icons.** Drawn inline SVG, 16px, 1.5px stroke, `currentColor`. No emoji or Unicode glyph icons.
- **Browser surfaces.** Text selection uses an accent tint, `accent-color` and `caret-color` use the accent, and scrollbars use `rule-strong` on `panel`.

## Motion

Transitions run 150–200ms ease-out on colour and border only. There are no entrance animations and no page-load sequences. Under `prefers-reduced-motion` everything is static.

## Provenance

Direction chosen with impeccable (seed 4a70deb3, operate mode), candidate 3 of 7 grounded directions: a bench test-instrument front panel, fused into the CI console the brief pins. Disciplines raised from declined challengers:
- **Split-flap board:** fixed columns that never move; state restyles a row without breaking the grid.
- **Catalog sleeve:** every event shows its sequence number, which is also its SSE id.
- **Star atlas:** tabular figures for every number that is read or compared.
- **Transit diagram:** only the failing item carries colour; everything around it stays neutral.
