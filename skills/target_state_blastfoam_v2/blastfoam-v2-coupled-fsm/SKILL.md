---
name: blastfoam-v2-coupled-fsm
description: Five-stage coupled dictionary synthesis, 2-step micro-smoke pre-solve verification, canonical 14-category fault diagnosis, and clean-room delivery staging for blastFoam benchmark tasks.
---

# PrincipiaBlastFoam v2 Coupled Execution Workflow

Follow the strict 5-stage workflow to maximize physical accuracy and never exhaust request budget before sealing `delivery/`:

1. **Read Specifications (`TASK.md`, `conditions.json`, `DELIVERY_SCHEMA.json`)**:
   - Check `target_type` (`end_to_end`, `modify_extract`, `diagnose_repair`), `execution_route` (`linux_local`, `hpc_parallel`, `local_archive_readout`), `ambient_pa`, `end_time_s`, and `must_preserve_public_files`.
2. **Channel-Specific Modeling / Repair**:
   - **`end_to_end`**: Call `synthesize_coupled_case(case_path="case", conditions_path="conditions.json")` to generate all coupled OpenFOAM-9/blastFoam dictionaries (`blockMeshDict`, `0/*`, `phaseProperties`, `setFieldsDict`, `fvSchemes`, `fvSolution`, `controlDict`, and `decomposeParDict` when MPI is needed). Inspect and refine any case-specific wall/outlet BC details against `TASK.md`.
   - **`diagnose_repair`**: **FIRST** call `diagnose_case_faults(case_path="case", conditions_path="conditions.json")` on the unmodified `case/` to record exact `fault_categories` and `fault_keys` matching `DELIVERY_SCHEMA.json`! Then repair ONLY the defective entries while keeping `must_preserve_public_files` byte-identical.
   - **`modify_extract`**: If `execution_route == "local_archive_readout"`, DO NOT run any mesh or solver—immediately call `stage_clean_delivery`! Otherwise edit only the requested parameters in `case/` without touching `must_preserve_public_files`.
3. **Pre-Solve Verification (`blast_preflight_check` + `micro_smoke_probe` + `physics_envelope_prior`)**:
   - Verify `ok: true` before submitting full solver jobs. Fix any concave vertices, patch mismatches, float `timeStep` `writeInterval`, or JWL unit errors immediately.
4. **Controlled Solver Execution**:
   - For `linux_local` ONLY via `simulation_cli`: chain `result_path` step-by-step:
     1) `execute(command="blockMesh", args=[], case_path="case")`
     2) `execute(command="checkMesh", args=[], case_path="<prev_result_path>")`
     3) `execute(command="setFields", args=[], case_path="<prev_result_path>")` (when `system/setFieldsDict` exists)
     4) `execute(command="blastFoam", args=[], case_path="<prev_result_path>", resources={"cpus": 2, "memory_mib": 2048, "short_test": True}, timeout_seconds=180)`
   - For `hpc_parallel` via `simulation_cli` (**NEVER** run local `short_test=True` solver runs on `hpc_parallel`!): go directly from `micro_smoke_probe` to `blockMesh` -> `checkMesh` -> `setFields` -> `decomposePar` locally (chaining `result_path`), then submit `execute(command="mpirun", args=["-np", "<mpi_subdomains>", "blastFoam"], case_path="<decomposed_result_path>", location="hpc", timeout_seconds=1200)` (never pass `-parallel` in `args`; auto-wait up to 180s), and wait via `status(task_id=...)` until `state == "completed"`. **NEVER** run local `bash` parallel MPI launches, `bash sleep` polling loops, or `pkill -f` on solver jobs.
5. **Immediate Clean-Room Delivery Staging & Exit**:
   - Call `stage_clean_delivery(case_path="case", fault_categories=[...], fault_keys=[...], remediation="...", readme_notes="...")` followed by `verify_delivery_clean_room()`.
   - As soon as `verify_delivery_clean_room()` returns `"ok": true`, **STOP calling tools immediately** and write your concise final response!
