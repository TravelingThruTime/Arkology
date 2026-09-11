# One-file Tribal Treaty page

`templates/tribes.html` is the complete Tribal Treaty browser page. Its layout, session bridge, and page behavior are embedded in that one HTML file; it does not load `tribes.css` or `tribes.js`.

The hardened framework still keeps `tribes.py`, because tribe membership, salaries, private media, role permissions, anonymous-comment limits, elections, and automatic election resolution must be enforced on the server. Combining those controls into HTML would make them editable by any visitor and would undo the hardening work.

The page is available at `/tribes` after a resident signs in through the Citizen Portal. The database is created as `tribes.db` in the application directory when the server starts. It is deliberately excluded from the delivery archive so the archive cannot contain resident data.
