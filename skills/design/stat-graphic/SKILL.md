---
name: stat-graphic
disable-model-invocation: true
description: >
  User-invoked builder for shareable stat graphics (sports cards, player splits, projections) rendered from HTML to PNG with the owner's real cutout photo composited untouched, exact figures set as live text, and a check against the look of generated art.
---

# Stat Graphic

For when the owner wants a shareable graphic of numbers around a real photo.
This skill draws the layout in code and places the photo as supplied. It never
asks an image model to draw a person or a number.

Defers:

- `frontend-design` and `canvas-design` (Anthropic), if installed, for type and
  composition taste.
- Playwright (or any headless Chromium) to render the page to PNG.
- The owner, for the photo and for sign-off on every figure.

## Ground rules

- **The photo is a fixed input.** Use the owner's file as an `<img>` layer. Don't
  redraw, upscale with a generative model, retouch or "enhance" a face, body or
  uniform, and don't edit the file at all, its alpha edge included. If no cutout exists, say so and ask for one rather than generating a
  stand-in. A real photo that the owner has not cleared for this use is theirs to
  judge; say so once.
- **Numbers are live text.** Every figure, name and label is typed into the page,
  never rendered by a model. Check each against the owner's source before
  rendering.
- **Derived figures are labelled.** A projection, a subtraction or a per-game rate
  carries its method in small print on the card (for example "per-game rate with X,
  times 12 games"). If a split is a remainder, say what it may include.
- **Cite on the card.** One small sources line, using only sources the owner gave
  or confirmed.
- **Carry the photo's credit.** If the photo has a credit line, print it on the
  card as given. Don't drop, shorten or invent one.

## 1. Gather

Ask only for what is missing: the subject, the figures and where each came from,
the canvas (default 4:5 portrait, 1080 by 1350 CSS pixels, delivered as a 2x PNG of
2160 by 2700), the colors the team or brand uses, and the cutout PNG with
transparency.

Check the cutout before laying out the card:

- **Resolution.** The 2x render needs the cutout at least twice the size it will be
  shown, or the browser enlarges it. If it is smaller, say so and ask for a larger
  file, or plan the photo smaller.
- **Edge.** View it on a dark and a light background. If it shows a halo, ask for a
  cleaner cutout, place it so the halo falls on a background close to its color, or
  let a layout shape cover the haloed edge without covering the subject. Don't edit
  the file.

## 2. Choose one layout

Pick the archetype that fits the story, and use one idea per card.

- **Splits and projection.** Name block, a small grid of rows with column labels, and
  one dominant projected number in a contrasting block.
- **One big number.** A single oversized figure with a short supporting list and the
  photo opposite it.
- **Record book.** A stack of milestones, each a number over a one-line context, with
  the photo beside the stack.
- **Game recap.** Final score tag, one headline stat, game line and season line.

The photo goes large, anchored to an edge and slightly cropped, overlapping a
diagonal or block behind it so it sits in the layout instead of on top of it.

## 3. Build it

Write one self-contained HTML file with CSS variables for color, type and spacing.
Set the hierarchy by size and weight first: one hero element, then rows, then fine
print. Keep text in a left-aligned column with a consistent grid, tabular numerals
for figures and thin rules between rows. Use a condensed bold sans from a real font
file, embedded as a base64 `@font-face` so the HTML stays self-contained, not a
system fallback. Put the photo in with an `<img>`
tag and a plain CSS layer order; shapes behind it are CSS or inline SVG.

## 4. Avoid the look of generated art

Check the render against this list before showing it:

- No glows, lens flares, particles, neon edges or gradient-filled text.
- No generic stock purple-on-white or default Inter-on-everything styling.
- No decorative icons, badges or emblem art the owner did not supply. A logo is only
  ever a file they provide.
- No symmetrical, centered everything. Use one accent color and let size carry
  importance.
- No filler: every element on the card must be a figure, a label, a source or the
  photo.
- No misspelled or reworded names, and no number that differs from the owner's list.

## 5. Render and check

Render to PNG at 2x with a headless browser (2160 by 2700 for the default canvas;
the owner scales it down if a platform wants 1080 wide), then open the PNG and look at it. Check:

- Each figure against the source list, character by character.
- The photo's edge on every background it crosses, and that it wasn't resampled
  beyond the original's resolution.
- Text clear of the photo, and legible at phone size.
- Contrast of small print against its background.

Fix, re-render and re-check. Hand over the PNG and the HTML, and list what you
checked and anything you could not check, such as a font that fell back.
