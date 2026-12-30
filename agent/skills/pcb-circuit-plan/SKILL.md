---
name: pcb-circuit-plan
description: Develop a circuit proposal from PCB requirements, revise it with the user, and hand the confirmed plan to schematic design.
---

# PCB Requirements and Circuit Plan

## When to use this skill

Use this for a new board or a change that affects an existing board’s architecture.

## What to establish first

Start from the user’s brief, project notes, and references. Treat them as sufficient to draft a proposal. Choose reasonable defaults for unspecified details. If requirements conflict, explain the conflict and recommend a resolution in the proposal.

## How to develop the proposal

For each part that sets a design limit, open the supplied PDF or an existing datasheet link. If neither is available, call web search with the part number and manufacturer first, then open the returned manual. Check the package and recommended operating limits under the intended load and temperature. Carry the source and page with each decision; mark unresolved values as estimates.

Give one recommended design in the user’s language. Include:

- Design goals and measurable acceptance criteria.
- A block diagram showing power and signal paths.
- Key parts, supporting circuits, and the calculations or datasheet limits that justify them.
- Schematic connections and layout constraints, with reasons for critical placement, short loops, or fixed connectors.
- Assumptions and trade-offs that materially affect function, cost, or compatibility.

## How to verify completion

Check the power budget, interface compatibility, and critical part ratings. Distinguish estimates from verified limits. Present the complete proposal for confirmation and pause before editing the design.

## Layout zones belong to the circuit

Deciding which parts belong together electrically *is* partitioning, so it happens here, not at
placement time. Whenever the design has more than one functional block, write `zones.json` next to
the netlist while the circuit is being settled:

```json
{
  "POWER": ["F1", "C1", "U3"],
  "MCU": {"refs": ["U1", "C2", "C3"]},
  "UI_USB": {"refs": ["J1", "R1", "R2"], "side": "W"},
  "UI_KEYS": {"side": "S", "layout": "grid", "cols": 3,
              "groups": [["SW1", "R5", "C7"], ["SW2", "R6", "C8"], ["SW3", "R10", "C9"]]},
  "UI_LEDS": {"side": "S", "groups": [["D1", "R4"], ["D2", "R9"]]}
}
```

`layout` is `row` (default, one straight line) or `grid` with `cols`, or `matrix: [rows, cols]`.
The blocks are packed into that shape and the whole thing then moves as one rigid body through the
rest of the placement.

Three forms, all accepted: a plain list, `{"refs": [...], "side": "..."}`, or
`{"groups": [[...], [...]], "side": "..."}`.

- A zone is an electrical decision: a supply island, an isolated section, a connector bank, or a
  user-facing part that must sit at the edge (prefix `UI_`). It is not a cosmetic grouping.
- **Low-speed repeats are a layout problem, not a routing one.** Keys and indicator LEDs carry no
  timing constraint, so give them a regular pitch and a tidy grid instead of letting the router
  pull them apart. `groups` does this: mains are aligned on their own centres, peripherals hang off
  their own main, and the finished block moves as one rigid body. `pitch` (mil) sets the
  centre-to-centre spacing; leave it out to use the courtyard-derived minimum.
- **Confirm the arrangement with the user.** When a zone has several groups, ask before
  placement whether they line up in one row or in a matrix (and how many rows/columns for a
  keypad). Write the answer into `layout` / `cols` / `matrix` — do not leave it implicit.
- **Repeated front-panel parts get one group each.** Every button is its own group together with
  its pull-up/series resistor and debounce cap; every LED is its own group with its series
  resistor. `groups` lays each cluster out tightly, then lines the clusters up along the same
  edge at equal pitch, so keys end up in a tidy row instead of scattered.
- **Put the functional part first in a group.** The engine anchors the cluster on the first
  reference (the switch or LED), so list it before its passives.
- **A connector goes in the same zone as its companions.** Type-C with its CC resistors, ESD and
  bulk cap belongs in one `UI_` zone with `side` naming the edge it must face; splitting them
  puts the resistors somewhere else on the board.
- Every reference in the netlist belongs to exactly one zone (or one group); placement rejects
  unknown and duplicated references. Leftovers are merged into a neighbour with a warning — do
  not rely on that.
- A single-block board may skip it — say so explicitly in the plan instead of leaving it unclear.

## What to hand off

When the user suggests changes, update the affected blocks, calculations, and constraints. Present the complete revised proposal and repeat until confirmed. On clear confirmation, use that version as the design brief and proceed directly to schematic design.
