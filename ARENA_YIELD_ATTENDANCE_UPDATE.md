# RBF yield and attendance update

Built from the supplied Arkology Arena auction.zip.

RBF configuration now uses starting annual yield %, a yield increment in percentage
points per tick, and maximum annual yield %. Price per $1,000 of annual revenue is
100000 / yield_percent. At 3%, this is $33,333.33. For $5 million in company revenue,
the purchased $1,000/year share is 0.02% of revenue. Prices and yields refresh together
on every visible clock tick, and purchase calculations use the same server formula.
The payout cap remains separate from annual revenue yield.

Existing price-based auctions retain their original pricing and purchase records.
New RBF configurations default to 3% starting yield, 0.25 percentage points per tick,
and a 24% maximum. Saving an old ready auction through the new form switches it to
yield-based pricing using the displayed values.

Event search matches venue, city, date/time and organizer. Attending events are listed
first. Not Attending asks “Hide this event?” with Yes/No choices. Hidden events are
hidden only for that account; Show hidden events allows the user to attend again.
Choices persist in arena.db. The Manage tab shows attendee count, summed annual
investment budgets, and the average across all attendees, including zero budgets.
Only the event administrator and owners of companies at that event receive these
aggregate figures. Budgets are estimates, not investment commitments.

Installation: stop the Registry server, copy this application's files into the
existing Arkology folder, then restart through ARK.bat. The new attendance table and
pricing-mode column are added automatically. Keep existing databases and Bulk Data.

Validation: new API tests cover calculations, purchase terms, clock limits, legacy
pricing, attendance persistence, ordering, permissions, totals and invalid inputs.
Browser tests cover search, attending-first order, both hide-confirmation choices,
reload persistence, totals, yield inputs, a 3%-to-4% tick and the purchase preview.
All test data is synthetic. No real payment or live database was used.
