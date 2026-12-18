# ARGUS frontend

React + TypeScript, built with Vite. Commands: `npm ci`, `npm run typecheck`, `npm test`, `npm run build`.

## Relationship graph rendering (14B)

The Relationships tab of an investigation (`src/pages/graph/`) draws the case-scoped run graph as hand-rolled SVG with a deterministic radial layout around the anchor. There is no graph library, canvas or GPU renderer.

GPU rendering was considered and not adopted. The server bounds every answer by the site's `max_nodes`, `max_neighbors` and `max_depth`. Expansions only add to what is already loaded, so the drawing stays at a few hundred SVG elements. At that size the browser's SVG renderer is enough, and SVG keeps every node and edge focusable and labelled. The nodes and edges tables carry the same rows as the drawing and remain the accessible equivalent.

Revisit this only after profiling shows a need. Measure the tab with the largest configured caps after several expansions. Record the frame time for selection and time-window filtering, and the layout cost, in `docs/perf/`. Consider WebGL or canvas only if those measurements exceed the interaction budget there. If one is adopted, the tables must stay equivalent to the drawing.
