# NEC timesheet payroll rules (durable)

Canonical copy — this backend document is the single authority for NEC cycle
payroll rules. The frontend and workspace-root copies are pointers here.
Confirmed by the owner 2 October 2026 and 27 December 2026; code:
frontend `app/timesheets/calcTotals.ts` (`calcEmployeeTotals`,
`rosterNightAllowanceHours`) and `mergeEffectiveTimesheets.ts`. Period-specific
import data lives in import snapshots, not here.

## Cycle and ownership

- NEC payroll month runs **13th → 12th** (not calendar month).
- **Leaves** and **Overtime** are authoritative from their modules; scan
  columns are reconciliation only.
- Employee codes are **normalized** (e.g. `C1160`) when joining timesheets to
  the leave/overtime modules. Match against the current live Employees
  register, including temporary mine codes; timesheets use numeric database
  IDs. Never invent mine numbers or create employees from uncertain scans.
  Where a source record carries the stable `employee_db_id` stamped at
  create time (overtime always; leave since December 2026), that link is
  preferred and the normalized code is only the fallback for older rows. A
  mine number shared by two register rows never joins by code, and records
  that match nobody are counted for the user, never silently dropped. A
  Zimbabwe public holiday falling on a Sunday is also observed the following
  Monday (Boxing Day on Monday extends to Tuesday); Easter Sunday is a paid
  holiday like Easter Saturday.
- **Source inclusion (every cycle):** include **all non-rejected** Leaves and
  Overtime records — approved, pending and unsigned alike. Inclusion never
  signs or approves a source record; source modules retain ownership of
  approval and signature state. Pending/unsigned records count
  **provisionally** in payroll totals and must be labelled as such (grid:
  amber pending indicator with words; approved: green). Mixed states show
  both. Approval metadata is rebuilt from the source modules on each merge
  and is never stored on timesheet rows or drag-filled. (The earlier
  Aug–Sep 2026 one-period exception in `necModuleBatch.ts` is historical
  compatibility only.)

## Night shift allowance (confirmed 27 December 2026)

The paper night-shift column is the **night-shift allowance**, separate from
normal hours and from overtime pay. It is **automatic** — not a manual toggle.

- **Rostered hours** inside **18:00–06:00** from the rostered shift
  (start/end on the row) accrue allowance: 18:00–06:00 = 12h,
  18:00–04:00 = 10h, **03:00–06:00 = 3h**.
- **Qualifying overtime that extends that rostered night shift** also
  accrues allowance for its actual worked time inside the window: a rostered
  18:00–04:00 shift plus 04:00–06:00 overtime gives **12h** of allowance (the
  overtime is still also paid as overtime). Overlapping roster/overtime time
  counts **once** (union of intervals); overtime outside the window does
  not accrue; a gap between roster end and the overtime start breaks the
  extension.
- **Evidence requirement:** extension needs the rostered night shift itself
  (same person and payroll date, roster reaching into the window) and an
  overtime interval that overlaps or abuts it. An early start time or a
  generic overtime label alone is **not** evidence. **Callouts, breakdown
  overtime and emergency overtime never accrue** night allowance, even
  before 06:00; an overtime interval that does not extend the roster (no
  roster evidence, or a gap) likewise earns no allowance — it is still paid
  as overtime, and the record itself is the reconciliation evidence.
- Module overtime hours use stored `hours` or start/end when `hours` is null.
- **Legacy stored hours** (`nightshift_hours` with the allowance flag, as
  scan/import may store) count only when no roster times exist to compute
  from. With roster times, the computed figure is authoritative and stored
  excess never charges the same hours twice.
- Grid totals: `rosterNightAllowanceHours` → `nightAllowanceBonus`.

## Standby allowance (confirmed 27 December 2026)

- **8h per distinct standby period**, regardless of duration; two periods =
  16h. Never 8h per flagged day.
- Period evidence, strongest first: (1) roster `standby_periods` ranges on
  the shift assignment — explicitly separate adjacent ranges are distinct
  periods even when they touch; (2) a standby-type roster assignment;
  (3) manually flagged days, where consecutive calendar days are one period.
- A **date gap breaks the run even when no row is saved** for the gap date.
- Documented limit: manually flagged saved rows carry no segment identity,
  so adjacent manual days are always read as one continuous period.

## Normal hours

- Working days: preserve recorded normal hours (8 / 10 / 12 by role).
- **OFF** = 0 normal hours. **Blank ≠ OFF** — blank cells stay unresolved.
- **Leave** = 8 normal hours per day via the Leaves module (never duplicated
  from scans). Missing leave is a reconciliation issue, not a blank to fill.

## Worked public holidays (confirmed 27 December 2026)

- **Every hour worked on the holiday counts at 2.0×, and the normal shift
  hours are retained in Normal (and therefore Actual).** Example: a 10h
  shift plus 2h of overtime on a holiday is **10 Normal and 12 at 2.0×**.
  Usual 8h/day workers receive 10 normal hours on a worked holiday; 12h
  shift workers receive 12.
- Worked-holiday daily cells show the normal shift once; the premium appears
  only in the **2.0× total column**, never as a repeated extra line in the
  daily cell. Preserve module-sourced `holiday_overtime_hours` for
  calculation and audit; do not add the same premium twice — overlapping
  overtime is deduplicated within the 2.0× bucket (by source record), and
  overtime inside the shift is already in the normal hours.
- Import worked-holiday base rows with `status: work` and the premium
  mirrored from deduplicated module records. (Rows saved directly with
  `holiday` status follow the same rule in current code: normal hours stay
  in Normal/Actual and all worked hours are at 2.0×.)
- **Non-worked paid holidays** are separate: 8 normal hours credited, nothing
  at 2.0×. Leave does not become a worked holiday.
- Historical note: on 2 October 2026 the owner designated 15 September 2026
  as a worked holiday for the October NEC import.

## Period totals (Actual / Reg / overtime)

Single source: **frontend repo** `app/timesheets/calcTotals.ts`
(`calcEmployeeTotals`) — grid, summaries, day cards and exports must all use
it and agree.

- **Actual** = uncapped sum of **normal** (`regular_hours`) for the period
  (includes leave-as-8h and worked-holiday normal hours). Excludes worked
  **weekends** (2.0× column only). Actual is a **reporting** figure; it stays
  full even when hours exceed 208.
- **Reg** = `min(Actual, 208)` — payable regular cap. **NEC exception:** if
  the employee has **no Absent** days in the period, **Reg defaults to 208**
  even when Actual is below 208 (shift pattern + normal **Off** rest days do
  not block this — only deliberate **Absent** does).
- **Normal excess** = `max(Actual − 208, 0)` — allocated to **1.5×**, not
  subtracted from Actual (always from Actual, not from the Reg floor).
- **1.5×** = normal excess **plus** module `overtime_hours` (additional OT
  from the Overtime module). Excel export: single **OT 1.5×** column with
  formula `MAX(0, Actual h − 208) + h1 + h2 + …` — one `+term` per eligible
  non-rejected 1.5× OT line (chronological); extend in the formula bar for
  manual 1.5× hours (no extra column). Do not persist excess on rows and add
  it again at render time.
- **2.0×** = worked-weekend day totals, every worked hour on worked holidays,
  plus `holiday_overtime_hours` on ordinary days; other categories stay
  separate.
- **Payable total** = Reg + 1.5× + 2.0× + night + standby + night allowance
  (Actual is not added again).

## API completeness

- Timesheet list and stats endpoints must **paginate** past PostgREST's
  1000-row default; an unpaginated fetch drops the **earliest dates** in a
  dense NEC period when ordered newest-first.

## Import tooling

- Review JSON: Codex `NEC-timesheets-*-review.json` (not an API payload).
- Apply: `scripts/nec_timesheet_import.py --apply` (snapshots under
  `data/nec_import_snapshots/` for rollback). See
  [NEC_TIMESHEET_IMPORT.md](./NEC_TIMESHEET_IMPORT.md).
