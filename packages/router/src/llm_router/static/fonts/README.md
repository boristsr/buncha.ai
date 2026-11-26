# Allo — the admin UI typeface (#479)

Allo 1.1.0 by Josh Puckett, <https://allo.joshpuckett.me>, <https://github.com/joshpuckett/allo>.
Licensed under the SIL Open Font License 1.1 — `OFL.txt`, in this directory. The fonts cannot be sold
by themselves; everything else about using, modifying and redistributing them is permitted by that file.

Everything here is **the vendor's own file, byte for byte**, taken from the `allo-font@1.1.0` npm
package (`https://registry.npmjs.org/allo-font/-/allo-font-1.1.0.tgz`). Unmodified is a requirement, not
habits: OFL clause 3 forbids a *Modified Version* from keeping a Reserved Font Name, so a `pyftsubset`
cut of this family would have to be renamed. Vendoring the shipped WOFF2 keeps the name, needs no build
step, and keeps the checksum comparable with upstream.

| File | What it is | Bytes |
|---|---|---|
| `AlloVariable.woff2` | the variable face: `wght` 100–900, `ROND` 0–100, `opsz` 14–32 | 725 924 |
| `Allo-Oblique.woff2` | drawn italic at 400 | 57 444 |
| `Allo-MediumOblique.woff2` | drawn italic at 500 | 66 004 |
| `Allo-SemiBoldOblique.woff2` | drawn italic at 600 | 66 684 |
| `Allo-BoldOblique.woff2` | drawn italic at 700 | 67 152 |
| `OFL.txt` | the licence that must travel with the fonts | 4 433 |

Four obliques rather than the nine the vendor ships, because `static/style.css` asks for four weights
(400, 500, 600, 700), and italic is load-bearing in this UI rather than decorative: `<em>` carries the
explanatory voice of the page blurbs, and `.model-blocked td:first-child` is italic. The five obliques
this file does not carry (Thin → Light, ExtraBold, Black) are for weights no page renders; they are one
`npm i allo-font` away if that changes.

The variable face is the full one rather than the vendor's `AlloVariableFriendly.woff2` (291 KB, roundness
fixed at 50) so that the roundness axis stays tunable from CSS — see the `--font-round` token in
`static/style.css`.

The mono stacks in this UI are untouched by any of this: code wells, the `docker run` command and the
token columns still get `ui-monospace`.
