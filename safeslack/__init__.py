"""SafeSlack 包：数据模型 / 基线 / CP-SAT 词典序 / 扰动指标 / 场景 / 解释 / AI 提取。"""
from .core import (ALLOWED_SRC, FOOD_CODES, PRIORITY_BULK, PRIORITY_LABELS,
                   PRIORITY_NORMAL, PRIORITY_URGENT, PRIORITY_WEIGHTS, Donation, Receiver, Vehicle,
                   Instance, Asg, timing, segs_of, static_ok, start_bounds, gen,
                   eff_slack, schedule_slack, chain_slack, chain_slack_values,
                   stability_cost, p85_travel_fn, gini)
from .baseline import greedy, nearest, edf
from .optimizer import safeslack, status_label, verify
from .multistop import safeslack_two_stop, verify_two_stop
from .metrics import (adaptive_trigger, chain_slack_metrics, cvar,
                      deadhead_analysis, frozen_retained, metrics, online_arrivals,
                      priority_breakdown, replay, replay_random, reoptimize,
                      rolling_horizon)
from .scenarios import EXTENDED_SCENARIOS, SCENARIOS, build
from .explain import candidate_eval, counterfactual, card
from .ai import rule_extract, llm_extract, validate, to_minutes, to_donation

__all__ = [
    "ALLOWED_SRC", "FOOD_CODES", "PRIORITY_URGENT", "PRIORITY_NORMAL",
    "PRIORITY_BULK", "PRIORITY_LABELS", "PRIORITY_WEIGHTS", "Donation", "Receiver", "Vehicle", "Instance", "Asg",
    "timing", "segs_of", "static_ok", "start_bounds", "gen", "eff_slack",
    "schedule_slack", "chain_slack", "chain_slack_values", "stability_cost",
    "p85_travel_fn", "gini",
    "greedy", "nearest", "edf",
    "safeslack", "status_label", "verify", "safeslack_two_stop", "verify_two_stop",
    "frozen_retained", "metrics", "priority_breakdown", "replay", "replay_random", "reoptimize",
    "rolling_horizon", "cvar", "adaptive_trigger", "chain_slack_metrics",
    "online_arrivals", "deadhead_analysis",
    "SCENARIOS", "EXTENDED_SCENARIOS", "build",
    "candidate_eval", "counterfactual", "card",
    "rule_extract", "llm_extract", "validate", "to_minutes", "to_donation",
]
