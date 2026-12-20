"""The confirm-start-SoC prompt, as plain data: the question notify.py
sends when a Smart charge can't start for want of a trustworthy reading,
and the parsing of the answer coordinator.py receives back.

Zero Home Assistant imports, like core.py, so both halves are unit-tested
without HA installed. The HA plumbing around them (sending the push,
listening for the companion app's action event, rejecting an answer for a
window that has closed) stays in notify.py and coordinator.py.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from .const import SOC_ACTION_CONFIRM, SOC_ACTION_END, SOC_ACTION_SET


def soc_prompt(
    data: Any, entry_id: str, last_at_hhmm: Optional[str], *, charging: bool = False
) -> Optional[dict[str, Any]]:
    """The question behind two pushes: charge_not_started ("is it still X%?"
    when a last value exists, "what is it?" when none does), and, with
    `charging`, a stale charge_started -- a Smart charge running on an
    estimate that may not know about driving since, asking whether it holds.
    Pure (no hass) so its payload is unit-testable.

    Action ids carry the entry and the window (const.SOC_ACTION_*); the
    coordinator ignores an answer for any other window. "Confirm" is only
    offered with a value to confirm. The typed reply uses the companion
    app's `behavior: textInput`, answered as `reply_text`.
    """
    window_id = data.get("window_id")
    if window_id is None:
        return None
    last_soc = data.get("last_soc")
    target = data.get("target_soc")
    target_txt = f"{target:g}%" if isinstance(target, (int, float)) else "target"
    suffix = f"|{entry_id}|{window_id}"
    actions: list[dict[str, Any]] = []
    when = f" at {last_at_hhmm}" if last_at_hhmm else ""
    if charging and last_soc is not None:
        head = (
            f"Charging started from an estimate of {last_soc:g}%"
            + (f" (last reading{when})" if when else "")
            + f", which may not include driving since. It will stop at {target_txt}."
        )
        ask = f"Still {last_soc:g}%? Confirm, or reply with what the car shows now."
        fix = "If that's wrong, set 'Current SoC' on the dashboard to what the car shows now."
        actions.append({"action": SOC_ACTION_CONFIRM + suffix, "title": f"Yes, {last_soc:g}%"})
    elif last_soc is not None and data.get("reason") == "estimate_stale":
        head = (
            f"Not charging: the estimate is {last_soc:g}%"
            + (f" (last reading{when})" if when else "")
            + f", already at {target_txt}, but that reading may not include driving since."
        )
        ask = "If the car was driven since, reply with what it shows now to charge."
        fix = "If the car was driven since, set 'Current SoC' on the dashboard to what it shows now."
    elif last_soc is not None:
        why = {
            "source_unreachable": "The car's data source is unreachable",
            "reading_predates_last_charge": "The last reading is older than the last charge",
        }.get(data.get("reason"), "No fresh state-of-charge reading")
        head = f"{why}. Last reading: {last_soc:g}%{when}."
        ask = (
            f"Still {last_soc:g}%? Confirm to charge to {target_txt}, "
            "or reply with the current state of charge."
        )
        fix = f"Set 'Current SoC' on the dashboard to charge to {target_txt}."
        actions.append({"action": SOC_ACTION_CONFIRM + suffix, "title": f"Yes, {last_soc:g}%"})
    else:
        head = "No state-of-charge reading."
        ask = f"Reply with the current state of charge to charge to {target_txt}."
        fix = f"Set 'Current SoC' on the dashboard to charge to {target_txt}."
    actions.append(
        {
            "action": SOC_ACTION_SET + suffix,
            "title": "Enter SoC",
            "behavior": "textInput",
            "textInputButtonTitle": "Charge",
            "textInputPlaceholder": "e.g. 55",
        }
    )
    return {
        "message": f"{head} {ask}",
        "actions": actions,
        "message_no_actions": f"{head} {fix}",
    }


def end_soc_prompt(data: Any, entry_id: str) -> dict[str, Any]:
    """The end-of-charge question (learn.py, EVENT_END_SOC_REQUESTED): the
    charge started from a typed-in level and nothing reported where it
    ended. Only a typed answer -- the car's own number -- is offered: a
    "yes" to the estimate would teach the estimate what it already thinks.
    """
    window_id = data.get("window_id") or "-"
    estimate = data.get("projected_soc")
    head = (
        f"Charge window closed. The estimate is {estimate:g}%."
        if isinstance(estimate, (int, float))
        else "Charge window closed."
    )
    ask = "What does the car show? Your answer teaches the charge efficiency."
    return {
        "message": f"{head} {ask}",
        "actions": [
            {
                "action": f"{SOC_ACTION_END}|{entry_id}|{window_id}",
                "title": "Enter SoC",
                "behavior": "textInput",
                "textInputButtonTitle": "Save",
                "textInputPlaceholder": "e.g. 52",
            }
        ],
        "message_no_actions": (
            f"{head} What does the car show? (No reply buttons on this notification target, "
            "so it can't be answered here.)"
        ),
    }


def parse_soc_reply(value: Any) -> Optional[float]:
    """A typed reply ("62", "62%", " 62,5 ") -> 62.0, or None if it isn't
    a state of charge. Free function so it is testable without HA."""
    if not isinstance(value, str):
        return None
    text = value.strip().rstrip("%").strip().replace(",", ".")
    try:
        soc = float(text)
    except ValueError:
        return None
    if not 0.0 <= soc <= 100.0:
        return None
    return soc


def parse_soc_action(action: Any) -> Optional[tuple[str, str, str]]:
    """A companion-app action id -> (prefix, entry_id, window_id), or None
    if it isn't one of ours. The inverse of the ids soc_prompt() builds."""
    if not isinstance(action, str):
        return None
    prefix, _, rest = action.partition("|")
    if prefix not in (SOC_ACTION_CONFIRM, SOC_ACTION_SET, SOC_ACTION_END):
        return None
    entry_id, _, window_id = rest.partition("|")
    if not entry_id or not window_id:
        return None
    return prefix, entry_id, window_id


def confirm_reading_at(
    now: datetime,
    *,
    charging: bool,
    charge_started_at: Optional[datetime],
    window_open_at: datetime,
) -> datetime:
    """When a "Yes, still X%" was true.

    With a charge running on the last reading (the charge-started push
    asks), "still X%" vouches for X when the question was asked -- the
    charge starting, or the window opening if that came later -- not when
    the button was tapped half an hour into charging. Recording
    it at the tap would back-solve a start lower than X and charge past
    target. With nothing running, it is simply true now.
    """
    if not charging or charge_started_at is None:
        return now
    return min(max(charge_started_at, window_open_at), now)
