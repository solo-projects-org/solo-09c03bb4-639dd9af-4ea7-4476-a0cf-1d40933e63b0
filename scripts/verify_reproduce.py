#!/usr/bin/env python3
"""校验 reproduce.sh 保存的响应证据是否满足任务口径与预期数字。

用法: python3 scripts/verify_reproduce.py [docs/reproduce-output]
仅使用标准库；任何断言失败都会以非零码退出。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def load(out_dir: Path, name: str) -> dict:
    path = out_dir / f"{name}.json"
    if not path.exists():
        raise SystemExit(f"缺少响应文件: {path}（请先运行 scripts/reproduce.sh）")
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


class Checks:
    def __init__(self) -> None:
        self.passed = 0
        self.failures: list[str] = []

    def check(self, label: str, actual, expected) -> None:
        if actual == expected:
            self.passed += 1
            print(f"  PASS  {label}: {actual}")
        else:
            self.failures.append(f"{label}: expected {expected!r}, got {actual!r}")
            print(f"  FAIL  {label}: expected {expected!r}, got {actual!r}")

    def check_true(self, label: str, value: bool, detail: str = "") -> None:
        if value:
            self.passed += 1
            print(f"  PASS  {label}")
        else:
            self.failures.append(f"{label} {detail}")
            print(f"  FAIL  {label} {detail}")

    def close(self, label: str, actual: float, expected: float, tol: float = 1e-6) -> None:
        ok = actual is not None and abs(actual - expected) <= tol
        if ok:
            self.passed += 1
            print(f"  PASS  {label}: {actual} ≈ {expected}")
        else:
            self.failures.append(f"{label}: expected ~{expected}, got {actual}")
            print(f"  FAIL  {label}: expected ~{expected}, got {actual}")


def main() -> int:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "docs" / "reproduce-output"
    c = Checks()

    before = load(out_dir, "02-before-supplement")
    after = load(out_dir, "04-after-supplement")
    during = load(out_dir, "06-during-correction")
    rejected = load(out_dir, "08-after-reject")
    approved = load(out_dir, "11-after-approve")
    p2m = load(out_dir, "12-park02-morning")
    p2n = load(out_dir, "13-park02-noon")
    p2night = load(out_dir, "14-park02-night")
    p3 = load(out_dir, "15-park03-short-baseline")
    runs = load(out_dir, "16-runs-park01")
    sup = load(out_dir, "03-supplement-h11")
    rej_resp = load(out_dir, "07-reject-h10")
    appr_resp = load(out_dir, "10-approve-h12")

    print("\n[1] 补报前：缺实测 -> 待核且不出数")
    c.check("before.status", before.get("status"), "pending_verification")
    c.check("before.metrics", before.get("metrics"), None)
    c.check("before.missing_hours", before.get("missing_actual_hours"),
            ["2026-11-18T11:00:00Z"])
    c.check_true("before 原因码含 missing_actuals",
                 any(r.get("code") == "missing_actuals" for r in before.get("pending_reasons", [])))

    print("\n[2] 补报动作本身")
    c.check("supplement.kind", sup["report"]["report_kind"], "supplement")
    c.close("supplement.kwh", sup["reading"]["kwh"], 85.0)

    print("\n[3] 补报后：基准日与三项电量")
    c.check("after.status", after.get("status"), "computed")
    c.check("after.baseline_days", after["baseline"]["used_days"],
            ["2026-11-17", "2026-11-16", "2026-11-13", "2026-11-12", "2026-11-11"])
    c.check("after.baseline_means", after["baseline"]["hourly_mean_kwh"],
            {"10": 100.0, "11": 120.0, "12": 90.0, "13": 80.0})
    m = after["metrics"]
    c.close("after.peak_shaving", m["peak_shaving_kwh"], 65.0)
    c.close("after.rebound", m["rebound_kwh"], 22.0)
    c.close("after.net_reduction", m["net_reduction_kwh"], 43.0)
    c.check_true("after 带 snapshot_hash", str(after.get("snapshot_hash", "")).startswith("sha256:"))
    c.check_true("after 落库 run_id", isinstance(after.get("accounting_run_id"), int))

    print("\n[4] 更正提交即进入已提交数据；退回后还原原数据")
    c.close("during.net(10点更正为60)", during["metrics"]["net_reduction_kwh"], 53.0)
    c.check("reject.review_state", rej_resp["report"]["review_state"], "rejected")
    c.close("reject.restored_h10", rej_resp["reading"]["kwh"], 70.0)
    c.close("after_reject.net", rejected["metrics"]["net_reduction_kwh"], 43.0)
    h10 = [d for d in rejected["hourly_detail"] if d["hour"] == "2026-11-18T10:00:00Z"][0]
    c.close("after_reject.h10_actual", h10["actual_kwh"], 70.0)

    print("\n[5] 第二次更正复核通过后的结果")
    c.check("approve.review_state", appr_resp["report"]["review_state"], "approved")
    c.close("after_approve.h12", appr_resp["reading"]["kwh"], 105.0)
    c.close("after_approve.rebound", approved["metrics"]["rebound_kwh"], 27.0)
    c.close("after_approve.net", approved["metrics"]["net_reduction_kwh"], 38.0)

    print("\n[6] PARK-02 恢复期截断规则")
    c.check("morning.recovery_hours", p2m["windows"]["recovery"]["hours"],
            ["2026-11-19T11:00:00Z"])
    c.check("morning.truncated_by", p2m["windows"]["recovery"]["truncated_by"]["type"],
            "next_activity")
    c.check("morning.truncator_id",
            p2m["windows"]["recovery"]["truncated_by"]["activity_id"],
            "ACT-20261119-PARK02-NOON")
    c.close("morning.net", p2m["metrics"]["net_reduction_kwh"], 40.0)
    c.check("noon.recovery_hours", p2n["windows"]["recovery"]["hours"],
            ["2026-11-19T13:00:00Z", "2026-11-19T14:00:00Z"])
    c.check("noon.truncated_by", p2n["windows"]["recovery"]["truncated_by"], None)
    c.close("noon.net", p2n["metrics"]["net_reduction_kwh"], 1.0)
    c.check("night.recovery_hours", p2night["windows"]["recovery"]["hours"],
            ["2026-11-19T23:00:00Z"])
    c.check("night.truncated_by.type",
            p2night["windows"]["recovery"]["truncated_by"]["type"], "day_end")
    c.close("night.net", p2night["metrics"]["net_reduction_kwh"], 10.0)

    print("\n[7] PARK-03 基准日凑不齐 -> 待核")
    c.check("p3.status", p3.get("status"), "pending_verification")
    c.check("p3.metrics", p3.get("metrics"), None)
    c.check("p3.used_days", p3["baseline"]["used_days"],
            ["2026-11-17", "2026-11-16", "2026-11-13"])
    c.check("p3.found", p3["baseline_shortfall"]["found_days"], 3)

    print("\n[8] 核算留痕")
    c.check_true("runs 列表非空", len(runs.get("runs", [])) >= 5, f"got {len(runs.get('runs', []))}")

    print("\n================================================================")
    print(f" 断言通过 {c.passed} 项；失败 {len(c.failures)} 项。")
    if c.failures:
        for f in c.failures:
            print("  -", f)
        return 1
    print("  ✅ 全部关键数字与状态符合预期。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
