"""Quote remaining portable model work from the runner's batches, jobs and cache checks."""

from collections import Counter, defaultdict
from dataclasses import replace

from run_pipeline import (BATCHES, BEFORE_CLEANUP, GATE_STEPS, RELEASE_BLOCKED, VALIDATION_RETRY_STEPS, CitationChanges, Job,
                          gate_accepts, read_record, version, versions)


def bounds(values, counts):
    if counts[1] is None:
        return [round(min(values) * counts[0], 3) if values else 0 if not counts[0] else None, None]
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

    def add(self, job, *, optional=False, extras=0, call_range=None, cached=None):
        p = self.pipeline
        if cached is None:
            cached = p.skipped(job, self.stale)
        calls = [0, 0] if cached else call_range or [int(not optional), 1 + extras]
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

    def late_claimcheck(self, producer, *, producer_pending):
        if not self.pipeline.config.hardest_step_checks:
            return
        from claimcheck import claim_batches, late_job, scoped_claims

        job = late_job(self.pipeline, producer)
        minimum, maximum = 0, None
        if not producer_pending and all(path.exists() for path, _ in job.inputs):
            before, after = (path.read_text() for path, _ in job.inputs[-2:])
            supported = {tuple(row) for path, dest in job.inputs
                         if dest.startswith("claim-history/")
                         for row in read_record(path).get("supported", [])}
            minimum = len(list(claim_batches(scoped_claims(before, after, supported=supported))))
            if producer.step == "gatefix":
                maximum = 2 * minimum
            elif not minimum:
                maximum = 0
        self.batch += 1
        cached = not producer_pending and self.pipeline.skipped(job, ())
        self.add(job, call_range=[0 if job.marker.exists() else minimum, maximum], cached=cached)

    def gate(self, steps):
        p = self.pipeline
        draft = p.assembly("gate")
        prior = previous = baseline = None
        optional = False
        draft_pending = False
        fixes = p.config.max_gate_rounds if "gatefix" in steps else 0
        if fixes is None:
            fixes = max(2, p.gate_status().get("round", 1) + 1)
        for n in range(1, fixes + 2):
            self.batch += 1
            jobs = p.jobs("gate", planning=draft_pending, gate_round=n, assembly=draft,
                          previous_draft=previous, prior_panel=prior)
            cached = [self.add(job, optional=optional) for job in jobs] if n > 1 or "gate" in steps else [True]
            if all(cached) and not optional:
                panel = p.gate_assessments(n)
                if gate_accepts(panel) and (p.config.gate_convergence or n > 1 or "gate" in steps or not fixes):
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
            self.late_claimcheck(fix, producer_pending=draft_pending)
            if draft_pending:
                self.stale.update(p.stale_steps({"gatefix"}) | {"gate"})
            prior = panel
            previous, draft = draft, fix.outputs[-1][0]
            if n == 1:
                baseline = draft

    def expand(self, steps):
        p = self.pipeline
        steps = set(p.scheduled_steps(steps, preview=True))
        if getattr(p, "reuse_citefinal_recheck", False):
            steps.discard("citefinal-recheck")
            from draft_layout_repair import findings_for
            if "credits" in steps and findings_for(p.assembly("credits").read_text(), p.draft_layout_limits()):
                folder = p.run_dir / "auto/pre-credits-repair/draft-layout-repair"
                self.add(Job("draft-layout-repair", folder, folder, "", p.config.settings("gatefix"), False, (), ()),
                         extras=1)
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
                if step not in selected or (step == "gatefix" and p.config.max_gate_rounds == 0):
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
                        if p.config.hardest_step_checks and "citefinal" not in steps:
                            from claimcheck import CITEFINAL_DRAFT
                            if (final.parent / CITEFINAL_DRAFT).is_file():
                                producer, = p.jobs("citefinal")
                                if producer.outputs[-1][0] == final:
                                    self.late_claimcheck(producer, producer_pending=False)
                        unchecked = final.with_name(BEFORE_CLEANUP + final.name)
                        diff = CitationChanges(p.assembly("citefinal"), final,
                                               unchecked=unchecked if unchecked.exists() else None).sentence_diff()
                        if not diff:
                            continue
                        optional = False
                jobs = p.jobs(step, planning=step == "paper" and step in self.stale, citation_diff=diff)
                for job in jobs:
                    extras = (2 if step in {"gatefix", "rewrite"} else
                              int(step in VALIDATION_RETRY_STEPS or step == "audit2" and
                                  p.config.strategy_writing and "rewrite" in self.stale
                                  or step == "strategy" and p.config.hardest_step_checks))
                    call_range = None
                    if step == "claimcheck":
                        from claimcheck import claim_batches, new_claims, scoped_claims
                        revised = p.assembly("rewrite")
                        draft = job.inputs[-1][0]
                        if "rewrite" in self.stale or not (revised.is_file() and draft.is_file()):
                            call_range = [0, None]
                        else:
                            before, after = revised.read_text(), draft.read_text()
                            items = (scoped_claims(before, after, first_round=True)
                                     if p.config.hardest_step_checks else new_claims(before, after))
                            n = len(list(claim_batches(items)))
                            call_range = [n, None] if n else [0, 0]
                    cached = self.add(job, optional=optional, extras=extras, call_range=call_range)
                    if step in {"gatefix", "citefinal"}:
                        self.late_claimcheck(job, producer_pending=not cached)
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
    pending = [stage for stage, cost in by_stage.items() if cost["calls"][1] != 0]
    return {"jobs": rows, **totals(rows), "by_stage": by_stage,
            "calls_per_role": {role: combine(calls) for role, calls in roles.items()},
            "max_fix_rounds": pipeline.config.max_gate_rounds if "gatefix" in steps else 0,
            "largest_stage_by_max_calls": max(pending, key=lambda s: (by_stage[s]["calls"][1] is None, by_stage[s]["calls"][1] or 0), default=None),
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
    cap = report["call_cap"]
    if cap is None:
        cap = "approval required for this saved plan" if report.get("call_cap_required") else "unlimited"
    print(f"Call cap: {cap}. "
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
          "Time and usage unknown. Allow one adjudication per round. Edition count is unknown at planning: one initial call per group of up to five uncached source editions, plus grouped retries of missing rows. Fully reused or empty inventories take zero calls. "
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
    fix_rounds = report["max_fix_rounds"]
    if fix_rounds is None:
        print("The forecast includes a finite set of gate rounds. Further rounds depend on convergence.")
    print(f"Maximum fix rounds: {fix_rounds if fix_rounds is not None else 'convergence-based'}. Largest stage by estimated calls: "
          f"{report['largest_stage_by_max_calls'] or 'none'}.")


def end_to_end(pipeline, report, source_editions):
    """Quote a fresh policy-7 closeout with a declared number of source editions."""
    from citation_inventory import EDITIONS_PER_CALL, edition_calls
    from release_review import panel
    from review_collateral import checker

    cfg = pipeline.config
    slots = panel(cfg)
    limit = pipeline.plan["review_workflow"].get("max_rounds")
    rounds = limit or 2
    state = {"slots": slots}
    if pipeline.plan["profile"] == "mixed":
        state["reviser_slot"] = "journal-1"
    if override := getattr(pipeline, "reviser_slot", None):
        state.update(reviser_slot=override, forced_reviser=override)
    rows = defaultdict(list)

    def add(stage, engine, low, high):
        rows[stage, engine["backend"], engine["model"], engine["effort"]].append([low, high])

    for job in report["jobs"]:
        add("draft/" + job["role"].split("/")[0], job, *job["calls"])
    for slot in slots.values():
        add("review/readers", slot["engine"], 1, 2 * rounds)
    add("review/adjudication", slots["journal-1"]["engine"], 1, 2 * rounds)
    add("review/repair", slots[state.get("reviser_slot", "journal-2")]["engine"], 0, 4 * (rounds - 1))
    add("review/independent-repair", slots[checker(state)]["engine"], 0, 4 * (rounds - 1))
    add("review/collateral", slots[checker(state)]["engine"], 0, 2 * (rounds - 1))
    add("review/delta", slots["adversarial-2"]["engine"], 0, 2 * (rounds - 1))
    if override and slots[override]["engine"]["backend"] == slots["adversarial-2"]["engine"]["backend"]:
        add("review/delta-additional", slots[checker(state)]["engine"], 0, 2 * (rounds - 1))
    citation_passes = edition_calls(source_editions)
    add("review/citations", vars(cfg.settings("lit")), 0, 2 * citation_passes * rounds)
    if pipeline.plan["release_layout"] == "required":
        add("review/layout", vars(cfg.settings("writer")), 1, 2)
        add("review/layout-abstract", slots[checker(state)]["engine"], 1, 4)
    add("release/approval-and-export", slots["journal-1"]["engine"], 0, 0)
    breakdown = [dict(stage=stage, backend=backend, model=model, effort=effort, calls=combine(counts))
                 for (stage, backend, model, effort), counts in rows.items()]
    calls = combine([row["calls"] for row in breakdown])
    return dict(source_editions=source_editions, max_rounds=limit, forecast_rounds=rounds, stages=breakdown,
                calls=calls,
                citation_editions_per_call=EDITIONS_PER_CALL, citation_initial_calls_per_round=citation_passes)


def show_end_to_end(report):
    print(f"End-to-end call forecast for policy 7, using {report['forecast_rounds']} rounds and "
          f"{report['source_editions']} source editions per round")
    for row in report["stages"]:
        engine = f"{row['backend']} {row['model']} {row['effort']}" if row["calls"][1] else ""
        print(f"  {row['stage']}  {engine}  {interval(row['calls'])} calls")
    print(f"Citation verification expects {report['citation_initial_calls_per_round']} initial calls per round "
          f"if every edition needs a check, up to {report['citation_editions_per_call']} editions per call. "
          "Unreachable and already verified editions can reduce that count.")
    print(f"Estimated total: {interval(report['calls'])} calls for this scenario.")
    if report["max_rounds"] is None:
        print("The actual number of rounds depends on convergence.")
    print("Allows one validation retry per review check and a second layout candidate. "
          "Owner-requested qualification checks, further retries and additional source editions need separate allowance.")
    print("Model time is uncalibrated. Suggested dispatch windows: 5400 s for drafting, "
          "1800 s per review invocation. A call in flight may finish after the window.")
