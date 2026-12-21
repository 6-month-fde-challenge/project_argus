"""Stage 7b - Verbatim memorisation test (FR-ML-13), after distillation / quantisation and before acceptance.

The teacher explainer (explainer/merged; cpt/merged if no explainer was trained) and the explainer student
(explainer_student/merged) get `memorisation.samples` prefixes from the redacted training corpus (the
`memorisation.corpora` source kinds: free-text case notes and narratives) and continue greedily. A continuation that
reproduces >= `min_run` tokens of document-specific training text is a leak (argus_ft.memorisation). More than
`max_leak_rate` leaking probes fails the test, and acceptance turns NO-GO (FR-ML-13 objective).
With `memorisation.control` each tested model's untrained base model continues the same probes, and only what training
added counts (argus_ft.memorisation.summarise): on argus_prod_l40 the student, which never trained on these documents,
"leaked" on 5% of probes - predictable sentences of the synthetic notes, not memorised text.

Output: memorisation/report.json (counts, run lengths and document ids only - never the text).
"""
from __future__ import annotations

import json

import torch

from ..memorisation import longest_reproduced_run, ngram_doc_frequency, probes, summarise
from ..modeling import free_gpu, load_model, load_tokenizer

DEFAULT_CORPORA = ("investigator_notes", "chargeback_narratives")


def models_under_test(run_dir) -> dict[str, str]:
    teacher = run_dir / "explainer" / "merged"
    if not (teacher / "config.json").exists():
        teacher = run_dir / "cpt" / "merged"
    found = {"teacher": teacher, "explainer_student": run_dir / "explainer_student" / "merged"}
    return {name: str(p) for name, p in found.items() if (p / "config.json").exists()}


@torch.no_grad()
def continue_greedy(model, prefixes: list[list[int]], new_tokens: int, batch_size: int, pad_id: int) -> list[list[int]]:
    """Greedy continuations of equal-length prefixes (no padding needed), as token ids."""
    out = []
    for i in range(0, len(prefixes), batch_size):
        ids = torch.tensor(prefixes[i : i + batch_size], device=model.device)
        gen = model.generate(input_ids=ids, attention_mask=torch.ones_like(ids), max_new_tokens=new_tokens,
                             min_new_tokens=new_tokens, do_sample=False, pad_token_id=pad_id)
        out += gen[:, ids.shape[1]:].tolist()
    return out


def base_models(ctx) -> dict[str, str]:
    """The untrained model each tested model started from: the control of `memorisation.control`. The teacher's is
    the pilot winner (models.teacher if the pilot did not run), the student's models.student_explainer."""
    selected = ctx.run_dir / "pilot" / "selected.json"
    teacher = json.loads(selected.read_text()).get("teacher") if selected.exists() else None
    return {"teacher": teacher or ctx.cfg.models.teacher, "explainer_student": ctx.cfg.models.student_explainer}


def run(ctx) -> dict:
    c = ctx.cfg.get("memorisation") or {}
    n, max_df = int(c.get("min_run", 8)), int(c.get("max_doc_frequency", 1))
    corpora = set(c.get("corpora") or DEFAULT_CORPORA)
    docs = ctx.redacted("cpt")
    targets = models_under_test(ctx.run_dir)
    if not targets:
        raise RuntimeError("no explainer model to test: run cpt / sft_explainer / distill_explainer first")
    controlled = bool(c.get("control", False))
    bases = base_models(ctx) if controlled else {}

    runs: dict[str, list[dict]] = {}
    controls: dict[str, list[dict]] = {}
    control_cache: dict[tuple, list[list[int]]] = {}   # (base model, probe prefixes) -> continuations: each base once
    paths = {}
    for name, path in targets.items():
        tok = load_tokenizer(path)
        encoded = [(d["document_id"], d.get("source_kind"), tok(d["text"], add_special_tokens=False)["input_ids"])
                   for d in docs]
        df = ngram_doc_frequency((ids for _, _, ids in encoded), n)  # every training document: what is "rare"
        pool = [(doc_id, ids) for doc_id, kind, ids in encoded if kind in corpora] or \
               [(doc_id, ids) for doc_id, _, ids in encoded]
        todo = probes(pool, int(c.get("samples", 200)), int(c.get("prefix_tokens", 32)),
                      int(c.get("continuation_tokens", 32)), ctx.cfg.seed)
        model = load_model(path, "causal").eval()
        gens = continue_greedy(model, [p["prefix"] for p in todo], int(c.get("continuation_tokens", 32)),
                               int(c.get("batch_size", 8)), tok.pad_token_id)
        del model
        free_gpu()
        runs[name] = [{"document_id": p["document_id"], "offset": p["offset"],
                       "run": longest_reproduced_run(g, df, n, max_df),
                       "matches_truth": g[:n] == p["truth"][:n]} for p, g in zip(todo, gens)]
        if controlled:
            key = (bases[name], tuple(tuple(p["prefix"]) for p in todo))
            if key not in control_cache:
                base = load_model(bases[name], "causal").eval()
                control_cache[key] = continue_greedy(base, [p["prefix"] for p in todo],
                                                     int(c.get("continuation_tokens", 32)), int(c.get("batch_size", 8)),
                                                     tok.pad_token_id)
                del base
                free_gpu()
            controls[name] = [{"run": longest_reproduced_run(g, df, n, max_df)} for g in control_cache[key]]
        paths[name] = path
        ctx.events.emit("metric", name=f"memorisation_longest_run_{name}",
                        value=max((r["run"] for r in runs[name]), default=0))

    report = summarise(runs, n, max_df, float(c.get("max_leak_rate", 0.0)), controls if controlled else None)
    if controlled:
        for name in runs:
            report["models"][name]["control"]["base_model"] = bases[name]
    report["corpora"] = sorted(corpora)
    report["prefix_tokens"], report["continuation_tokens"] = int(c.get("prefix_tokens", 32)), int(c.get("continuation_tokens", 32))
    for name, path in paths.items():
        report["models"][name]["path"] = path
    ctx.save_json("memorisation/report.json", report)
    # Not raised: a failure is recorded and acceptance turns NO-GO (FR-ML-13), so the run still reports every number.
    return report
