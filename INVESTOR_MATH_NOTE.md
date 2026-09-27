# Investor-page math — checked and aligned

You asked me to verify the Investors pages match the other pages. Result:

- The two owner-facing Investors views (in-event "Investors" button and the home
  "My Companies · Investors") were ALREADY correct — they use the shared
  amortized bond quarterly and the shared RBF quarterly, so they matched the
  auction and portfolio pages. Verified: bond $2,500 @ 5% = $79.80/qtr; RBF
  $2,500 in a $5M company @ $500/$1,000-rev = $1,250/qtr — identical on every
  page.

- One gap fixed: the investor's OWN "My Investments" card on the home screen
  showed terms + amount but NOT a quarterly estimate. Added it, using the same
  formulas (amortized for bonds; revenue × % ÷ 4 for RBF, from the live company
  when it still exists; if the company/event was deleted, RBF shows "qtr depends
  on revenue" rather than a wrong number).

Every investor-facing view now shows the same quarterly figure. 93 tests pass.
