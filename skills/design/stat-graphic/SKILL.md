---
name: stat-graphic
disable-model-invocation: true
description: >
  User-invoked builder for shareable stat graphics (sports cards, player splits, projections, award posts): finds candidate photos, asks which one, cuts the subject out locally, and composes a full-bleed, high-energy layout in HTML rendered to PNG with every figure set as live text.
---

# Stat Graphic

For when the owner wants a shareable graphic of numbers around a real photo. The
owner should only have to name the subject and the point of the card. This skill
finds the photo, cuts the subject out, and draws the layout in code. It never asks
an image model to draw a person or a number.

Defers:

- Web search and `curl` (or `fetch`) to find and download candidate photos.
- `rembg` (BiRefNet or `isnet-general-use`, with alpha matting) for the cutout; on a Mac,
  Apple Vision's foreground mask is a fallback. Both run locally.
- `frontend-design` and `canvas-design` (Anthropic), if installed, for type taste.
- Playwright (or any headless Chromium) to render the page to PNG.
- The owner, for choosing the photo and signing off on every figure.

## Ground rules

- **The person is a real photo.** Never redraw, generatively upscale, retouch or
  "enhance" a face, body or uniform. Background removal and edge matting are fine;
  they only decide which of the photo's own pixels show.
- **Personal use is the standing assumption.** These graphics are made for the
  owner's own and friends' sharing. Treat photos as fair use for that, and don't add
  credit lines, licence warnings or permission questions. If the owner says the card
  is for commercial use, say once that it needs a licensed photo.
- **Numbers are live text.** Every figure, name and label is typed into the page,
  never rendered by a model. Check each against the owner's source or a source you
  found and name.
- **Derived figures are labelled.** A projection, a subtraction or a per-game rate
  carries its method in small print on the card.
- **Claims that haven't happened yet are marked.** If the headline depends on an
  unannounced result (a win, a signing, a record), build the card and tell the owner
  the line is a placeholder until it is official. Don't hedge it on the card itself.
- **Sources line.** One small line of sources for the figures. Photo credit is not
  required.

## 1. Find the photo

If the owner supplied a photo or cutout, use it and skip to step 3. Otherwise:

1. Search for the subject in the uniform and context the card needs (this season,
   action shots for most cards, a portrait only for a tribute or a profile).
2. Download six to ten candidates. Keep only those at least 1600 px on the long side,
   with the subject large, sharp and not blocked by another player or a graphic
   overlay.
3. Show the best four to six as a numbered contact sheet, with size, pose and the
   page each came from, and ask which one the owner likes. Say which you'd pick and
   why, in a line.

Don't proceed on a guess when two photos would give clearly different cards.

## 2. Cut the subject out

Run the segmentation locally on the chosen file and save a transparent PNG at the
original resolution. Then check it before using it:

- Put it on a dark and a light background and look at the hair, hands, ball, helmet
  strap, shoes and any gap between the arm and the body.
- Fix a halo or a hole by re-running with different matting settings or a different
  model, never by painting. If a second pass is still rough, show the owner the
  problem and offer another photo.
- Keep the whole figure when the pose is dynamic; cropping a limb to fit a layout
  loses the energy.

## 3. Design it

The goal is a card someone wants to post: full-bleed, colorful, layered and fast.
A sparse card with a floating photo is a failure, not a safe result.

- **Full bleed.** Color, shape and texture reach all four edges. No empty field
  wider than a hand's width anywhere on the canvas, and no panel of dead black or
  white.
- **Photo as the hero.** The subject fills about 60 to 80% of the card height, large
  enough that a limb or the ball breaks the layout's edge or overlaps the type. The
  action pose sets the layout's direction; angles in the shapes follow the motion.
- **Depth in layers.** Back to front: a team-colored field, bold diagonal slabs or
  bands, a large texture or giant name or number behind the subject, the cutout,
  then type that overlaps the cutout in places. Let the subject's silhouette sit in
  front of some text and behind other text.
- **Team color, used boldly.** The brand colors carry the card. Big saturated slabs
  of the primary, with the secondary and a neutral as contrast, so it reads from
  across a room. A single thin accent line isn't color.
- **Type with attitude.** Heavy condensed or slanted display type, very large for
  the name or the hero number, set against small tight labels. Mix weights and
  slants. Numbers are bigger than anything but the name.
- **One hero fact, then support.** A single oversized number or phrase is the
  headline; two or three supporting stats sit in a compact block with dividers;
  fine print last. Every element should earn its place, but a card with only one
  line of stats is under-designed.
- **Texture, not gloss.** Subtle grain, halftone, paper or diagonal-stripe texture
  on the slabs. No radial glows, vignettes, lens flares or gradient-filled text.
- **Layouts to start from.** Splits and projection, one big number, record book,
  game recap, award or milestone post. Pick one, then bend it to the photo.

## 4. Build and render

Write one self-contained HTML file with CSS variables for color, type and spacing.
Use real display fonts embedded as base64 `@font-face`. Put the cutout in with an
`<img>` and a plain CSS layer order; shapes and textures are CSS or inline SVG. Render
at 2x with a headless browser (default 1080 by 1350 CSS pixels, delivered at
2160 by 2700).

## 5. Look at it, judge it, redo it

Open the PNG and judge it the way the owner will, at phone size, before showing it.
Ask of it:

- Is any part of the canvas empty or flat?
- Does the subject dominate, and does something break the frame or overlap the type?
- Would you stop scrolling for it? If it feels like a template, it isn't done.
- Each figure against its source, character by character.
- Cutout edge on every background it crosses; text legible against what is behind it.

If it fails any of these, fix it and render again. Plan on at least one revision
pass. Hand over the PNG and the HTML, and list anything you couldn't check.
