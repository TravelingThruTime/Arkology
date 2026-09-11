# Arena update — auction ordering + admin reorder

Full suite: 82 tests, all passing.

## Two orderings, matching how the event actually runs
1. BEFORE the event — the admin arranges the approved-company lineup by hand
   with Up/Down (↑ ↓) buttons on the Events tab. Admin-only.
2. DURING the event — auctions sort by the order the admin STARTED them
   (auction start time). Not-yet-started companies follow, in the admin's manual
   lineup order.

Concretely, the Auctions/Events lists now sort by:
   (started auctions, by start_ts) THEN (not-yet-started, by manual sort_order, then id)
So a company jumps to its live position the moment its clock starts, in the exact
sequence the admin presses Start.

## Up/Down buttons (Events tab)
- Shown only to the event admin, only on approved companies, only before that
  company's auction has started (once started, its position is fixed by start
  time and the arrows disappear).
- Buttons stop propagation so tapping them doesn't open the company sheet.
- Endpoint: POST /arena/api/companies/<id>/reorder  {dir:'up'|'down'}
  - admin-only (403 otherwise); swaps with the adjacent approved company;
    normalizes sort_order first so legacy rows (all 0) become well-defined.

## Server changes
- arena_companies gained sort_order (auto-migrated). Set on approval to append
  to the end of the current approved lineup.
- Event detail sorts companies by the composite key above.
- Serializer exposes sort_order.

## Verified
Approval → submission order; admin Up/Down rearranges; non-admin blocked (403);
starting auctions out of lineup order puts them first in start order, with the
rest trailing in manual order.
