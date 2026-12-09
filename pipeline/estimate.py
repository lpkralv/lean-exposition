"""Quote remaining portable model work from the runner's batches, jobs and cache checks."""

from collections import Counter, defaultdict
from dataclasses import replace

from run_pipeline import (BATCHES, BEFORE_CLEANUP, GATE_STEPS, RELEASE_BLOCKED, VALIDATION_RETRY_STEPS, CitationChanges,
                          gate_accepts, read_record, version, versions)


def bounds(values, counts):
    if not counts[1]:
        return [0, 0]
    if not values:
        return [0 if not counts[0] else None, None]
    return [round(min(values) * counts[0], 3), round(max(values) * counts[1], 3)]


def combine(ranges, operation=sum):
    return [None if None in col else round(operation(col), 3) for col in zip(*ranges)] if ranges else [0, 0]


class Forecast:
    def __init__(self, pipeline, force, records, calibrate):
        self.pipeline = pipeline
        self.stale = set(force)
        self.records = records if calibrate else []
        self.rows = []
        self.batch = 0

    def add(self, job, *, optional=False, extras=0):
        p = self.pipeline
        cached = p.skipped(job, self.stale)
        calls = [0, 0] if cached else [int(not optional), 1 + extras]
        role = job.role
        samples = [r for r in self.records if r["role"] == role and r["cone"] == p.plan["cone_nodes"]
                   and (r["backend"], r["model"], r["effort"]) == (job.engine.backend, job.model, job.effort)
                   and r["outcome"] == "exit 0"]
        row = {"job": job.name, "role": role, "batch": self.batch, "cached": cached, "calls": calls,
               "backend": job.engine.backend, "model": job.model, "effort": job.effort,
               "extra_attempts": 0 if cached else extras, "samples": len(samples),
               "measured_through": max((r["ended"] for r in samples), default=None),
               "seconds": bounds([r["seconds"] for r in samples], calls)}
        for field in ("input_tokens", "output_tokens"):
            values = [r["tokens"][field] for r in samples if isinstance(r["tokens"], dict) and field in r["tokens"]]
            row[field] = bounds(values, calls)
            row[field + "_samples"] = len(values)
        self.rows.append(row)
        return cached

    def gate(self, steps):
        p = self.pipeline
        draft = p.assembly("gate")
        prior = previous = baseline = None
        optional = False
        draft_pending = False
        fixes = p.config.max_gate_rounds if "gatefix" in steps else 0
        for n in range(1, fixes + 2):
            self.batch += 1
            jobs = p.jobs("gate", planning=draft_pending, gate_round=n, assembly=draft,
                          previous_draft=previous, prior_panel=prior)
            cached = [self.add(job, optional=optional) for job in jobs] if n > 1 or "gate" in steps else [True]
            if all(cached) and not optional:
                panel = p.gate_assessments(n)
                if gate_accepts(panel) and (n > 1 or "gate" in steps or not fixes):
                    break
            else:
                self.stale.update(p.stale_steps({"gate"}) - {"gate"})
                optional = True
                panel = None
            if n > fixes:
                break
            self.batch += 1
            fix, = p.jobs("gatefix", planning=optional, gate_round=n, assembly=draft, prior_panel=prior)
            fix = replace(fix, gatefix_baseline=baseline)
            checkpoint = p.gate_status().get("gatefix_retry", {})
            extras = 2  # guard retry and an independent loss-repair call
            if (not optional and n == checkpoint.get("round") and "gatefix" not in self.stale
                    and p.resumes_gatefix(fix, checkpoint, p.fingerprint(fix)["fingerprint"])):
                extras -= 1
            draft_pending = not self.add(fix, optional=optional, extras=extras)
            if draft_pending:
                self.stale.update(p.stale_steps({"gatefix"}) | {"gate"})
            prior = panel
            previous, draft = draft, fix.outputs[-1][0]
            if n == 1:
                baseline = draft

    def expand(self, steps):
        p = self.pipeline
        steps = set(p.scheduled_steps(steps, preview=True))
        loop = p.gate_loop_entry(steps)
        papercheck_pending = True
        for batch in BATCHES:
            selected = steps.intersection(batch) - {"build-and-plan", "credits"}
            if not selected:
                continue
            if loop and selected & GATE_STEPS:
                if batch == loop:
                    self.gate(steps)
                continue
            self.batch += 1
            stale = set()
            for step in batch:
                if step not in selected or (step == "gatefix" and not p.config.max_gate_rounds):
                    continue
                optional = step in {"citefinal-recheck", "paperfix"}
                if step == "paperfix":
                    if not papercheck_pending:
                        continue
                    self.stale.add(step)  # A failed comparison always forces its repair.
                if step == "papercheck" and (p.config.folder("paper") / RELEASE_BLOCKED).is_file():
                    self.stale.add(step)
                diff = None
                if step == "citefinal-recheck" and "citefinal-recheck" not in self.stale:
                    finals = versions(p.config.folder("citefinal"))
                    if finals:
                        final = max(finals, key=version)
                        unchecked = final.with_name(BEFORE_CLEANUP + final.name)
                        diff = CitationChanges(p.assembly("citefinal"), final,
                                               unchecked=unchecked if unchecked.exists() else None).sentence_diff()
                        if not diff:
                            continue
                        optional = False
                jobs = p.jobs(step, planning=step == "paper" and step in self.stale, citation_diff=diff)
                for job in jobs:
                    extras = int(step in VALIDATION_RETRY_STEPS) + 2 * int(step == "gatefix")
                    cached = self.add(job, optional=optional, extras=extras)
                    if step == "papercheck":
                        papercheck_pending = not cached
                    if not cached:
                        stale.update(p.stale_steps({step}) - {step})
                if step == "paperfix":
                    self.batch += 1
                    self.stale.add("papercheck")
                    self.add(p.jobs("papercheck", planning=True)[0], optional=True)
            self.stale.update(stale)


def totals(rows):
    batches = defaultdict(list)
    for row in rows:
        batches[row["batch"]].append(row["seconds"])
    return {"calls": combine([r["calls"] for r in rows]),
            "seconds": combine([combine(group, max) for group in batches.values()]),
            "input_tokens": combine([r["input_tokens"] for r in rows]),
            "output_tokens": combine([r["output_tokens"] for r in rows])}


def estimate(pipeline, steps, force, records, calibrate):
    forecast = Forecast(pipeline, force, records, calibrate)
    forecast.expand(steps)
    rows = forecast.rows
    stages = defaultdict(list)
    roles = defaultdict(list)
    for row in rows:
        stages[row["role"].split("/")[0]].append(row)
        roles[row["role"]].append(row["calls"])
    by_stage = {stage: totals(jobs) for stage, jobs in stages.items()}
    pending = [stage for stage, cost in by_stage.items() if cost["calls"][1]]
    return {"jobs": rows, **totals(rows), "by_stage": by_stage,
            "calls_per_role": {role: combine(calls) for role, calls in roles.items()},
            "max_fix_rounds": pipeline.config.max_gate_rounds if "gatefix" in steps else 0,
            "largest_stage_by_max_calls": max(pending, key=lambda s: by_stage[s]["calls"][1], default=None),
            "local_build_seconds": read_record(pipeline.manifest).get("execution", {}).get("duration_seconds"),
            **attempt_totals(records),
            "release_first_round": {role: len(entries) for role, entries in pipeline.config.models.release.items()}}


def attempt_totals(records):
    usage = Counter()
    unknown = 0
    for record in records:
        if isinstance(record["tokens"], dict):
            usage.update(record["tokens"])
        else:
            unknown += 1
    return {"prior_attempts": len(records), "reported_tokens": dict(usage), "unknown_usage_attempts": unknown}


def interval(pair):
    if pair == [None, None]:
        return "unknown"
    return "–".join("unknown" if n is None else str(n) for n in pair)


def show_estimate_summary(report):
    print(f"Whole-plan estimate for remaining model calls: {interval(report['calls'])} (including conditional work and retries)")
    print(f"Call cap: {report['call_cap'] if report['call_cap'] is not None else 'approval required before dispatch'}. "
          f"Dispatch time cap (s): {report['time_cap'] if report['time_cap'] is not None else 'unlimited'}.")
    if report["profile"] in {"session", "claude-only", "codex-only", "claude-v1"}:
        print("Readers use separate sessions within one model family. Disputed scope edits require another family.")
    print(f"Model wall time (s): {interval(report['seconds'])}. "
          f"Input/output tokens: {interval(report['input_tokens'])} / {interval(report['output_tokens'])}.")
    print(f"Prior attempts: {report['prior_attempts']} ({report['unknown_usage_attempts']} with unknown usage).")
    if report.get("refuse_api_key", True):
        print("Subscription jobs use plan allowance. Remaining allowance unknown.")
    else:
        print("API-key billing permitted. Provider charges depend on the active credentials.")
    readers = report["release_first_round"]
    panel = ", ".join(f"{n} {role.replace('_', ' ')}" for role, n in readers.items())
    print(f"Separate release review: {sum(readers.values())} first-round reader calls ({panel}). "
          "Time and usage unknown. Allow one adjudication per round. Edition count is unknown at planning: one initial call per uncached source edition and up to one retry per edition, zero for fully reused or empty inventories. "
          f"An edited draft adds {sum(readers.values())} readers and "
          "one pre-freeze collateral review and one delta check, plus a call for an automated revision.", flush=True)


def show_estimate_details(report):
    print("Detailed breakdown by stage and role")
    print(f"Model profile: {report['profile']}")
    if report["local_build_seconds"] is not None:
        print(f"Last local build: {report['local_build_seconds']} seconds")
    by_role = defaultdict(list)
    for job in report["jobs"]:
        by_role[job["role"]].append(job)
    for role, jobs in by_role.items():
        r = jobs[0]
        print(f"  {role}  {r['backend']} {r['model']} {r['effort']}  "
              f"{interval(report['calls_per_role'][role])} calls")
        if len(jobs) > 1 or r["cached"] or r["extra_attempts"]:
            for job in jobs:
                count = "cached" if job["cached"] else f"{interval(job['calls'])} calls"
                if job["extra_attempts"]:
                    count += f" (up to {job['extra_attempts']} extra attempts)"
                print(f"    {job['job']}: {count}")
        if r["samples"]:
            print(f"    {r['samples']} timing samples through {r['measured_through']}, "
                  f"{r['input_tokens_samples']}/{r['output_tokens_samples']} input/output usage samples.")
    for stage, cost in report["by_stage"].items():
        if cost["calls"][1] and any(cost[k][1] is not None for k in ("seconds", "input_tokens", "output_tokens")):
            print(f"  {stage}: {interval(cost['seconds'])} s, {interval(cost['input_tokens'])} input / "
                  f"{interval(cost['output_tokens'])} output tokens")
    print(f"Maximum fix rounds: {report['max_fix_rounds']}. Largest stage by maximum calls: "
          f"{report['largest_stage_by_max_calls'] or 'none'}.")
