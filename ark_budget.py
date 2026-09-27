"""Benefits are budget-scaled before taxes are deducted. No payment side effects."""
import math

def adjusted_balance(benefits, taxes, multiplier):
    values = tuple(float(v) for v in (benefits, taxes, multiplier))
    if any(not math.isfinite(v) or v < 0 for v in values):
        raise ValueError('Benefits, taxes and multiplier must be finite and nonnegative.')
    benefits, taxes, multiplier = values
    return round(benefits * multiplier - taxes, 2)

def breakdown_totals(bd):
    return (sum(float(bd.get(k) or 0) for k in ('ubi','mat','marr','mort','dis','dep')),
            sum(float(bd.get(k) or 0) for k in ('ct','sun','prop','wt','charity','pub')))

def result_balance(result, multiplier):
    benefits = sum(float(result.get(k) or 0) for k in ('ubi','maternity','marriage_bonus','mort_assist','disability_pay','deputy_pay'))
    taxes = sum(float(result.get(k) or 0) for k in ('child_tax','sunlight_tax','prop_tax','wealth_tax','charity_tax','public_projects_tax'))
    return adjusted_balance(benefits, taxes, multiplier)

def solve_multiplier(pairs, available, scaled_budgets=(), expected_tax_pairs=()):
    """Largest six-decimal multiplier <=1 covered by available funds.

    Cash budgets do not spend uncollected taxes. Forecasts can explicitly supply
    expected_tax_pairs to include forecast tax receipts at the same multiplier.
    Each pair is (gross benefits, full taxes). Respect per-recipient rounding.
    """
    pairs, scaled_budgets, expected_tax_pairs = list(pairs), list(scaled_budgets), list(expected_tax_pairs)
    available = max(0, float(available))
    def affordable(m):
        costs = sum(max(0, adjusted_balance(b,t,m)) for b,t in pairs)
        costs += sum(round(float(b)*m,2) for b in scaled_budgets)
        receipts = sum(max(0,-adjusted_balance(b,t,m)) for b,t in expected_tax_pairs)
        return round(costs-receipts,2) <= round(available,2)
    low, high = 0, 1000000
    while low < high:
        mid = (low+high+1)//2
        if affordable(mid/1000000): low = mid
        else: high = mid-1
    return low/1000000
