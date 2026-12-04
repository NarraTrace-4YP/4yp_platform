export async function main(created: any, checks: any[], neo4j: any) {
  const last = checks[checks.length - 1] ?? {}
  return {
    instance_id: created.instance_id,
    name: created.name,
    weknora_kb_id: created.kb_id,
    uploaded: created.uploaded,
    upload_failures: created.failed,
    documents: last.documents,
    failed_in_weknora: last.failed,
    pages_by_type: last.pages_by_type,
    saved: last.saved,
    checks: checks.length,
    // Reviews run again because WeKnora had dropped some of their work (4 Dec 2026), and
    // the final completeness check: complete, or the reviews still missing work.
    reruns: checks
      .filter((c) => c?.completeness?.rerun)
      .map((c) => ({
        round: c.completeness.round,
        reviews: c.completeness.rerun.map((r: any) => r.doc_id),
      })),
    completeness: last.completeness ?? null,
    // The to_neo4j step: its copy's counts, or the error if the copy failed (the build is fine).
    analysis_graph:
      neo4j?.copied?.[0] ?? (neo4j?.error ? { failed: neo4j.error.message ?? neo4j.error } : null),
  }
}
