---
target: home and investigation pages
total_score: 28
max_score: 40
na_heuristics: 
p0_count: 0
p1_count: 2
timestamp: 2026-12-10T20-51-23Z
slug: nd-components-investigation-investigation-view-tsx
---
# Critique: home + investigation pages (frontend)

Design health (Nielsen): 28/40, Good. 1 Status 3 · 2 Match 3 · 3 Control 3 · 4 Consistency 3 · 5 Error prevention 3 · 6 Recognition 3 · 7 Efficiency 2 · 8 Minimalist 3 · 9 Error recovery 3 · 10 Help 2.

Specificity: on brief in the details (tokens, legends, lamps, readout window, no banned tropes, real dark mode); layouts are generic (timeline + side panel, 4-up step grid).

Detector: CLI clean ([]). Browser overlay: home line-length (~92ch tagline), flat-type-hierarchy (all pages, advisory), investigation cramped chip padding (2px), nested-cards (log <details> inside timeline row), column-overflow (long timeline vs short sidebar, expected), not-found button padding (false positive, h-11).

Priority issues:
- [P1] Findings shows a count, not the evidence: link each failing test to its E-line.
- [P1] Investigation error shows raw API text and offers Retry for non-retryable errors (410 expired logs).
- [P2] Timeline legends float vertically in tall rows (flex items-center stretched in grid). FIXED.
- [P2] No cold-start / progress feedback on the investigation page. FIXED (3 s notice).
- [P2] Mode chip looks like a button (same outline as Stop). FIXED (flat label).

Persona red flags: Alex — 2 clicks for demos, no copy buttons, scroll to find E-line. Sam — new events not announced (FIXED), aria-pressed on fill buttons (FIXED). Riley — Retry on 410 spawns duplicates; ids break mid-word (FIXED).

Minor: pre-wrap log banners, "Ingest done" label (FIXED → Done), green "Server online" lamp (FIXED → grey), off-scale arbitrary sizes (FIXED), design-contract comment shipped in DOM.
