# Arena update — products, prices, PDF, description limit

Full suite: 82 tests, all passing.

## New corporation fields (submit + edit)
- Product 1/2/3 and Price 1/2/3. Product 1 + Price 1 are the mains; 2 and 3 are
  optional. Prices are free text (so "$9.99", "$19/mo", etc. all work).
- PDF attachment, 10MB limit, PDF-only. Shown as a "View PDF" link on the
  company detail sheet. In edit, you can Replace the PDF (old file is deleted).
- Description limit reduced to 1800 characters (was 3000), enforced on the
  textarea AND server-side (truncated) on both submit and edit.

Company detail now shows a Products table and the PDF link. The manage/edit
sheet shows all product/price fields and the current PDF (with a link).

## Auction ordering — unchanged (as requested)
Auctions on the Auctions tab are listed by company submission order (stable
ORDER BY id). You asked to keep the current behavior, so nothing changed there.
(For precision: it's submission order, which is stable — not literally the order
the admin pressed Start. If you ever want start-order instead, that's a small
change; say the word.)

## Server changes
- arena_companies gained columns: product1..3, price1..3, pdf (auto-migrated).
- Submit endpoint accepts the products/prices + a pdf file (≤10MB, .pdf only),
  and caps descr at 1800.
- Edit endpoint (PUT) now accepts EITHER JSON (text edits) OR multipart (when
  replacing the PDF), handles products/prices, and caps descr at 1800.
- Serializer exposes `products:[{name,price}×3]` and `pdf`.

## Unchanged safety posture
Purchase verification is still the separate concern documented previously: BTC
auto-verifies on-chain; BCH/USD record as unverified. Nothing here changes that.
