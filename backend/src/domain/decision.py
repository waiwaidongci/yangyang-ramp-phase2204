"""Handoff criterion for 客渡跳板潮相标定."""


RULE = {"metric": 'holdout_mae_cm', "operator": '<=', "threshold": 8.5,
        "success_action": 'publish_ramp_phase_baseline', "fallback_action": 'remeasure_dock_motion'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value <= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }
