"""No broker calls. Existing execution and notification guards remain authoritative."""
import math


def reason(snapshot, stock, relative, peak):
    """Evaluate a previous close. The defensive branch never defers hard protection."""
    if relative <= .94:
        return "成本回撤6%"
    if peak >= 1.04 and relative <= peak * .95:
        return "盈利后从峰值回落5%"
    base = stock.get("base")
    soft = ""
    if base:
        if base["l"] >= .23:
            return "五日内大跌风险上升"
        if base["weak"] and base["p"] < .45 and base["m"] < 0:
            soft = "预期转负且跌破五日均线"
        elif (base["weak"] and snapshot["down"] and base["peer"] is not None
              and base["peer"] < .35):
            soft = "下行市联动转弱且跌破五日均线"
    if snapshot["route"] == "defensive":
        value, risk = stock["hold"], stock["downRisk"]
        if value <= -.005 or (value <= 0 and risk >= .30):
            return "继续持有下行风险上升"
        if risk >= .20 and (value <= -.002 or
                            (snapshot["cap"] == 1 and value <= 0 and relative < 1)):
            return "增量预期不足且下行风险升高"
    return soft


def holding(snapshot, position, row, previous_close):
    """Use recorded lots, matching the latest open lot cohort to historical closes."""
    if not snapshot or not row.get("sellable"):
        return None
    try:
        stock = snapshot["stocks"].get(row["code"])
        if not stock or abs(stock["close"] - previous_close) > .005:
            return None
        lots = [lot for lot in position["lots"] if lot["date"] <= snapshot["asof"]]
        if sum(int(lot["quantity"]) for lot in lots) != row["sellable"]:
            return None
        start, end = min(lot["date"] for lot in lots), max(lot["date"] for lot in lots)
        if stock["lastAction"] and start < stock["lastAction"]:
            return None
        cost = sum(float(lot["price"]) * int(lot["quantity"]) for lot in lots) / row["sellable"]
        if not math.isfinite(cost) or cost <= 0:
            return None
        peak = max([cost] + [px for day, px in stock["peaks"] if day >= end])
        decision = reason(snapshot, stock, stock["close"] / cost, peak / cost)
        return dict(asof=snapshot["asof"], route=snapshot["route"], five=snapshot["five"],
                    twenty=snapshot["twenty"], hold=stock["hold"], downRisk=stock["downRisk"],
                    reason=decision)
    except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None


def candidate_rows(snapshot, approved):
    """Only nomination. All fresh quote, industry, liquidity and timing checks still follow."""
    if not snapshot:
        return {}
    return {code: {"origin": "index-close-v1/" + snapshot["asof"], "wasPick": True,
                   "dailyRank": i, "dailyClose": snapshot["stocks"][code]["close"]}
            for i, code in enumerate(approved, 1)}
