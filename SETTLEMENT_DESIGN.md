# Arkology Payment Settlement — Design (v1, for review)

Status: **design only, not built.** Real BCH; keys held by operator; whole service designed before any coding. This document is meant to be reviewed (ideally by the same reviewer who found S1–S11) before implementation.

Guiding rule, repeated everywhere below: **the browser never authorizes a ledger write.** The server issues a demand, the server watches the chain, the server credits the ledger. The client only *displays*.

---

## 1. The core problem to solve

Today every obligation (tax, bond, project, coin trade, series) points people at a **static receiving address**. If two residents both owe tax and both send BCH to the same community address, the server cannot tell whose payment is whose — so it either credits nobody safely, or (as before) credits whoever clicks "I paid." That was vulnerabilities S3, S5, and S7.

Settlement is fundamentally about **binding one specific on-chain payment to one specific obligation, exactly once.** Everything below serves that one sentence.

---

## 2. The one decision you must make first: how to bind a payment to an invoice

There are three ways. Pick one now; the whole build depends on it.

### Option A — Unique address per invoice (HD wallet) — RECOMMENDED
Your wallet's master key derives a fresh, never-reused BCH address for every invoice (BIP44 path `m/44'/145'/0'/0/N`). Resident #12's June tax invoice gets address `...aaa`; #30's gets `...bbb`. Any payment arriving at `...aaa` is unambiguously #12's June tax.

- **Requires:** your wallet is a standard HD (seed-phrase) wallet and you can export the **xpub** (extended *public* key). The xpub lets the *server* derive receiving addresses **without ever holding the private key.** Private key stays offline with you.
- **Pro:** cleanest binding, industry-standard, no amount collisions, private key never touches the server.
- **Con:** you must be able to sweep/track funds across many derived addresses (any standard HD wallet like Electron Cash does this automatically).

### Option B — Unique amount per invoice
Everyone pays the same address, but each invoice gets a unique amount (e.g. base tax + a few random satoshis: 1.0000**4137** BCH). The server matches by exact amount.

- **Pro:** works with a single static address; no xpub needed.
- **Con:** fragile — two invoices can collide, amounts must never repeat while pending, and a payer who rounds the amount breaks it. Not recommended for anything long-lived.

### Option C — Payment protocol / memo tagging
Not viable here without wallet cooperation from every payer. Ignore.

**My recommendation: Option A**, using your xpub. It is the only one that scales and keeps the private key off the server. The rest of this design assumes Option A. If you cannot export an xpub, tell me and we redesign around Option B with its limits made explicit.

> Decision needed from you: **Can you export the xpub (extended public key) from your BCH wallet?** (In Electron Cash: Wallet → Information → Master Public Key.) If yes → Option A. If no → we discuss B.

---

## 3. Architecture (what gets built)

One shared module — `ark_settlement.py` — that ALL obligation types use. Not five separate payment paths (that duplication is how S4/S8 happened). One invoice table, one verifier, one settlement function.

```
  Obligation (tax / bond / project / coin / series)
        │  create_invoice(kind, ref_id, resident, amount_usd)
        ▼
  ┌─────────────────┐   derive address from xpub at next index
  │  invoices table │◄──────────────────────────────────────────
  └─────────────────┘
        │  invoice shown to payer (address + exact amount + expiry + QR)
        ▼
  payer sends BCH from their own wallet
        │
        ▼
  ┌──────────────────────────┐   background watcher polls the chain
  │  chain verifier (poller) │   for each pending invoice's address
  └──────────────────────────┘
        │  a confirmed payment ≥ amount, N confirmations, not already spent-registered
        ▼
  ┌──────────────────────────┐   ONE atomic DB transaction:
  │  settle(invoice)         │   - record output in spent_outputs (unique)
  │                          │   - mark invoice PAID
  │                          │   - apply the obligation effect (clear tax / issue bond / …)
  └──────────────────────────┘
```

---

## 4. Data model

### `invoices`
| column | meaning |
|---|---|
| `id` | invoice id (internal) |
| `kind` | 'tax' \| 'bond' \| 'project' \| 'coin' \| 'series' |
| `ref_id` | the obligation this pays (e.g. the bond purchase row) |
| `resident_id` | who owes it |
| `amount_sat` | exact amount owed, in **integer satoshis** (never floats for money) |
| `address` | derived receiving address (unique) |
| `deriv_index` | HD index used, so it's never reused |
| `status` | 'pending' \| 'paid' \| 'expired' \| 'cancelled' |
| `created_at`, `expires_at` | issue + expiry time (e.g. 30 min) |
| `paid_txid`, `paid_vout` | which on-chain output settled it |
| `confirmations_seen` | for display |

Unique constraints: `address` unique, `deriv_index` unique, and `(kind, ref_id)` unique **while pending/paid** (one live invoice per obligation).

### `spent_outputs`  (the replay-prevention registry — this kills S7)
| column | meaning |
|---|---|
| `txid` | transaction id |
| `vout` | output index within that tx |
| `invoice_id` | which invoice consumed it |
PRIMARY KEY `(txid, vout)` — a given on-chain output can be credited **once, ever.**

### `settlement_audit`
Append-only log: every invoice creation, every payment seen, every settlement, every rejection, with timestamps. Immutable history so you can reconcile later.

---

## 5. The rules that make it safe (each maps to a past bug)

1. **Amounts in integer satoshis, never floating point.** (Prevents rounding/precision exploits — relates to S8's non-finite quantity bug.)
2. **Amount owed is computed on the SERVER** from the tax formula / bond rate table / order price. The client never sends the price or rate. (Kills S5's "caller-controlled rate_pct".)
3. **Confirmations required** (recommend **≥ 2** for small sums, more for large) before settling. No zero-conf credit.
4. **Each output settled once** via `spent_outputs`. (Kills S7 replay.)
5. **Settlement is one atomic DB transaction** (`BEGIN IMMEDIATE` … `COMMIT`) covering spent-output insert + invoice-paid + obligation effect. If any step fails, all roll back. (Prevents partial credits like S3/S4.)
6. **Object-level authorization**: an invoice belongs to one resident/corp; confirming a payout or trade re-checks that the obligation actually belongs to the authenticated party. (Kills S4 cross-corp and S8 mis-binding.)
7. **Overpayment / underpayment handling is explicit**: underpaid = stays pending until topped up or expires; overpaid = settle the obligation and log a credit/refund entry for manual handling. No silent loss.
8. **Idempotency**: the watcher can run repeatedly and re-see the same payment without double-crediting (guaranteed by rule 4).

---

## 6. Chain verification — how the server checks

- A **background watcher thread** (or scheduled task) polls a BCH explorer API for each pending invoice's address: list transactions, find outputs paying `amount_sat`, check confirmation count.
- Use **at least two independent explorers** and require agreement, so one API being wrong or down can't cause a false credit. (Your existing code already knows two: blockchain.info haskoin + btc.com.)
- Never call an explorer URL built from a client-controlled `Host` header. (Kills the S7 host-redirection variant — the old code built its internal verify URL from `request.host_url`.)
- The watcher is the ONLY thing that flips an invoice to `paid`. There is deliberately **no endpoint** a client can call to assert payment.

---

## 7. What the admin panel actually gets (the answer to "is it a button?")

Small, read-mostly UI — configuration and oversight, never "mark as paid":

- **Wallet config**: paste the xpub once; set confirmations-required and invoice-expiry minutes.
- **Settlement dashboard**: list of invoices (pending / paid / expired), each showing address, amount, age, confirmations seen. Read-only.
- **Reconciliation report** (see §8): existing records vs. chain.
- **Manual controls, tightly limited**: cancel/expire a stuck pending invoice; flag an overpayment for refund. These change *invoice* state, never directly the money ledger, and every action is logged with the admin's identity.

There is intentionally **no "confirm payment" button.** If a human could click to credit money, so could an attacker.

---

## 8. The uncomfortable prerequisite: reconciling existing records

Because the OLD system credited payments without verification, **your current data may show obligations as paid that were never actually paid on-chain** (and possibly vice-versa). Before turning settlement on for real money, we should:

1. Export every existing "paid" record (tax cleared, bonds issued, holdings credited).
2. For each, check whether a matching real payment exists on-chain to your wallet.
3. Produce a report: *confirmed real*, *no on-chain evidence*, *ambiguous*.
4. You decide, per category, how to treat the unverifiable ones.

This is not optional if the historical numbers are going to be trusted. It can be done as its own step (it doesn't require the full settlement service first).

---

## 9. Build order (proposed)

1. **This design reviewed & the Option-A/B decision made.** ← we are here
2. `ark_settlement.py`: invoice model, xpub address derivation, spent-output registry, atomic settle — with a **testnet / mock-chain harness** so it's fully tested without risking real BCH.
3. Wire ONE obligation type end-to-end (recommend **tax** — simplest, server computes the amount). Prove the whole loop on testnet.
4. Independent review of steps 2–3 (Astra) before any mainnet use.
5. Reconciliation report on your existing data.
6. Roll the remaining obligation types (bond, project, coin, series) onto the same service, one at a time, each reviewed.
7. Only then remove the "payments paused" message, one flow at a time.

---

## 10. What I need from you to proceed

1. **The xpub decision** (§2): can you export an extended *public* key? This is the gating question.
2. **Confirmations threshold** you're comfortable with (default 2).
3. **Invoice expiry** window (default 30 min).
4. Confirmation that we build & test on **testnet first** even though the goal is real BCH — I strongly recommend this and would push back on skipping it.

Nothing in this design puts the private key on the server. If any future step seems to require that, stop — it's a sign something is wrong.
