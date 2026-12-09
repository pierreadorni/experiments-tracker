import math
from dataclasses import dataclass

from . import clock
from .config import QuotaConfig


@dataclass
class Decision:
    admitted: bool
    reason: str | None
    remaining: dict
    observed_at: float | None


PERMISSION_UNKNOWN = "ordinary subscription permission unknown"
PERMISSION_STALE = "ordinary subscription permission stale"
WINDOWS_UNKNOWN = "required quota windows unknown"
SNAPSHOT_STALE = "quota snapshot stale"
# Denials that only say the account was not read recently; a refresh may admit at once.
UNOBSERVED = frozenset({PERMISSION_UNKNOWN, PERMISSION_STALE, WINDOWS_UNKNOWN, SNAPSHOT_STALE})


def observed_denial(decision):
    """Whether a fresh quota reading refuses this turn, rather than no reading yet."""
    return not decision.admitted and decision.reason not in UNOBSERVED


def plenty(gate, decision):
    """Whether a weekly synthesis may draw on quota: well above the reserve, not merely admitted."""
    config = gate.config
    return (
        decision.admitted
        and decision.remaining.get("300", 0) >= max(50, config.five_hour_min_remaining + 10)
        and decision.remaining.get("10080", 0) >= max(50, config.weekly_min_remaining + 10)
    )


class QuotaGate:
    """Track freshness per window; sparse updates never erase or refresh an absent window."""

    def __init__(self, config: QuotaConfig):
        self.config = config
        self.windows = {}
        self.held = False
        self.ordinary_allowed = None
        self.permission_observed_at = None
        self.account_id = None
        self.policy_holds = {}

    def update(self, payload, now=None):
        now = clock.now() if now is None else now
        account = payload.get("accountId")
        if self.account_id and account and account != self.account_id:
            self.windows.clear()
            self.ordinary_allowed = None
            self.permission_observed_at = None
            self.policy_holds.clear()
        if account:
            self.account_id = account
        if "ordinaryUsageAllowed" in payload:
            self.ordinary_allowed = payload["ordinaryUsageAllowed"]
            self.permission_observed_at = now
        buckets = payload.get("rateLimitsByLimitId")
        if buckets is not None:
            bucket = buckets.get(self.config.bucket)
        else:
            bucket = payload.get("rateLimits")
            if bucket and bucket.get("limitId") not in (None, self.config.bucket):
                bucket = None
        if not bucket:
            return
        for key in ("primary", "secondary"):
            window = bucket.get(key)
            if not isinstance(window, dict):
                continue
            duration = window.get("windowDurationMins")
            used = window.get("usedPercent")
            if duration not in (300, 10080):
                continue
            if not isinstance(used, (int, float)) or isinstance(used, bool) or not math.isfinite(used):
                self.windows.pop(duration, None)
                continue
            if not 0 <= used <= 100:
                self.windows.pop(duration, None)
                continue
            self.windows[duration] = {**window, "observed_at": now}

    def decide(self, now=None):
        now = clock.now() if now is None else now
        remaining = {str(k): 100 - v["usedPercent"] for k, v in self.windows.items()}
        observed = min((w["observed_at"] for w in self.windows.values()), default=None)
        reason = None
        if self.ordinary_allowed is False:
            reason = "ordinary subscription usage unavailable"
        elif self.ordinary_allowed is not True:
            reason = PERMISSION_UNKNOWN
        elif now - self.permission_observed_at > self.config.snapshot_max_age_seconds:
            reason = PERMISSION_STALE
        elif not {300, 10080} <= self.windows.keys():
            reason = WINDOWS_UNKNOWN
        elif any(
            now - w["observed_at"] > self.config.snapshot_max_age_seconds for w in self.windows.values()
        ):
            reason = SNAPSHOT_STALE
        else:
            thresholds = (
                self.config.recovery_remaining
                if self.held
                else (self.config.five_hour_min_remaining, self.config.weekly_min_remaining)
            )
            if remaining["300"] < thresholds[0] or remaining["10080"] < thresholds[1]:
                reason = "subscription reserve reached"
        self.held = reason is not None
        return Decision(not self.held, reason, remaining, observed)

    def decide_policy(self, identity, five_hour, weekly, now=None):
        """Independent hysteresis for stricter policies, sharing immutable observations."""
        ordinary = self.decide(now)
        thresholds = (
            max(five_hour, self.config.five_hour_min_remaining),
            max(weekly, self.config.weekly_min_remaining),
        )
        if self.policy_holds.get(identity, False):
            thresholds = tuple(min(100, threshold + 5) for threshold in thresholds)
        reason = ordinary.reason
        if not reason and (
            ordinary.remaining.get("300", 0) < thresholds[0]
            or ordinary.remaining.get("10080", 0) < thresholds[1]
        ):
            reason = "autopilot subscription reserve reached"
        self.policy_holds[identity] = reason is not None
        return Decision(reason is None, reason, ordinary.remaining, ordinary.observed_at)
