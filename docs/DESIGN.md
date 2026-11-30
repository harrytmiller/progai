# Visual design

The interface was redesigned on 24 Nov 2026 with AI assistance using two design skills
(see `docs/AI_USE.md`): **ui-ux-pro-max** (design-system search, accessibility and UX
rules) and **taste-skill** (anti-generic design rules, a dealt palette and type, a copy
linter and an in-browser checker). Everything lives in `booking_system/static/style.css`
(tokens at the top) and `static/app.js`.

## Decisions

| Choice | What | Why |
|---|---|---|
| Palette | "Sheet and biro": white `#ffffff`, surface `#f4f4f4`, ink `#111111`, one accent `#1a4be0` | Dealt by taste-skill for a software product; paper and biro suit a study tool. The interface stays 90-95% neutral so colour means something: the main action, state, data |
| Type | Outfit (headings and text) + DM Mono (references, times) | The dealt first pairing (Schibsted Grotesk) isn't available offline; Outfit was the second deal. Fonts are self-hosted (OFL licences in `static/fonts`) because the Content-Security-Policy blocks external font hosts and the demo must work offline |
| Buttons | One filled primary with a drawn arrow per view; secondary actions are underlined text links | Dealt "arrow" look; one obvious next step on every screen |
| Shape | Radius 8 / 12 / 20, one 12% hairline, no shadows at rest | One system: one card, one button, one link style |
| Motion | The home headline rises once on load; buttons step 1 px on hover and press; linked cards lift 2 px; nothing moves on scroll; all motion stops under "reduce motion" | taste-skill motion rules; ui-ux-pro-max reduced-motion rule |
| Home page | The hero picture is the booking screen itself, filled from a live search; every number on the page is read from the database | taste-skill: show the real product, never a stock photo or a generic dashboard; one hard fact on the first screen |
| Charts | One blue ramp, values on hover, every chart also as a table and CSV | dataviz skill: colour never carries meaning alone |
| Phones | Full-screen menu; tables become stacked rows; buttons full width | 390 px checked for every main page |

## Checks run

- taste-skill `copy-lint` on the home page: 0 FAIL, 1 WARN (the stat strip of live counts, kept).
- taste-skill `consistency` checker: phone (390 px) 0 FAIL. Desktop: the remaining FAILs
  are the kit's marketing-template structure (every section exactly one screen including a
  full-screen footer, an animated "moment" section, its exact split lines and skip-link
  position), deliberately not applied to an application.
- Screenshots at 1440 and 390 px of the home, booking, account, admin bookings, analytics,
  user record, staff and login pages; contrast, 44 px touch targets and visible focus.
