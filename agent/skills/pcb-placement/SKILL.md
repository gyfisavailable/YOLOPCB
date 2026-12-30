---
name: pcb-placement
description: Turn a verified schematic into a synchronized PCB ready for routing. Set up the board, place functional blocks, or refine placement on an existing board.
---

# PCB Placement

## When to use this skill

Normally start with the schematic handoff. For a local move on an existing board, read its current placement, locks, and affected copper, then work within the requested area. For a setup-only request, finish after checking that change.

## What to establish first

Read the saved schematic revision, footprint assignments, and pin-specific constraints. Create the PCB if missing, or update the existing board using the active EDA. Inspect proposed removals and replacements before applying the update. Read back references, footprints, and pad nets against the schematic; resolve mapping errors before placing the affected parts.

Establish the closed outline, cutouts, mounting holes, keepouts, and fixed connector positions from the mechanical requirements. Read back dimensions and layer order. Apply the approved stackup, fabrication minima, and net classes needed for this board.

## How to place components

On this workbench zones come from the circuit plan (`zones.json`, written during planning). If the
board has several functional blocks and no zones file exists, do not settle for the engine's
per-part fallback — hand back to the planning stage and write the zones first.
Hand off when the check passes, then stop: the workbench pauses here and waits for the user.
Summarise the zones, the pitch of repeated parts, and anything you froze with `keep`; ask them to
reply "继续" to start routing, or to describe what to change. Any other reply comes back to this
stage as a rework instruction — routing will not start until they confirm.

On this workbench a whole-board placement is produced by the `optimize_layout` tool; the passes
below describe what that engine does and what must be checked afterwards. Only move individual
footprints by hand for local refinements the engine cannot express.

1. **Identify functional blocks.** Group parts that share a local current loop, serve a particular pin, or depend on the same mechanical or signal entry point. Start with schematic blocks, then follow actual connections. For example, assign a bypass capacitor on a shared supply to the IC supply pin it serves. For each block, identify its anchor, member references, local constraints, and critical connections to other blocks.
2. **First pass: rough in the blocks.** Fix connectors, holes, and user-locked parts. Reserve space along the signal and power paths, accounting for mating direction, noise separation, and routing corridors. At this point the block locations are provisional.
3. **Place parts within each block.** Orient the main device using its actual pad map. Place the most constrained support parts first: minimize the supply-pin–capacitor–return loop, place the crystal at its oscillator pins, and keep feedback away from switching nodes. Place flexible parts in the remaining space. Inspect the critical pad escapes and keep viable local arrangements together.
4. **Second pass: refine the blocks.** For a whole-board rebuild, the workbench's `optimize_layout` tool runs this engine end to end (headers first, then functional blocks, pad-level legalising and a fitted outline). Because it places connectors itself, do not hand-place headers first and then call it, and pass `keep` for anything it must not move; afterwards read the board back and check clearances, locks and the outline it produced.
   With pad positions established, try translating or rotating movable blocks as units. Check whether critical endpoints face a usable channel and whether buses, pairs, or power paths compete for the same exit. Among feasible alternatives, compare pad-to-pad airwire length and crossings. Prefer a local adjustment when one footprint blocks an otherwise usable channel.

## How to verify completion

Save the board and read back positions, rotations, sides, and locks. Before handing it to routing, check:

- **Mechanical fit.** Check footprint overlaps, keepouts, mounting clearance, height limits, and board edges. Inspect connector access and verify intentional overhangs against the mechanical requirements.
- **Critical circuits.** In the board view, trace each placement constraint from the schematic handoff to its actual pads. Inspect the available current and return paths, including decoupling, switching, clock, and reference circuits where present.
- **Routability.** Inspect the densest pad field and narrowest corridor against the approved trace, spacing, and via dimensions. Identify a plausible escape for each critical net or pair and its intended reference layer. Record return paths that need verification after routing and copper fill.

Report expected unrouted connections separately from placement violations. Check existing copper after moving a routed part. Fix blockers locally and repeat the affected checks; document accepted exceptions.

## What to hand off

Hand off the verified board revision, fixed references, and critical nets with their intended exits, corridors, and constraints. Flag tight spots and what routing must verify there. If a placement blocker remains, give its reference, location, and cause. Return pin-mapping errors to schematic design and surface mechanical conflicts before changing fixed dimensions.
