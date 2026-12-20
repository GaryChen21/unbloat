# Design direction

Recorded after the 2026-12-20 antislop audit. Applies to the figures in `docs/assets/`.

## Identity

Unbloat's README figures are **measurement plates**, not landing-page art: the look of a
figure in a technical report (the thing you would paste into a paper's results section), not
the look of a dark SaaS dashboard.

- **Theme:** paper. Off-white stock `#F4F2EC`, ink `#16181D`. A light plate stays readable in
  both GitHub themes and cannot drift into the purple-navy-glow default.
- **Type:** Georgia (serif) for the claim in the headline, Segoe UI for labels and prose,
  Consolas only where the text is literally program output. The serif/sans/mono split marks
  what is a claim, what is a label, and what is evidence.
- **Colour:** two core tones (paper, ink), one accent `#0B6E4F` meaning "this is the Unbloat
  row", one warning `#A33A2A` meaning "evidence was dropped". Nothing else. Every colour in
  a figure has a meaning you can state in one sentence.
- **Form:** hairlines and alignment instead of cards. No rounded containers, no pills, no
  badges, no gradient, no glow, no highlight band. Hierarchy comes from size, weight and
  position.
- **Dials:** ENERGY 1 (calm), RHYTHM 2 (bar rows, then text-led plates), MOTION 1 (static).
- **Identity motif:** the figure label line (small sentence-case text, then a rule) that opens
  every plate.

## Rules for figure text

1. Every number is read from `benchmarks/results/*.json` or computed live; nothing hand-typed.
2. No em dash. Use a middle dot or a colon.
3. A plate never claims something it does not show: if a line is clipped, the caption says so;
   if data is synthetic, the caption says so.
4. Body text is at least 18 px on the 1600x900 canvas, so it survives README scaling.
5. No fake window chrome. Command output is set as text, with the command above it.
