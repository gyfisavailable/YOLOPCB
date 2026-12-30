---
name: pcb-schematic-design
description: Draw or revise a schematic in compact functional blocks. Verify the rendered signal paths, pin connectivity, and footprint assignments before PCB placement.
---

# Schematic Design

## When to use this skill

Start from the confirmed circuit plan. For a local revision, read the existing sheets and preserve references, wiring, and layout outside the affected blocks.

## What to establish first

Derive a short connectivity checklist from the plan and the exact part variants’ datasheets. Identify expected endpoints by reference and pin number for supplies, returns, support circuits, and interfaces between blocks. Include exposed pads, separate power units, connector numbering, and required strap states where applicable. A small design can use a table.

Before assigning coordinates, sketch the sheet by electrical function. For each block, identify its main IC or connector, the parts it needs to work, and the signals it exchanges with its neighbors. A simple pass-through can be one block.

Reuse the proposal's PDF or link; search for the manufacturer's manual if missing. Match the exact package column in the pin table to the EDA symbol pin numbers and footprint pads. Keep the source and page in the handoff. If extraction scrambles a table, check the numbered pin diagram or another manufacturer document; leave ambiguous pins unresolved until verified.

## How this workbench draws it

The netlist is the design source here, not the drawing. `build_schematic` regenerates the
whole sheet from the netlist (symbol lookup, A4 placement, per-pin net labels, NC marks,
PWR_FLAGs) and then exports a netlist back out to prove the two agree. Run it instead of
placing symbols by hand; hand edits to the sheet are lost on the next rebuild. Fix
disagreements in the netlist, not in the drawing.

## How to draw the circuit

1. **Arrange the blocks.** Follow the main signal path from input to output, usually left to right. Place closely coupled blocks side by side, with interfaces facing where the pinout allows. Size each region to its circuit. Leave spare space at the page edges. Align repeated channels in rows or columns with the same orientation and signal order.
2. **Build each block from its pins outward.** Place the main symbol first. Put the crystal and load capacitors beside the oscillator pins, a feedback divider beside FB, and local decoupling beside the supply pins it serves. Leave room for fields and wire bends. Keep gaps inside a circuit smaller than the empty band separating it from the next block.
3. **Make local paths visible.** Join nearby pins with short orthogonal wires and draw feedback loops continuously. On a two-connector pass-through, face the connectors toward each other, wire corresponding pins across, and name each signal once. Use power symbols for shared rails, matching labels for distant signals, and named ports across sheets. Verify label scope and endpoints.
4. **Make sections easy to find.** Give each major region on a multi-block sheet one short functional heading in a consistent position. Use thin non-electrical dividers where the drawing tools support them, or aligned edges and clear gaps. Keep normal field and label sizes, reserve the title block, and annotate only what the circuit cannot show. Move a block to a named child sheet if it still will not fit legibly, and show its interfaces on the parent.
5. Assign unique references, values, and matching footprints. Check polarity and symbol pin numbers against package pad numbers. Mark intentionally unused pins only where the datasheet permits it.

## How to verify completion

Save the schematic and check the saved revision in three ways:

- **Connectivity.** Compare the EDA netlist with the expected pin endpoints, first within blocks and then across interfaces. Inspect missing or extra endpoints, unintended net merges, and swapped signals.
- **Electrical rules and packaging.** Run ERC and check pin-to-pad assignments for the selected variants. Record accepted exceptions and unresolved blockers separately.
- **Readability.** Render each saved sheet. At fit-to-page, locate the input, main circuit, outputs, and block boundaries. At print size, trace a complete signal path and its local support connections. If nearby pins in one block require hunting for matching labels, or a support part sits alone beyond a wide gap, bring them together and wire them directly. Check junction dots and label anchors. Keep references and values clear of each other, pins, and wires, especially on rotated symbols. Render the revised sheet and recheck the netlist endpoints.

Repair discrepancies locally, save, and repeat the affected checks. If a fix requires changing the approved circuit plan, return the proposed revision for confirmation.

## What to hand off

Once verified, proceed directly to PCB placement with the saved revision and a short handoff for board synchronization. Identify board-mounted parts and footprints, verified nets, intentional open pins, and ERC exceptions. Tie placement and routing constraints to actual references, pins, or nets and explain why they matter (for example, which supply pin C7 decouples and which return path must stay short).
