# Changed files — investor-math check (last round)

Two files changed. Copy them over your project, preserving paths:

  server.py             — /arena/api/my-investments now returns a "quarterly"
                          estimate per investment (amortized for bonds; current
                          revenue × % ÷ 4 for RBF; None if the company/event was
                          deleted so revenue is unknown).
  templates/arena.html  — the "My Investments" home card now shows that quarterly
                          figure, so it matches every other investor view.

Nothing else changed this round. The two owner-facing Investors views were
already correct. 93 tests pass.
