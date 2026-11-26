/**
 * PrincipiaBlastFoam policy plugin for DeepSeek Harness.
 *
 * The module intentionally uses only the documented `ctx.systemPrompt` surface
 * at runtime. Keeping the compiled plugin dependency-free prevents a second,
 * incompatible Cordis copy from entering an installed DSH profile.
 */

export const name = 'principia-blastfoam-policy'
export const inject = ['systemPrompt'] as const

interface PromptSection {
  readonly name: string
  readonly order: number
  readonly text: string
}

interface SystemPromptService {
  getSectionOrder(name: 'TEAM_POLICY'): number
  section(section: PromptSection): () => void
}

/** The exact service surface consumed by this plugin. */
export interface PrincipiaContext {
  readonly systemPrompt: SystemPromptService
}

export const PRINCIPIA_POLICY = `PrincipiaBlastFoam workflow policy:
- Prefer simulation_cli execute/status/logs/cancel for simulation commands. General shell remains available for other operations. This service does not plan research or change physical/numerical conditions. Use status() for deployed boundaries and software versions.
- Treat physical analysis, case setup, solver execution, post-processing, and review as ordered phase gates. Do not claim a later phase succeeded when an earlier required phase failed.
- Use ordinary read/search tools for public tutorial inputs; use principia_domain only for deterministic case and evidence operations. Cite the selected case paths and retrieved files in the workflow evidence.
- Keep generated cases and reports inside the active workspace. Never modify OpenFOAM or blastFoam installation sources as part of a case task.
- Preserve the deterministic artifact contract. A completed run must account for physics_report.md, execution_report.md, execution_status.json, post_processing_report.md, review_report.md, workflow_evidence.md, and artifact_contract.json. Mark an unavailable artifact explicitly instead of fabricating it.
- The review phase is independent and read-only. It returns structured review content to the parent; a deterministic writer or the parent materializes review_report.md, workflow_evidence.md, and artifact_contract.json after preserving the reviewer response verbatim.
- Treat successful process exit as necessary but insufficient: verify solver log health, expected time directories, required fields, finite values, and artifact provenance before reporting success.`

export const PRINCIPIA_TARGET_STATE_POLICY = `PrincipiaBlastFoam target-state execution policy:
- Read TASK.md, conditions.json, and runtime/RUNTIME.md first to align on initial state S0, task goal T, target state S*, and deployed Linux/HPC boundaries.
- Run blast_preflight_check (and case_digest / edit_case_dictionaries when editing OpenFOAM dictionaries) before invoking any solver. Resolve JWL, detonation-point, boundary-patch, decomposition, or integer timeStep writeInterval errors prior to execution.
- Execute mesh generation, field initialization, bounded local runs, decomposition, and HPC parallel blastFoam runs via simulation_cli execute/status/logs/cancel. Never modify locked physical parameters (charge mass, standoff, probe locations, or endTime) to fake completion.
- Verify solver completion via logs (End marker, zero FOAM FATAL errors, finite values) and extract probe overpressure peaks, arrival times, and positive-phase impulses deterministically with pressure_probe_summary using the task's ambient_pa.
- Maintain strict input vs native provenance separation: delivery/case/ must preserve the exact executed input dictionaries (never overwrite inputs with node-rewritten fields), and delivery/postprocess.py must deterministically reproduce delivery/summary.json from native probe outputs in a clean directory. Deliver only the files requested by TASK.md without generating unrequested multi-report files.`

/** Register stable, model-visible workflow and artifact requirements. */
export function apply(ctx: PrincipiaContext): void {
  const proc = (globalThis as { process?: { env?: Record<string, string | undefined> } }).process
  const mode = proc?.env?.PRINCIPIA_WORKFLOW_MODE?.trim().toLowerCase()
  const policyText = mode === 'target_state' ? PRINCIPIA_TARGET_STATE_POLICY : PRINCIPIA_POLICY
  ctx.systemPrompt.section({
    name: 'principia-blastfoam:workflow-policy',
    order: ctx.systemPrompt.getSectionOrder('TEAM_POLICY'),
    text: policyText,
  })
}
