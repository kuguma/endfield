"""Regression checks for real plans, including costs and shared depot capacity.

The audit below reconstructs physical/cash balances from scenario recipes and
reported decisions; it does not use the solver's constraint matrix.
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

import numpy as np
from scipy.optimize import OptimizeResult

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import solve_portfolio_v17 as solver


class V17SolverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = solver.load_data()
        base = ["--storage", "73800", "--max-generators", "2", "--time-limit", "3"]
        cls.high_args = solver.parser().parse_args(base)
        cls.high = solver.solve(cls.high_args, "fluid", min_attempts=60)
        cls.low_args = solver.parser().parse_args(base + ["--gas", "100"])
        cls.low = solver.solve(cls.low_args, "success")
        cls.no_forge_args = solver.parser().parse_args(base + ["--forges", "0"])
        cls.no_forge = solver.solve(cls.no_forge_args, "trade", maint_fixed=0)

    def audit_plan(self, args, result, data=None):
        data = self.data if data is None else data
        self.assertTrue(result["success"], result)
        values = result["variable_values"]
        balance = defaultdict(float)
        power = args.power_buffer

        def move(quantity, inputs, outputs):
            for item, count in inputs.items():
                balance[item] -= quantity * count
            for item, count in outputs.items():
                balance[item] += quantity * count

        for source in data["sources"]:
            quantity = values.get("source:" + source["id"], 0)
            self.assertGreaterEqual(quantity, 0)
            parameter = source.get("capacity_parameter")
            if parameter:
                cap = getattr(args, parameter)
                if source["id"] == "xiragen":
                    cap *= args.gas_utilization
                self.assertLessEqual(quantity, cap + 1e-5, source["id"])
            balance[source["id"]] += quantity
            power += quantity * source["power_per_unit"]

        forge_count = 0
        for recipe in data["recipes"]:
            cycles = values.get(recipe["id"], 0)
            installed = values.get("install:" + recipe["id"], 0)
            self.assertAlmostEqual(installed, round(installed), delta=1e-5)
            self.assertLessEqual(cycles, installed * 60 / recipe["time_sec"] + 1e-5,
                                 recipe["id"])
            move(cycles, recipe["inputs"], recipe["outputs"])
            balance["xiragen"] -= installed * recipe.get("activation_gas_per_machine", 0)
            power += installed * recipe["power"]
            if recipe.get("pool") == "forge":
                forge_count += installed
        self.assertLessEqual(forge_count, args.forges + 1e-5)

        for kind in ("L", "T", "E"):
            gas = args.eq_gas_per_group if kind == "E" else args.lt_gas_per_group
            throughput = args.eq_throughput if kind == "E" else args.lt_throughput
            installed = values.get("install:array_" + kind, 0)
            self.assertAlmostEqual(installed, round(installed), delta=1e-5)
            processed = 0
            for raw in ("xiranite", "cuprium"):
                quantity = values.get(f"array_{kind}_{raw}", 0)
                processed += quantity
                move(quantity, {raw: 1}, {f"{kind}_{raw}": 1})
            self.assertLessEqual(processed, installed * throughput + 1e-5)
            balance["xiragen"] -= installed * gas
            power += processed * args.array_power

        treatment = values.get("municipal_water_treatment", 0)
        self.assertLessEqual(treatment * 30, args.sewage_station + 1e-5)
        move(treatment, {"sewage": 30}, {"xircon_effluent": 1})
        for item in ("sewage", "water", "precipitation_acid", "inert_effluent", "lucidolite_turbid"):
            quantity = values.get("dispose:" + item, 0)
            installed = values.get("install:dispose:" + item, 0)
            self.assertAlmostEqual(installed, round(installed), delta=1e-5)
            self.assertLessEqual(quantity, installed * 30 + 1e-5)
            balance[item] -= quantity
            power += installed * (50 if item == "sewage" else 20)

        sold = defaultdict(float)
        revenue = 0
        for outpost, info in data["outposts"].items():
            amount = 0
            for item in info["products"]:
                quantity = values.get(f"sell:{outpost}:{item}", 0)
                sold[item] += quantity
                price = data["prices"][item]
                amount += price * quantity
                move(quantity, {item: 1}, {"tickets": price})
            revenue += amount
            bonus = info["bonus"] if args.bonus else 1
            cap = min(info["ticket_rate"] * bonus * args.hours, info["ticket_max"])
            self.assertLessEqual(amount * args.hours * 60, cap + 0.01)
        for item, quantity in sold.items():
            self.assertLessEqual(quantity * args.hours * 60, args.storage + 0.001, item)
            self.assertAlmostEqual(quantity, result["sales_per_min"].get(item, 0), delta=1e-5)

        purchases = 0
        cost = 0
        for tier in data["purchase_tiers"]:
            count = values.get("purchase:" + tier["id"], 0)
            self.assertAlmostEqual(count, round(count), delta=1e-5)
            self.assertLessEqual(count, tier["weekly_cap"] + 1e-5)
            purchases += count
            cost += count * (tier["unit_price"] + args.gear_tickets)
            move(count / solver.WEEK,
                 {"tickets": tier["unit_price"] + args.gear_tickets,
                  "gear_component": args.gear_parts}, {})
        self.assertAlmostEqual(purchases, result["attempts_week"], delta=1e-5)
        self.assertAlmostEqual(revenue * solver.WEEK - cost,
                               result["saved_tickets_week"], delta=0.05)
        balance["tickets"] -= values.get("ticket_savings", 0)

        maintenance = values.get("maintenance", 0)
        move(maintenance, {"light_pkg": 30, "heavy_pkg": 30, "energy_block": 60}, {})
        self.assertLessEqual(maintenance, solver.maintenance_limit(args) + 1e-5)
        generators = values.get("generators:hc", 0)
        self.assertAlmostEqual(generators, round(generators), delta=1e-5)
        self.assertLessEqual(generators, args.max_generators + 1e-5)
        self.assertGreaterEqual(generators, args.min_generators - 1e-5)
        balance["hc_wuling_battery"] -= generators * 1.5
        self.assertAlmostEqual(result["battery_for_power_per_min"], generators * 1.5, delta=1e-5)
        self.assertLessEqual(power, generators * 6400 + 1e-5)
        self.assertAlmostEqual(power, result["power_demand_modeled"], delta=1e-5)
        for item, reserved in (("inergen", args.inergen_reserve),
                               ("xiragen", args.gas_rounding_reserve),
                               ("precipitation_acid", args.acid_reserve)):
            balance[item] -= reserved
        for item, residual in balance.items():
            self.assertAlmostEqual(residual, 0, delta=1e-5, msg=item)

    def test_updated_resource_defaults(self):
        args = solver.parser().parse_args([])
        self.assertEqual((args.originium, args.copper, args.ferrium, args.gas, args.forges),
                         (600, 600, 120, 370, 16))
        self.assertEqual(args.claim_cap, 3)
        self.assertTrue(args.exact_machines)
        args.gas_utilization = 0.5
        self.assertEqual(solver.build_model(args).source_caps["xiragen"], 185)

    def test_reward_cap_and_visit_interval(self):
        # Three stored 20-hour rewards fill the queue before a 72-hour visit.
        # These are steady-state weekly rates, not seven rewards on every visit.
        cases = [
            (72, 3, 60 / 72, 7),
            (48, 3, 1, 8.4),
            (168, 3, 60 / 168, 3),
            (72, 0, 0, 0),
            (72, -1, 1, 8.4),
        ]
        for hours, claim_cap, expected_fraction, expected_weekly in cases:
            with self.subTest(hours=hours, claim_cap=claim_cap):
                args = solver.parser().parse_args([
                    "--hours", str(hours), "--claim-cap", str(claim_cap)])
                self.assertAlmostEqual(solver.maintenance_limit(args), expected_fraction)
                model = solver.build_model(args)
                activity = model.activities[model.indices["maintenance"]]
                self.assertAlmostEqual(activity.upper, expected_fraction)
                self.assertAlmostEqual(activity.upper * 168 / 20, expected_weekly)
        self.assertTrue(self.high["success"])
        self.assertAlmostEqual(self.high["fluid_week"], 7, delta=1e-5)

    def test_custom_scenario_array_defaults_are_used(self):
        data = copy.deepcopy(self.data)
        custom = {"lt_throughput": 135, "eq_throughput": 105,
                  "lt_gas_per_group": 18, "eq_gas_per_group": 30}
        data["defaults"].update(custom)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scenario.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            args = solver.parser(solver.load_data(path)).parse_args(["--data", str(path)])
            for name, value in custom.items():
                self.assertEqual(getattr(args, name), value)
            model = solver.build_model(args)
        for kind, throughput, gas in (("L", 135, 18), ("T", 135, 18), ("E", 105, 30)):
            with self.subTest(kind=kind):
                index = model.indices["install:array_" + kind]
                self.assertEqual(model.activities[index].net["xiragen"], -gas)
                row = model.labels.index("array_capacity:" + kind)
                self.assertEqual(model.matrix[row, index], -throughput)

    def test_sixty_attempts_buy_the_two_cheapest_tiers(self):
        self.audit_plan(self.high_args, self.high)
        self.assertEqual([tier["quantity"] for tier in self.high["purchases"]], [40, 20, 0])
        self.assertEqual(self.high["catalyst_cost_week"], 8_400_000)
        self.assertEqual(self.high["gear_tickets_week"], 60 * 360)

    def test_low_gas_and_zero_forges_respect_resource_caps(self):
        self.audit_plan(self.low_args, self.low)
        self.assertEqual(self.low["source_caps_per_min"]["xiragen"], 100)
        self.assertEqual(self.high["source_caps_per_min"]["xiragen"], 370)
        self.audit_plan(self.no_forge_args, self.no_forge)
        self.assertAlmostEqual(self.no_forge["xiranite_forge_per_min"], 0, delta=1e-5)

    def test_depot_limit_is_shared_across_three_outposts(self):
        # Each buyer can buy 40 units; the shared item depot holds only 100.
        # A cap accidentally applied per buyer would sell 120 instead of 100.
        data = copy.deepcopy(self.data)
        data["prices"] = {"xiranite": 1000}
        for info in data["outposts"].values():
            info.update(ticket_rate=100000, ticket_max=40000, bonus=1, products=["xiranite"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scenario.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            args = solver.parser(data).parse_args(["--storage", "100", "--max-generators", "2",
                                                    "--time-limit", "3"])
            args.data = path
            result = solver.solve(args, "trade", maint_fixed=0)
        self.audit_plan(args, result, data)
        self.assertAlmostEqual(result["sales_per_visit"]["xiranite"], 100, delta=0.001)
        selling_outposts = sum(info["tickets_per_visit"] > 1
                               for info in result["sales_by_outpost"].values())
        self.assertEqual(selling_outposts, 3)
        self.assertGreater(result["battery_for_power_per_min"], 0)

    def test_invalid_inputs_are_rejected(self):
        invalid = [
            {"originium": float("nan")}, {"copper": -1}, {"gas": float("inf")},
            {"gas_utilization": -0.1}, {"gas_utilization": 1.01},
            {"gas_utilization": float("nan")}, {"hours": 0},
            {"forges": 1.5}, {"min_generators": 3, "max_generators": 2},
            {"time_limit": 0}, {"claim_cap": -2},
            {"claim_cap": float("inf")}, {"claim_cap": float("nan")},
        ]
        for overrides in invalid:
            with self.subTest(overrides=overrides):
                args = solver.parser().parse_args([])
                for key, value in overrides.items():
                    setattr(args, key, value)
                with self.assertRaises(ValueError):
                    solver.build_model(args)

    def test_timeout_without_incumbent_is_not_infeasible(self):
        for code, status, infeasible in ((1, "limit", False), (2, "infeasible", True)):
            with self.subTest(status=status):
                response = OptimizeResult(status=code, success=False, message=status, x=None)
                with patch.object(solver, "milp", return_value=response):
                    result = solver.solve(self.high_args, "fluid", min_attempts=60)
                self.assertFalse(result["success"])
                self.assertEqual(result["status"], status)
                self.assertEqual(result["infeasible"], infeasible)
                self.assertFalse(result["primary_certified"])

    def test_feasible_timeout_is_not_reported_as_proven_optimum(self):
        model = solver.build_model(self.high_args, goal="fluid", min_attempts=60)
        values = np.array([self.high["variable_values"].get(a.name, 0) for a in model.activities])
        response = OptimizeResult(status=1, success=False, message="time limit", x=values,
                                  mip_gap=0.1, mip_dual_bound=-9.0)
        with patch.object(solver, "milp", return_value=response) as mocked:
            result = solver.solve(self.high_args, "fluid", min_attempts=60)
        self.assertTrue(result["success"])
        self.assertFalse(result["primary_certified"])
        self.assertFalse(result["lexicographic_certified"])
        self.assertEqual(result["status"], "feasible_unproven")
        self.assertEqual(mocked.call_count, 1)

    def test_accepted_relative_gap_is_not_reported_as_proven_optimum(self):
        args = copy.copy(self.high_args)
        args.mip_rel_gap = 0.1
        model = solver.build_model(args, goal="fluid", min_attempts=60)
        values = np.array([self.high["variable_values"].get(a.name, 0) for a in model.activities])
        response = OptimizeResult(status=0, success=True, message="accepted gap", x=values,
                                  mip_gap=0.1, mip_dual_bound=-9.0)
        with patch.object(solver, "milp", return_value=response) as mocked:
            result = solver.solve(args, "fluid", min_attempts=60)
        self.assertTrue(result["success"])
        self.assertFalse(result["primary_certified"])
        self.assertFalse(result["lexicographic_certified"])
        self.assertEqual(result["status"], "feasible_unproven")
        self.assertEqual(result["solver_stages"][0]["status"], "gap_limit")
        self.assertEqual(result["solver_stages"][0]["mip_gap"], 0.1)
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(mocked.call_args.kwargs["options"]["mip_rel_gap"], 0.1)


if __name__ == "__main__":
    unittest.main()
