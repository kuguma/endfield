#!/usr/bin/env python3
"""Recipe-flow MILP for Wuling v1.7; rates/minute and long-run weekly rewards.

The scenario data and its provenance live in data/wuling_v17.json. This is a
capacity model, not a belt-layout or offline-game simulator. See docs/wuling_v17.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import scipy
from scipy.optimize import Bounds, LinearConstraint, milp

WEEK = 7 * 24 * 60
DATA_PATH = Path(__file__).resolve().parents[1] / "data" / "wuling_v17.json"
EXTERNAL_OUTPUTS = {"normal_attempt", "guaranteed", "saved_tickets"}
FEASIBILITY_TOLERANCE = 1e-5
OPTIMALITY_ABS_TOLERANCE = 1e-6  # In each stage's scaled objective units.


def load_data(path: Path = DATA_PATH) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if data.get("schema_version") != 1:
        raise ValueError("Unsupported Wuling scenario schema_version")
    return data


@dataclass
class Activity:
    name: str
    net: dict[str, float]
    power: float = 0.0
    lower: float = 0.0
    upper: float = math.inf
    integer: bool = False
    sale: tuple[str, str] | None = None


@dataclass
class FlowModel:
    activities: list[Activity]
    matrix: np.ndarray
    lower: np.ndarray
    upper: np.ndarray
    labels: list[str]
    indices: dict[str, int]
    objectives: dict[str, np.ndarray]
    recipe_rates: dict[str, float]
    source_caps: dict[str, float | None]
    data: dict[str, Any]


def validate_args(args: argparse.Namespace) -> None:
    nonnegative = (
        "storage", "originium", "copper", "ferrium", "gas", "inergen", "acid",
        "forges", "lt_gas_per_group", "eq_gas_per_group", "array_power",
        "inergen_reserve", "gas_rounding_reserve", "acid_reserve",
        "sewage_station", "power_buffer", "gear_tickets", "gear_parts",
        "min_generators", "max_generators", "mip_rel_gap",
    )
    positive = ("hours", "attempts_per_success", "lt_throughput", "eq_throughput", "time_limit")
    for name in nonnegative + positive:
        value = getattr(args, name)
        if not math.isfinite(value) or value < 0 or (name in positive and value == 0):
            raise ValueError(f"--{name.replace('_', '-')} must be finite and {'positive' if name in positive else 'nonnegative'}")
    for name in ("forges", "min_generators", "max_generators"):
        if int(getattr(args, name)) != getattr(args, name):
            raise ValueError(f"--{name.replace('_', '-')} must be an integer")
    if not math.isfinite(args.gas_utilization) or not 0 <= args.gas_utilization <= 1:
        raise ValueError("--gas-utilization must be between 0 and 1")
    if args.min_generators > args.max_generators:
        raise ValueError("--min-generators must not exceed --max-generators")
    if not math.isfinite(args.claim_cap) or args.claim_cap < -1 or int(args.claim_cap) != args.claim_cap:
        raise ValueError("--claim-cap must be -1 (unlimited scenario) or a nonnegative integer")


def maintenance_limit(args: argparse.Namespace) -> float:
    """Steady-state capacity: unclaimed rewards stop at the configured cap."""
    return 1.0 if args.claim_cap == -1 else min(1.0, args.claim_cap * 20 / args.hours)


def build_model(
    args: argparse.Namespace,
    data: dict[str, Any] | None = None,
    *,
    goal: str = "success",
    min_attempts: int = 0,
    min_trade: float = 0,
    maint_fixed: float | None = None,
) -> FlowModel:
    validate_args(args)
    data = load_data(args.data) if data is None else data
    if goal not in {"trade", "fluid", "success", "lean"}:
        raise ValueError(f"Unknown goal: {goal}")
    if not math.isfinite(min_attempts) or min_attempts < 0 or int(min_attempts) != min_attempts:
        raise ValueError("min_attempts must be a nonnegative integer")
    if not math.isfinite(min_trade) or min_trade < 0:
        raise ValueError("min_trade must be finite and nonnegative")
    if maint_fixed is not None and (not math.isfinite(maint_fixed) or not 0 <= maint_fixed <= 1):
        raise ValueError("maint_fixed must be between 0 and 1")

    activities: list[Activity] = []
    capacity_rows: list[tuple[str, dict[str, float], float]] = []
    recipe_rates: dict[str, float] = {}
    forge_installations: list[str] = []
    source_caps: dict[str, float | None] = {}

    def add(name: str, inputs=None, outputs=None, **kwargs) -> None:
        inputs, outputs = inputs or {}, outputs or {}
        net = {key: outputs.get(key, 0) - inputs.get(key, 0) for key in sorted(inputs.keys() | outputs.keys())}
        activities.append(Activity(name, net, **kwargs))

    def recipe(row: dict[str, Any]) -> None:
        name = row["id"]
        rate = 60 / row["time_sec"]
        recipe_rates[name] = rate
        add(name, row["inputs"], row["outputs"])
        activation = row.get("activation_gas_per_machine", 0)
        add(
            "install:" + name,
            {"xiragen": activation} if activation else {},
            power=row["power"], integer=args.exact_machines,
        )
        capacity_rows.append(("capacity:" + name, {name: 1, "install:" + name: -rate}, 0))
        if row.get("pool") == "forge":
            forge_installations.append("install:" + name)

    for source in data["sources"]:
        key = source.get("capacity_parameter")
        cap = float(getattr(args, key)) if key else None
        if source["id"] == "xiragen":
            cap *= args.gas_utilization
        source_caps[source["id"]] = cap
        add("source:" + source["id"], outputs={source["id"]: 1},
            power=source["power_per_unit"], upper=math.inf if cap is None else cap)
    for row in data["recipes"]:
        recipe(row)

    # Shared array groups are explicitly a theoretical packing assumption.
    # The E rate counts successful conversions; unchanged items recirculate.
    for kind in ("L", "T", "E"):
        throughput = args.eq_throughput if kind == "E" else args.lt_throughput
        gas = args.eq_gas_per_group if kind == "E" else args.lt_gas_per_group
        capacity = {"install:array_" + kind: -throughput}
        for material in ("xiranite", "cuprium"):
            name = f"array_{kind}_{material}"
            add(name, {material: 1}, {f"{kind}_{material}": 1}, power=args.array_power)
            capacity[name] = 1
        add("install:array_" + kind, {"xiragen": gas}, integer=args.exact_machines)
        capacity_rows.append(("array_capacity:" + kind, capacity, 0))

    add("municipal_water_treatment", {"sewage": 30}, {"xircon_effluent": 1},
        upper=args.sewage_station / 30)
    for material in ("sewage", "water", "precipitation_acid", "inert_effluent", "lucidolite_turbid"):
        recipe({"id": "dispose:" + material, "inputs": {material: 1}, "outputs": {},
                "time_sec": 2, "power": 50 if material == "sewage" else 20})

    for outpost, info in data["outposts"].items():
        for item in info["products"]:
            add(f"sell:{outpost}:{item}", {item: 1}, {"tickets": data["prices"][item]}, sale=(outpost, item))

    # Purchase variables are whole catalysts/week, not fractions of a weekly stock.
    for tier in data["purchase_tiers"]:
        add("purchase:" + tier["id"],
            {"tickets": (tier["unit_price"] + args.gear_tickets) / WEEK,
             "gear_component": args.gear_parts / WEEK},
            {"normal_attempt": 1 / WEEK}, upper=tier["weekly_cap"], integer=True)
    limit = maintenance_limit(args)
    add("maintenance", {"light_pkg": 30, "heavy_pkg": 30, "energy_block": 60},
        {"guaranteed": 1 / 1200}, upper=limit)
    add("ticket_savings", {"tickets": 1}, {"saved_tickets": 1})
    # Include the generator count in the same MILP: a certificate covers all counts.
    add("generators:hc", {"hc_wuling_battery": 1.5}, power=-6400,
        lower=args.min_generators, upper=args.max_generators, integer=True)

    names = [activity.name for activity in activities]
    if len(set(names)) != len(names):
        raise ValueError("Duplicate activity IDs in scenario data")
    indices = {name: i for i, name in enumerate(names)}
    rows, lower, upper, labels = [], [], [], []

    def vector(values: dict[str, float]) -> np.ndarray:
        row = np.zeros(len(activities))
        for name, value in values.items():
            row[indices[name]] = value
        return row

    def constraint(label, row, lo=-math.inf, hi=math.inf):
        labels.append(label)
        rows.append(vector(row) if isinstance(row, dict) else row)
        lower.append(lo)
        upper.append(hi)

    materials = sorted(set().union(*(a.net.keys() for a in activities)) - EXTERNAL_OUTPUTS)
    reserves = {"inergen": args.inergen_reserve, "xiragen": args.gas_rounding_reserve,
                "precipitation_acid": args.acid_reserve}
    for material in materials:
        reserved = reserves.get(material, 0)
        constraint("balance:" + material,
                   np.array([a.net.get(material, 0) for a in activities]), reserved, reserved)
    constraint("power", np.array([a.power for a in activities]), hi=-args.power_buffer)
    constraint("forge_limit", {name: 1 for name in forge_installations}, hi=args.forges)
    for label, row, hi in capacity_rows:
        constraint(label, row, hi=hi)

    for outpost, info in data["outposts"].items():
        bonus = info["bonus"] if args.bonus else 1
        per_visit = min(info["ticket_rate"] * bonus * args.hours, info["ticket_max"])
        constraint("outpost:" + outpost,
                   {f"sell:{outpost}:{item}": data["prices"][item] for item in info["products"]},
                   hi=per_visit / (args.hours * 60))
    # A single item shares one depot cap across ALL selling outposts.
    for item in data["prices"]:
        constraint("storage:" + item,
                   {a.name: 1 for a in activities if a.sale and a.sale[1] == item},
                   hi=args.storage / (args.hours * 60))
    trade = np.array([data["prices"][a.sale[1]] if a.sale else 0 for a in activities]) * WEEK
    attempts = np.array([a.net.get("normal_attempt", 0) for a in activities]) * WEEK
    fluid = np.array([a.net.get("guaranteed", 0) for a in activities]) * WEEK
    savings = vector({"ticket_savings": WEEK})
    constraint("min_trade", trade / 1e6, lo=min_trade / 1e6)
    constraint("min_attempts", attempts, lo=min_attempts)
    if maint_fixed is not None:
        constraint("fixed_maintenance", {"maintenance": 1}, maint_fixed, maint_fixed)
    if goal == "trade" and min_attempts == 0:
        constraint("no_purchases", attempts, 0, 0)

    # Prefer smaller use of finite supplies and installed power at equal rewards/cash.
    usage = np.zeros(len(activities))
    for source, cap in source_caps.items():
        if cap:
            usage[indices["source:" + source]] = 1 / cap
    for name in forge_installations:
        usage[indices[name]] += 1 / max(1, args.forges)
    for i, activity in enumerate(activities):
        if activity.name.startswith("install:"):
            usage[i] += max(0, activity.power) / 6400 + 1e-4
        elif activity.name not in {"ticket_savings", "generators:hc"} and not activity.sale:
            usage[i] += 1e-7
    usage[indices["generators:hc"]] += 1
    objectives = {
        "trade": trade / 1e6,
        "fluid": fluid,
        "success": fluid + attempts / args.attempts_per_success,
        "savings": savings / 1e6,
        "lean": -usage,
    }
    return FlowModel(activities, np.array(rows), np.array(lower), np.array(upper),
                     labels, indices, objectives, recipe_rates, source_caps, data)


def validate_solution(model: FlowModel, solution: np.ndarray) -> dict[str, float]:
    """Check bounds, capacity, every material balance and integrality before reporting."""
    values = model.matrix @ solution
    constraint_error = float(max(0, np.max(model.lower - values), np.max(values - model.upper)))
    bound_error = max([0.0] + [max(a.lower - value, value - a.upper)
                              for a, value in zip(model.activities, solution)])
    integer_error = max([0.0] + [abs(value - round(value)) for a, value in zip(model.activities, solution) if a.integer])
    errors = {"constraint_violation": constraint_error, "bound_violation": float(bound_error),
              "integrality_violation": float(integer_error)}
    if not np.all(np.isfinite(solution)) or max(errors.values()) > FEASIBILITY_TOLERANCE:
        raise RuntimeError(f"Solver returned an invalid incumbent: {errors}")
    return errors


def run_stages(model: FlowModel, args: argparse.Namespace, goal: str) -> tuple[Any, list[dict], dict | None]:
    stages = [goal]
    if goal not in {"trade", "lean"}:
        stages.append("trade")
    if goal != "lean":
        stages.extend(["savings", "lean"])
    matrix, lower, upper = model.matrix.copy(), model.lower.copy(), model.upper.copy()
    bounds = Bounds([a.lower for a in model.activities], [a.upper for a in model.activities])
    integrality = np.array([int(a.integer) for a in model.activities])
    records, solution, errors = [], None, None
    for stage in stages:
        objective = model.objectives[stage]
        result = milp(-objective, integrality=integrality, bounds=bounds,
                      constraints=LinearConstraint(matrix, lower, upper),
                      options={"time_limit": args.time_limit, "mip_rel_gap": args.mip_rel_gap})
        gap = getattr(result, "mip_gap", None)
        bound = getattr(result, "mip_dual_bound", None)
        achieved = float(objective @ result.x) if result.x is not None else None
        absolute_gap = (abs(-float(bound) - achieved)
                        if bound is not None and math.isfinite(bound) and achieved is not None else None)
        # HiGHS can finish at its absolute tolerance even with mip_rel_gap=0.
        # A 1e-6 gap is at most one ticket/week for the money objectives.
        proven_optimal = bool(result.success) and (
            gap is None or gap <= 1e-9
            or (absolute_gap is not None and absolute_gap <= OPTIMALITY_ABS_TOLERANCE)
        )
        record = {"objective": stage, "status_code": int(result.status),
                  "status": {0: "optimal", 1: "limit", 2: "infeasible", 3: "unbounded", 4: "error"}.get(result.status, "error"),
                  "message": result.message, "proven_optimal": proven_optimal}
        if result.success and not proven_optimal:
            record["status"] = "gap_limit"
        record["mip_gap"] = float(gap) if gap is not None and math.isfinite(gap) else None
        record["objective_absolute_gap"] = absolute_gap
        record["objective_absolute_tolerance"] = OPTIMALITY_ABS_TOLERANCE
        record["objective_upper_bound"] = -float(bound) if bound is not None and math.isfinite(bound) else None
        if result.x is not None:
            errors = validate_solution(model, result.x)
            # Also validate locks on prior lexicographic objectives.
            locked_values = matrix @ result.x
            if max(np.max(lower - locked_values), np.max(locked_values - upper)) > FEASIBILITY_TOLERANCE:
                raise RuntimeError("Solver violated a previous objective lock")
            solution = result.x
            record["achieved"] = achieved
        records.append(record)
        if not proven_optimal:
            # A time limit is not infeasibility. Do not optimize a new objective
            # while the current objective has no proven optimum, including a
            # solve accepted only because a nonzero relative gap was allowed.
            break
        optimum = float(objective @ solution)
        tolerance = max(1e-7, abs(optimum) * 1e-9)
        matrix = np.vstack([matrix, objective])
        lower = np.append(lower, optimum - tolerance)
        upper = np.append(upper, math.inf)
    return solution, records, errors


def solve(args, goal="success", min_attempts=0, min_trade=0, maint_fixed=None) -> dict[str, Any]:
    model = build_model(args, goal=goal, min_attempts=min_attempts, min_trade=min_trade, maint_fixed=maint_fixed)
    values, stages, errors = run_stages(model, args, goal)
    common = {"goal": goal, "min_attempts": min_attempts, "min_trade": min_trade,
              "maintenance_fixed": maint_fixed, "solver_stages": stages,
              "primary_certified": stages[0]["proven_optimal"],
              "lexicographic_certified": all(stage["proven_optimal"] for stage in stages),
              "mip_rel_gap_tolerance": args.mip_rel_gap}
    if values is None:
        return {**common, "success": False, "status": stages[0]["status"],
                "infeasible": stages[0]["status"] == "infeasible"}
    # Keep full precision for auditability; round only the human-readable report.
    flows = {a.name: float(value) for a, value in zip(model.activities, values) if value > 1e-9}
    data = model.data
    sales = {item: sum(flows.get(a.name, 0) for a in model.activities if a.sale and a.sale[1] == item)
             for item in data["prices"]}
    sales = {item: value for item, value in sales.items() if value > 1e-8}
    purchases = []
    for tier in data["purchase_tiers"]:
        quantity = round(flows.get("purchase:" + tier["id"], 0))
        purchases.append({**tier, "quantity": quantity, "catalyst_cost": quantity * tier["unit_price"]})
    attempts = sum(tier["quantity"] for tier in purchases)
    purchase_cost = sum(tier["catalyst_cost"] for tier in purchases)
    trade_week = sum(sales[item] * data["prices"][item] for item in sales) * WEEK
    fluid_week = flows.get("maintenance", 0) * WEEK / 1200
    generators = round(flows.get("generators:hc", 0))
    power = args.power_buffer + sum(max(0, a.power) * value for a, value in zip(model.activities, values))
    by_outpost = {}
    for outpost, info in data["outposts"].items():
        products = {item: flows.get(f"sell:{outpost}:{item}", 0) for item in info["products"]}
        by_outpost[outpost] = {"products_per_min": {k: v for k, v in products.items() if v > 1e-9},
                               "tickets_per_visit": sum(data["prices"][k] * v for k, v in products.items()) * args.hours * 60}
    return {
        **common, "success": True,
        "status": "optimal" if common["primary_certified"] else "feasible_unproven",
        "infeasible": False, "validation": errors,
        "trade_week": trade_week, "fluid_week": fluid_week,
        "attempts_week": attempts,
        "expected_success": fluid_week + attempts / args.attempts_per_success,
        "purchases": purchases, "catalyst_cost_week": purchase_cost,
        "gear_tickets_week": attempts * args.gear_tickets,
        "gear_components_week": attempts * args.gear_parts,
        "saved_tickets_week": flows.get("ticket_savings", 0) * WEEK,
        "generators": generators, "battery_for_power_per_min": 1.5 * generators,
        "power_supply": generators * 6400, "power_demand_modeled": power,
        "power_headroom_modeled": generators * 6400 - power,
        "sales_per_min": sales,
        "sales_per_visit": {item: value * args.hours * 60 for item, value in sales.items()},
        "sales_by_outpost": by_outpost,
        "sources_per_min": {item: flows.get("source:" + item, 0) for item in model.source_caps},
        "source_caps_per_min": model.source_caps,
        "xiranite_forge_per_min": flows.get("xiranite_stable_forge", 0),
        "machines": {a.name.removeprefix("install:"): (round(value) if a.integer else float(value))
                     for a, value in zip(model.activities, values) if a.name.startswith("install:") and value > 1e-8},
        "activity_per_min": {name: value for name, value in flows.items()
                             if not name.startswith(("install:", "purchase:", "generators:"))},
        "variable_values": flows,
    }


def parser(data: dict[str, Any] | None = None) -> argparse.ArgumentParser:
    data = data or load_data()
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", type=Path, default=DATA_PATH, help="Versioned scenario JSON")
    defaults = dict(data["defaults"])
    default_names = (
        "hours", "storage", "originium", "copper", "ferrium", "gas", "gas_utilization",
        "inergen", "acid", "forges", "lt_throughput", "eq_throughput",
        "lt_gas_per_group", "eq_gas_per_group", "array_power", "inergen_reserve",
        "gas_rounding_reserve", "acid_reserve", "sewage_station", "power_buffer",
        "gear_tickets", "gear_parts", "attempts_per_success", "claim_cap",
        "min_generators", "max_generators",
    )
    integer_names = {"forges", "claim_cap", "min_generators", "max_generators"}
    help_text = {
        "gas": "Theoretical natural Xiragen/min; default is user-reported 370",
        "gas_utilization": "Recoverable fraction of --gas, 0..1; synthetic gas is separate",
        "forges": "Forge of the Sky count; default 16, not array projector count",
        "storage": "Available depot space per sale item after reserving existing stock",
        "claim_cap": "Unclaimed reward cap (default 3); -1 is an unlimited what-if scenario",
    }
    for name in default_names:
        p.add_argument("--" + name.replace("_", "-"), type=int if name in integer_names else float,
                       default=defaults[name], help=help_text.get(name))
    p.add_argument("--no-bonus", dest="bonus", action="store_false", default=True)
    p.add_argument("--exact-machines", dest="exact_machines", action="store_true", default=True,
                   help="Integer installed machines and array groups (default)")
    p.add_argument("--relax-machines", dest="exact_machines", action="store_false",
                   help="Relax machine counts only; generators and weekly purchases remain integer")
    p.add_argument("--time-limit", type=float, default=20, help="Seconds per optimization stage")
    p.add_argument("--mip-rel-gap", type=float, default=0.0, help="Allowed relative MILP optimality gap")
    p.add_argument("--case", choices=["all", "success", "trade", "full", "80", "60", "lean"], default="success")
    p.add_argument("--out", type=Path)
    return p


def main(argv=None) -> int:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--data", type=Path, default=DATA_PATH)
    known, _ = pre.parse_known_args(argv)
    try:
        data = load_data(known.data)
        p = parser(data)
        args = p.parse_args(argv)
        validate_args(args)
        cap = maintenance_limit(args)
        cases = {
            "trade": ("trade", 0, 0), "full": ("trade", 0, cap),
            "60": ("fluid", 60, None), "80": ("fluid", 80, None),
            "success": ("success", 0, None), "lean": ("lean", 80, cap),
        }
        results = []
        for case in (cases if args.case == "all" else [args.case]):
            goal, attempts, maintenance = cases[case]
            results.append({"case": case, **solve(args, goal, min_attempts=attempts, maint_fixed=maintenance)})
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    assumptions = {key: value for key, value in vars(args).items() if key not in {"out", "data"}}
    payload = {"game_version": data["game_version"], "data_file": args.data.name,
               "data_sha256": hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest(),
               "runtime": {"python": sys.version.split()[0], "numpy": np.__version__, "scipy": scipy.__version__},
               "assumptions": assumptions, "results": results}
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(serialized, encoding="utf-8")
    print(serialized, end="")
    return 0 if all(r["success"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
