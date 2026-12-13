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

- Web search and `curl` (or `fetch`) to find and download candidate photos and
  logos, each download into its own new, empty folder; treat the files as
  untrusted.
- `rembg` (BiRefNet or `isnet-general-use`, with alpha matting) for the cutout.
  `rembg` downloads its model on first run; after that it runs locally. If it can't
  be installed, on a Mac Apple Vision's foreground mask is a manual fallback, held
  to the same checks.
- `frontend-design` and `canvas-design` (Anthropic), if installed, for type taste.
- Playwright (headless Chromium) to render the page to PNG.
- The owner, for choosing the photo and any logo, and signing off on every figure.

The cutout and the render run through the skill's own scripts, `scripts/cutout.py`
(step 2) and `scripts/render.py` (step 4); each exits with the install command
when its dependency is missing.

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
- **Changing figures are dated.** Odds, rankings, implied chances and "record"
  claims carry their as-of time on the card. Every card made together uses the same
  as-of data, so a post-game card never shows a pre-game number.
- **Sources line.** One small line of sources for the figures. Photo credit is not
  required.
- **Logos are real files.** A team or league logo is only ever a file the owner
  supplied or chose from what you found (step 1). Never draw or imitate one. If no
  clean file turns up, leave the logo off and let the team colors and the name in
  display type carry the identity.
- **No watermarks.** Skip any watermarked photo, and never remove a watermark,
  including by cutting the subject away from one.
- **No generated images as inputs.** Search results now include AI-made pictures.
  Drop any candidate photo or logo with garbled patch or sponsor lettering, mushy
  helmet decals, a wrong collar or chest logo, extra or fused fingers, or airbrushed
  skin. A background behind the subject is a real photo or flat CSS or SVG shapes
  and texture, never a generated scene.

## 1. Find the photo

If the owner supplied a photo, take it to step 2 and never turn it down for size
(mention size only if it falls below 1x there); a supplied cutout goes straight to
step 2's checks. Either way, run item 4 below when the card uses a logo the owner
didn't supply. If nothing was supplied:

1. Search for the subject in the uniform and context the card needs (this season,
   action shots for most cards, a portrait only for a tribute or a profile).
2. Download six to ten candidates. Keep only those where the subject is sharp, not
   blocked by another player or a graphic overlay, without a watermark, free of the
   generated-image signs in the ground rules, and tall enough in pixels for the
   card: at least its rendered height at 1x (about 800 to 1100 px for a subject at
   60 to 80% of the default card's height). Prefer 2x (about 1600 to 2200 px) and
   rank sharper, larger photos higher on the contact sheet. A photo below 1x would
   be enlarged and look soft.
3. Show the best four to six as a numbered contact sheet, with size, pose and the
   page each came from, and ask which one the owner likes. Say which you'd pick and
   why, in a line.
4. If the card uses a team or league logo, find it the same way: an official SVG or
   a large transparent PNG, shown on its own numbered contact sheet with your pick,
   and ask.

## 2. Cut the subject out

Run `scripts/cutout.py` on the chosen file, with the subject's planned rendered
height in CSS pixels as its target. It segments locally with `rembg` (BiRefNet by
default, `isnet-general-use` as the alternative, alpha matting on), writes a
transparent PNG at the photo's own resolution with dark and light previews beside
it, and reports the subject's pixel height. It fails when the subject is shorter
than the target at 1x and warns when it is between 1x and 2x (usable, slightly
soft). When `rembg` is missing it stops with the install command; it has no
generative fallback and never resizes. A supplied cutout skips the segmentation.
Then check it before using it:

- Look at both previews: the hair, hands, ball, helmet strap, shoes and any gap
  between the arm and the body.
- Fix a halo or a hole by re-running with different matting settings or the other
  model, never by painting. If a second pass is still rough, show the owner the
  problem and offer another photo.
- If the height check fails (below 1x), tell the owner and offer another photo, or
  a smaller placement (the script reports the largest height at 1x and at 2x) that
  falls short of the 60 to 80% target. Between 1x and 2x, use the photo and tell the
  owner in one line it may look slightly soft at full resolution. Never upscale it:
  the browser drawing the photo's own pixels at a larger size is fine, a generative
  upscale never is.
- Let the canvas do any cropping: a limb or the ball may run off the card's edge.
  Don't trim the cutout itself.

## 3. Design it

The goal is a card someone wants to post: full-bleed, colorful, layered and fast.
A sparse card with a floating photo is a failure, not a safe result. The target
look: team-colored diagonal slabs to every edge, a huge heavy condensed italic name
or hero number, one bright hero block (a projection box, a career-totals bar) and a
compact ruled stats block, with the cutout large and overlapping both.

- **Full bleed.** Color, shape and texture reach all four edges. No empty field
  wider than about 120 CSS px anywhere on the canvas, and no panel of dead black or
  white.
- **Photo as the hero.** The subject fills about 60 to 80% of the card height, large
  enough that a limb or the ball runs off the canvas edge or overlaps the type. The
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
Use one display and one text family, embedded as base64 `@font-face`, for every
line, fine print included; no line falls back to a system font. Put the cutout in with an
`<img>` and a plain CSS layer order; shapes and textures are CSS or inline SVG.
Render it with `scripts/render.py`, which draws the page in headless Chromium at 2x
(default 1080 by 1350 CSS pixels, delivered at 2160 by 2700). It blocks any network
request, since the page must be self-contained, and fails, naming the family and
the text, when any line fell back to a system font or an embedded font failed to
load. Fix the page and render again until it passes.

## 5. Look at it, judge it, redo it

Open the PNG and judge it the way the owner will, at phone size, before showing it.
Ask of it:

- Is any part of the canvas empty or flat?
- Does the subject dominate, and does something run off the canvas or overlap the
  type?
- Would you stop scrolling for it? If it feels like a template, it isn't done.
- Each figure against its source, character by character, and every name spelled
  as the source spells it.
- Cutout edge on every background it crosses; text legible against what is behind
  it, small print included.
- Every line in the embedded fonts, and every changing figure carrying an as-of
  time, the same one as the other cards in the set.

If it fails any of these, fix it and render again. Plan on at least one revision
pass. Hand over the PNG and the HTML, and list anything you couldn't check and any
placeholder claim.
