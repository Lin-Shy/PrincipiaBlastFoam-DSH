"""Opt-in Chapter 2 Source-Aware Knowledge Graph read-only public corpus retriever for Chapter 3 ablations.

Strictly isolated from `chapter2-knowledge-qa` workspace and strictly bounded to public
`BlastFoam_User_Guide` + upstream `blastFoam_tutorials` (`public_blastfoam_kg_snapshot.json`).
Disabled by default (`PRINCIPIA_ENABLE_CH2_KG=0`); enabled only in the `+Ch2 KG` pilot and
ablation variant to empirically measure cross-chapter retrieval ROI vs token/turn cost.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any

DEFAULT_KG_SNAPSHOT = Path("/opt/c3-public-blastfoam-kg/public_blastfoam_kg_snapshot.json")
FALLBACK_KG_SNAPSHOT = Path(__file__).resolve().parents[2] / "docs/public_blastfoam_kg_snapshot.json"


def _tokenize(text: str) -> set[str]:
    return {t.lower() for t in re.findall(r"[A-Za-z0-9_.]{2,}", text)}


def query_public_blastfoam_kg(
    query: str,
    solver_filter: str = "",
    top_k: int = 4,
) -> dict[str, Any]:
    """Traverse public Source-Aware Knowledge Graph (conditional rules, manual nodes, upstream tutorials)."""
    snap_p = Path(os.getenv("PRINCIPIA_CH2_KG_PATH", str(DEFAULT_KG_SNAPSHOT)))
    if not snap_p.is_file():
        snap_p = FALLBACK_KG_SNAPSHOT
    if not snap_p.is_file():
        return {"ok": False, "error": f"Public KG snapshot not found at {snap_p}"}

    kg = json.loads(snap_p.read_text(encoding="utf-8"))
    q_toks = _tokenize(query)
    if solver_filter:
        q_toks |= _tokenize(solver_filter)

    # Expand synonyms from Chapter 2 domain_terms graph
    terms_obj = kg.get("domain_terms") or {}
    if isinstance(terms_obj, dict):
        for k, aliases in terms_obj.items():
            grp = _tokenize(str(k)) | (_tokenize(" ".join(str(x) for x in aliases)) if isinstance(aliases, list) else _tokenize(str(aliases)))
            if q_toks & grp:
                q_toks |= grp

    # 1. Score conditional dependency rules
    matched_rules: list[dict[str, Any]] = []
    for r in kg.get("conditional_rules") or []:
        r_txt = json.dumps(r, ensure_ascii=False)
        score = len(q_toks & _tokenize(r_txt))
        if score > 0:
            matched_rules.append({
                "rule_id": r.get("id"),
                "score": score,
                "required_files": r.get("required_files"),
                "semantics": r.get("required_files_semantics"),
                "requirements": [
                    {"target": req.get("target"), "entry": req.get("entry"), "requirement": req.get("requirement")}
                    for req in (r.get("requirements") or [])
                ],
            })
    matched_rules.sort(key=lambda x: x["score"], reverse=True)

    # 2. Score manual section nodes
    scored_manual: list[tuple[int, dict[str, Any]]] = []
    for node in kg.get("manual_nodes") or []:
        title_toks = _tokenize(node.get("title", ""))
        body_toks = _tokenize(node.get("text", ""))
        sc = 3 * len(q_toks & title_toks) + len(q_toks & body_toks)
        if sc > 0:
            scored_manual.append((sc, node))
    scored_manual.sort(key=lambda x: x[0], reverse=True)

    # 3. Score upstream tutorial case dictionary structures
    scored_tuts: list[tuple[int, dict[str, Any]]] = []
    for tc in kg.get("tutorial_case_nodes") or []:
        if solver_filter and solver_filter.lower() not in tc.get("solver", "").lower():
            continue
        cid_toks = _tokenize(tc.get("case_id", ""))
        ex_toks = _tokenize(" ".join((tc.get("excerpts") or {}).values()))
        sc = 4 * len(q_toks & cid_toks) + len(q_toks & ex_toks)
        if sc > 0:
            scored_tuts.append((sc, tc))
    scored_tuts.sort(key=lambda x: x[0], reverse=True)

    k = max(1, min(int(top_k), 6))
    return {
        "ok": True,
        "source_graph_scope": kg.get("sources_scope"),
        "conditional_requirements": matched_rules[:3],
        "manual_evidence": [
            {"source_doc": n["doc"], "section": n["title"], "relevance": sc, "excerpt": n["text"][:1200]}
            for sc, n in scored_manual[:k]
        ],
        "upstream_tutorial_structures": [
            {
                "tutorial_case": t["case_id"],
                "dictionaries": t["dictionaries"],
                "key_excerpts": {
                    dk: dv[:700]
                    for dk, dv in list((t.get("excerpts") or {}).items())[:3]
                },
            }
            for sc, t in scored_tuts[: max(1, k // 2)]
        ],
    }
