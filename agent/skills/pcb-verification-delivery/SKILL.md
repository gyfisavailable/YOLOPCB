---
name: pcb-verification-delivery
description: Finish a routed PCB, fill and inspect its copper planes, and verify the saved board against its schematic.
---

# Copper Pour and Final PCB Check

## When to use this skill

Start after routing passes or when asked to finish an existing routed board.

## What to establish first

Compare the saved layer stack to the confirmed design. If a required reference plane or impedance target cannot be realized on that stack, return the discrepancy to placement or reopen the plan for approval. Identify the actual net and layer of every intended pour, including keepouts and return paths. For older handoffs, recover these requirements from the approved design.

## How to check

On this workbench the ground pours come from `autoroute_board`; the checks below are what to
verify on the board it produced, plus any missing pour you add yourself.

Inspect existing zones and create missing ground or power pours along the usable outline, respecting cutouts and isolation. A board routed by `autoroute_board` already carries its ground pours — query the zones first and only add what is missing, never stack a second pour on the same net and layer. Refill and save. In KiCad use `query_zones`, `add_copper_pour` and `refill_zones`. Inspect pad thermals, islands, narrow necks, critical return paths and layer transitions. Check board edges, pin 1, polarity marks and silkscreen legibility; fix local issues and refill after copper changes.

## How to verify completion

Read back the saved fill on each intended net and layer. Submit the final check on that revision; require zero DRC errors, opens and schematic mismatches. Return routing or placement blockers to the responsible stage.

## What to report

Report filled nets and layers (or the design reason for no pour), final check results and remaining warnings.
