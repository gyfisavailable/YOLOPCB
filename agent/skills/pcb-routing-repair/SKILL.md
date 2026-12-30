---
name: pcb-routing-repair
description: Route a placed PCB or selected nets, close remaining connections, and refine existing tracks. Verify the result with the active EDA tool’s connectivity checks and design rule check (DRC).
---

# PCB Routing and Repair

## When to use this skill

Use it for whole-board routing, selected nets, or local repairs. If the user asks to fix a few connections, start with the existing copper on those nets.

## What to check before routing

Read the placement handoff: fixed parts and copper, critical pad exits, tight channels, keepouts, and intended reference planes. For the target nets, compare the approved constraints with the active EDA’s effective net classes and local overrides, then check what the router will use. Verify layers, width, clearance, via diameter and drill, pair spacing, and length limits as applicable. Check the stackup for impedance-controlled nets. Flag constraints the adapter cannot transfer for inspection after import.

Save the synchronized revision, refill existing zones, and record unconnected items and individual DRC findings. If a rule change is authorized, record the change and recheck the pre-edit copper under the new rules before comparing candidates.

## How to route and repair

On this workbench `autoroute_board` runs the whole sequence below in one call (reset to the
layout baseline, two router passes, residual closure, ground pours). Treat the steps here as the
checklist for what it produced and for the repairs that remain.

1. **Reserve scarce paths first.** Prioritize constrained fanouts, differential-pair exits, sensitive signals, switching loops, and high-current paths according to the board. Establish their corridors and reference layers before routing ordinary signals in batches.
2. **Choose one routing route, not both.** `autoroute_board` is the whole-board option: it resets
   the board to its layout baseline (`v05_layout_baseline.kicad_pcb`, so any existing copper is
   discarded), runs the bundled router twice, closes residual opens and pours ground. Use it only
   on a bare placed board and only when the user accepts a whole-board rebuild. It is not a
   superset of the batch tools: after it finishes, the board still needs the residual DRC review
   below.
   Otherwise route in batches and read back each one: in bundled KiCad use KiCadRoutingTools
   (`route_kicad_tools`) with `differential` for pairs and `signal` for ordinary nets; in other
   EDAs use Freerouting through an adapter with DSN export, SES import, and board readback. Honor
   explicit router and net choices; keep manual cancellation available. After each batch or import,
   check the new copper, earlier critical routes, locks, and component positions. Never run
   `autoroute_board` after batch routing has started — it would reset the board.
3. **Classify residual opens.** Refill affected zones and group the current EDA report by net and endpoint type.

   | Finding | Action |
   |---|---|
   | Single-ended gap with a same-layer path | In the open KiCad editor, try `route_native_gap` on the reported endpoints, or `route_native_pads` for named pads. Refresh the report after each success. |
   | Same-layer attempt failed, or several gaps share one ordinary net | Confirm rollback of any failed attempt. Use single-net `repair` in KiCadRoutingTools to try layer changes and local rerouting with approved dimensions. |
   | Differential or length-constrained group | Repair the group together and recheck coupling, lengths, and reference layers. |
   | Zone or island connection | Locate the break at the pad, copper neck, or layer transition. Adjust the zone, stitching, or local trace where needed. |

4. **Inspect the resulting fill.** After track, via, or zone edits, refill and inspect pad connections, islands, narrow necks, and stitching-via spans and clearances near slots or edges. Follow critical signals over the filled reference plane and check the return path at layer changes.

## How to verify completion

Use the saved board readback and the active EDA’s connectivity and DRC reports.

- **Local repair:** Confirm the requested endpoints connect and their constraints hold. Compare findings item by item under the same rules. Check for new opens elsewhere and new routing violations. Report the target result alongside the remaining board-wide opens and DRC errors.
- **Whole board:** Create and fill any planes needed to close connections before checking opens. Verify differential pairs, length targets, high-current paths, and reference continuity. Hand finishing the saved revision, findings, and the full list of required pour nets and layers from the design. If the circuit intentionally uses routed returns throughout, state the electrical reason for omitting pours.

## When to hand work back

If no legal escape fits, identify the blocked pad and location for placement. Return incorrect pad assignments to schematic design. Report any required rule change or missing adapter operation. On cancellation or uncertain synchronization, stop writing and report the last confirmed board state.
