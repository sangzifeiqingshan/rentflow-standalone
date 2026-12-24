"""Map bill observations to existing artifact fields without changing any state."""

import json

MAPPING_VERSION = "rentflow-artifacts.v1"
ARTIFACT_KINDS = {
    "utility_bill": ("water", "electricity"),
    "internet_bill": ("internet",),
    "garbage_bill": ("waste",),
}


def project_artifacts(result, requirements=None):
    """Return payload drafts for the existing artifact API, never stage snapshots.

    In particular, do not call apply_turn with missing statuses: that API takes a
    full snapshot, defaulting omitted items to pending. Verified flags belong to
    their existing owner and are deliberately absent from these partial updates.
    """
    evidence = {e["id"]: e for e in result["evidence"]}
    sources = {s["id"]: s for s in result["sources"]}
    metadata = {m.get("source_id"): m for m in result["attachments"]}
    updates, observations = [], []
    context = result["context"]
    conversation_key = context.get("conversation_key")
    known_required = {r["kind"] for r in requirements or [] if r["required"]}
    for artifact_type, kinds in ARTIFACT_KINDS.items():
        documents = [m for m in result["materials"] if set(kinds) & set(m["covers"])]
        if not documents:
            continue
        observed = sorted({k for m in documents for k in m["covers"] if k in kinds})
        parsed = {k for m in documents if m["status"] == "parsed" for k in m["covers"] if k in kinds}
        # With no full checklist, retain both subtypes under the legacy utility bucket.
        needed = set(kinds) & known_required if requirements else set(kinds)
        if not needed:
            needed = set(kinds)
        enough = bool(needed) and needed <= parsed
        assessment_rows = [r for r in result["requirements_assessment"]["items"] if r["kind"] in needed]
        content_status = "not_evaluated" if not assessment_rows else "satisfied" if all(
            r["status"] == "satisfied" for r in assessment_rows) else "partial"
        refs = list(dict.fromkeys(ref for doc in documents for ref in doc["evidence_refs"]))
        filenames, attachment_ids = [], []
        for doc in documents:
            meta = metadata.get(doc["source_id"], {})
            if meta.get("filename") and meta["filename"] not in filenames:
                filenames.append(meta["filename"])
            if meta.get("attachment_id") and meta["attachment_id"] not in attachment_ids:
                attachment_ids.append(meta["attachment_id"])
        notes = {"mapping_version": MAPPING_VERSION, "analysis_id": result.get("analysis_id"),
                 "observed_kinds": observed, "missing_kinds": sorted(needed - parsed),
                 "content_assessment_status": content_status,
                 "evidence_refs": refs[:10], "attachment_ids": attachment_ids[:10],
                 "meaning": "received is document receipt, not authenticity or stage completion"}
        update = {"artifact_type": artifact_type, "status": "received" if enough else "in_progress",
                  "actor": "ai", "source": "mail_intent_analysis",
                  "evidence": "\n".join(
                      f"{ref} [{sources[evidence[ref]['source_id']]['label']}]: {evidence[ref]['quote']}"
                      for ref in refs)[:4000],
                  "notes": json.dumps(notes, ensure_ascii=False)}
        if conversation_key:
            update["conversation_key"] = conversation_key
        if filenames:
            update["file_name"] = " / ".join(filenames)[:500]
        if len(attachment_ids) == 1:
            update["attachment_id"] = attachment_ids[0]
        updates.append(update)
        observations.append({"artifact_type": artifact_type, **notes})
    return {"mapping_version": MAPPING_VERSION,
            "status": "not_applicable" if not updates else "payload_ready" if conversation_key else "mapping_required",
            "target_endpoint": "/api/v1/integrations/rentflow/progress/artifacts",
            "artifact_updates": updates, "observations": observations,
            "progress_write_performed": False, "automatic_stage_update": False,
            "requires_merge_with_existing_artifacts": True,
            "warning": "这里只生成局部材料更新草案；不提交完整turn快照，不改核验标记或七阶段状态"}
