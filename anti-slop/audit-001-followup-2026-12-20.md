# antislop follow-up 001 — 2026-12-20

Approved scope: everything in `audit-001-2026-12-20.md` ("bebas"). Mode AFTER for the audit,
DURING for the rewrite.

## What changed

- `benchmarks/generate_assets.py` rewritten. The four README figures are now rendered on one
  paper system (see `DESIGN.md`) instead of four dark dashboard cards.
- `DESIGN.md` added: identity, type roles, colour meanings, the four figure rules, dials
  ENERGY 1 / RHYTHM 2 / MOTION 1.
- `README.md` restructured on the pattern the top dev-tool repos use (ripgrep, uv, ruff,
  crush, bun, zed were read and compared for structure, not copied for style):
  claim then one figure, then install, then "why should / why shouldn't", then comparison,
  then the studies, then mechanics, then guarantees and limits. Changelog moved to
  `CHANGELOG.md`, unchanged apart from its new home.
- No research table, number or caveat was dropped. Two stale numbers in the Study 7 table were
  corrected against `benchmarks/results/study7_ingress_headtohead.json` (context_offload 813 to
  844 tokens, 271 to 281 per answer; Unbloat row now 3,837 tokens and 384 per answer).

## Findings closed

1. R-25: `MUTED` is now 7.34:1 and `DIM` no longer exists; every body text pair prints its
   contrast ratio at render time and the script exits if any is below 4.5:1 (ink 15.86,
   muted 7.34, accent 5.59, warning 5.87).
2. R-02: no em dash in any figure text or in the rewritten README and changelog (grep: 0).
3. R-17: line arithmetic is computed (`len(raw_lines) - 4`), not typed.
4. C-5: captions state exactly what is shown. Long hotspot lines are compacted by the digest
   itself, and the plate now says so; no "exact output" claim sits over clipped text.
5. R-03: body text is 18 to 21 px on the canvas with fewer, larger elements, so the plates
   survive README scaling.
6. R-23: the plates no longer assert "SHA-256" or "LIVE OUTPUT" over a static PNG; the command
   that produced each plate sits in its footer.
7. R-35: the audit plate says "synthetic 31-entry incident session" in its body, in full
   contrast, not only in a dim footer line.
8. R-09: capsule kickers, status pills and the install chip are gone. A figure label line
   replaced them.
9. R-09 / R-13: highlight bands and neon fills replaced by one accent colour on one row.
10. R-01: the gradient hairline is gone.
11. R-29: six accents reduced to two core tones, one accent, one warning, each with a stated
    meaning (accent = complete, warning = evidence dropped).
12. R-06: serif for the claim, sans for labels, mono only for program output. No all-caps
    tracked headers.
13. R-12 / R-11: cards, nested containers and pills replaced by hairlines and alignment.
14. R-14: the three identical setup cards are gone; `04` is one transcript plus two commands.
15. R-05: terminal window chrome removed. Program output is set as text with the command
    above it, and the README no longer uses a fake window as its hero.
16. C-1: numbers are right-aligned in fixed columns; label placement no longer changes for fit.
17. R-20 / R-30: identity comes from the figure-label rule and the serif claim, not from a
    borrowed dark dashboard palette.
18. Liveliness: dials declared in `DESIGN.md`, two plate compositions (bar rows and text
    plates) rather than one repeated skeleton.
19. Housekeeping: the uncalled `build_01_gemini4_hero` and the dead `raw_service` variable are
    removed; `main()` builds exactly the four plates the README uses.

## Verification

- `python benchmarks/generate_assets.py` prints the contrast table and renders all four plates;
  every plate reports 0 clipped lines.
- Each plate was read back and checked for collisions and overflow: 05 and 02 columns align
  with a clear gutter, 03 and 04 have no line past the right margin and no collision with the
  footer rule.
- `python -m unittest discover -s tests` → 67 tests OK.
- Headline, subtitle and footer widths are asserted in code, so an over-long claim fails the
  build instead of shipping off-plate.

## Not done

- The repository was not pushed.
- `docs/RESEARCH.md` was not restyled; it is a document, not a figure, and its tables are
  already plain.
