# HAR-006 v4 OC amendment — draft for owner approval

**Status:** REJECTED on 2026-11-23 (see Outcome). Originally: DRAFT; not applied to the registered protocol and not an authorization for CORE windows.

**Outcome (2026-11-23).** The owner approved applying this amendment ([protocol section 21](HAR006_V4_PROTOCOL.md#21-oc-amendment-2026-11-23-approved-by-owner-applied-before-a-freeze)). The amended `--oc-check` still failed O6 (1.000 against 0.951) and O16 (0.660 against 0.510). By item 7 the amendment is rejected and the OC gate stays failed. HAR-006 v4 was closed as INVALID / NOT_REPRODUCIBLE ([protocol section 22](HAR006_V4_PROTOCOL.md#22-closure-status-2026-11-23)). No receipt of the amended run was committed. The implementation, including `benchmarks/context_har006_v4_oc.py`, is not on `production`; it is kept on the tag `archive/har006-v4-a` (`67cd2fd`), which exists only in the owner's local clone and is not pushed to origin as of 2026-12-07. The draft below is unchanged apart from the Status line.

## Reason

The first implementation of the section-15 planning model reproduces 18/20 rows within the registered tolerance, but O6 and O16 do not reproduce the printed operating characteristics:

| Row | Observed | Printed | Tolerance | Status |
|---|---:|---:|---:|---|
| O6 | 1.000 | 0.951 | 0.040 | fail |
| O16 | 0.660 | 0.510 | 0.090 | fail |

The protocol describes marginal distributions and coupling at a high level but does not fully pin the random-stream keys, shared latent effects, or the exact cross-family construction needed to reproduce these two values independently.

## Proposed clarification

This amendment does not change the benchmark outcome or any native measurement result. It makes the planning simulation reproducible before any CORE window:

1. **Scenario stream.** Each row uses `PCG64(SHA256("har-006-v4/oc/" + row_id + "/" + coupling)[:8])`, with row IDs `O1`–`O20` and coupling keys `independent` and `comonotone`.
2. **Genre effects.** Draw 48 `u_g` values, then 48 `v_g` values, then 48 `v'_g` values from the same named stream, in that order. Draw case effects in case-key order. No global RNG is shared between rows.
3. **Marginal calibration.** Every probability named in a scenario is a marginal probability after integrating the stated normal effects. The intercept is solved by 60-node Gauss–Hermite quadrature with bisection on `[-20, 20]` to absolute probability error `1e-12`.
4. **O6.** Use `q0 = 0.20`, `qA = 0.40`, and `qB = q0`. `U0_B`, `U_A` and `U_B` use the same `u_g + e_i` latent value and the comonotone uniform for each case. F is the perfect-fix scenario with p0 `0.02`; L is inert. The merge decision is computed from the full F/U/L case sets, not from H_U alone.
5. **O16.** Use `q0 = 0.05`, `qA = 0.07`, `qB = 0.12`. U0, U_A and U_B use the same latent `u_g + e_i`; each arm's marginal intercept is separately calibrated; coupling is independent unless the row explicitly says comonotone. F is the default perfect-fix scenario and L is inert. The full merge mapping is applied.
6. **Recorded values.** `--oc-check` writes the observed value, printed value, tolerance, row seed, coupling, calibration error and decision-count histogram for every row. It refuses if any row is outside tolerance or if the calibration error exceeds `1e-12`.
7. **No target fitting.** The implementation may not alter printed values, tolerance, row IDs or the merge mapping to obtain a pass. If O6 or O16 still fails after this clarification, the amendment is rejected and the OC remains failed.

## Required checks before adoption

- Independent clean-room implementation reproduces the O6 and O16 row seeds and marginal calibration.
- `--oc-check` passes all 20 rows at the registered replicate counts.
- The protocol history records this amendment before A' freeze.
- The owner explicitly accepts this amendment as part of decision 6 before the packet is rebuilt.

## Owner decision

Recommended: approve this clarification only if the clean-room implementation agrees and the printed O6/O16 values are independently reproduced. This draft does **not** authorize CORE, CI-runner changes, Window A/B, merge, or a measurement release.
