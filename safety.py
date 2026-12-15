"""Hard safety rules. A token must pass every rule or it is rejected.

Works on a RugCheck report (GET https://api.rugcheck.xyz/v1/tokens/{mint}/report).
Field names are read defensively because the report format can change.
"""
from __future__ import annotations

from typing import Any

from config import Settings

RISKY_EXTENSIONS = ("transferfee", "permanentdelegate", "transferhook", "pausable", "defaultaccountstate", "nontransferable")


def _active(value: Any) -> bool:
    """True if an extension value is actually switched on (not null/empty/false/zero)."""
    if value is None or value is False:
        return False
    if isinstance(value, dict):
        return any(_active(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_active(v) for v in value)
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in ("", "null", "none", "0", "false", "initialized")
    return bool(value)


def _find(obj: Any, key: str) -> list:
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower() == key.lower():
                found.append(v)
            found.extend(_find(v, key))
    elif isinstance(obj, list):
        for v in obj:
            found.extend(_find(v, key))
    return found


def risky_extensions(report: dict) -> list[str]:
    """Names of Token-2022 extensions that are really turned on and can hurt a buyer.
    Pump.fun coins list these fields with null values; null means OFF and is safe."""
    ext = report.get("token_extensions") or report.get("tokenExtensions")
    if not ext:
        return []
    if not isinstance(ext, dict):  # unknown format: be careful
        text = str(ext).lower()
        return [n for n in RISKY_EXTENSIONS if n in text and "null" not in text]
    risky = []
    for key, value in ext.items():
        k = key.lower()
        if not any(k.startswith(n) for n in RISKY_EXTENSIONS):
            continue
        if k.startswith("transferfee"):
            fees = [v for v in _find(value, "transferFeeBasisPoints") if isinstance(v, (int, float))]
            authority = _find(value, "transferFeeConfigAuthority")
            if any(f > 0 for f in fees) or any(_active(a) for a in authority):
                risky.append(key)
        elif k.startswith("defaultaccountstate"):
            if "frozen" in str(value).lower() or _find(value, "state") == [2]:
                risky.append(key)
        elif _active(value):
            risky.append(key)
    return risky


def _get(report: dict, key: str) -> Any:
    if key in report:
        return report.get(key)
    return (report.get("token") or {}).get(key)


def _pool_accounts(report: dict) -> set[str]:
    accounts: set[str] = set()
    for m in report.get("markets") or []:
        for k in ("pubkey", "liquidityAAccount", "liquidityBAccount", "liquidityA", "liquidityB"):
            v = m.get(k)
            if isinstance(v, str):
                accounts.add(v)
    return accounts


def top10_pct_excluding_pools(report: dict) -> float:
    pools = _pool_accounts(report)
    holders = []
    for h in report.get("topHolders") or []:
        if h.get("address") in pools or h.get("owner") in pools:
            continue
        holders.append(float(h.get("pct") or 0))
    holders.sort(reverse=True)
    return sum(holders[:10])


def max_lp_locked_pct(report: dict) -> float:
    best = 0.0
    for m in report.get("markets") or []:
        lp = m.get("lp") or {}
        best = max(best, float(lp.get("lpLockedPct") or 0))
    return best


def evaluate(report: dict, s: Settings) -> tuple[bool, list[str]]:
    """Return (passed, reasons_for_rejection)."""
    reasons: list[str] = []

    if not report:
        return False, ["no safety report"]

    if report.get("rugged"):
        reasons.append("flagged as rugged")

    if _get(report, "mintAuthority"):
        reasons.append("mint authority still active")
    if _get(report, "freezeAuthority"):
        reasons.append("freeze authority still active")

    for name in risky_extensions(report):
        reasons.append(f"risky token extension: {name}")

    for r in report.get("risks") or []:
        if str(r.get("level", "")).lower() == "danger":
            reasons.append(f"danger: {r.get('name', 'unknown risk')}")

    top10 = top10_pct_excluding_pools(report)
    if top10 > s.max_top10_pct:
        reasons.append(f"top 10 holders own {top10:.1f}% (max {s.max_top10_pct:.0f}%)")

    lp = max_lp_locked_pct(report)
    if lp < s.min_lp_locked_pct:
        reasons.append(f"LP locked/burned {lp:.0f}% (min {s.min_lp_locked_pct:.0f}%)")

    insiders = int(report.get("graphInsidersDetected") or 0)
    if insiders > s.max_insider_networks:
        reasons.append(f"{insiders} insider wallet network(s) detected")

    return (not reasons), reasons
