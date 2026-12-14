# Huber & Sons Building Services

## Preventive Maintenance SOP — Davenlow Mill Workshops (Site DB-2)

**Document ID:** HBS-SOP-014
**Revision:** 6
**Effective date:** 2027-01-05
**Prepared by:** R. Ellcott, Maintenance Planner (r.ellcott@huberandsons.example.com)
**Approved by:** M. Tarver-Huber, Operations Director (m.tarver@huberandsons.example.com)
**Review cycle:** every 12 months, or after any reportable incident on site

---

## 1. Purpose and scope

This procedure covers all routine preventive maintenance performed by Huber & Sons
Building Services staff at the Davenlow Mill Workshops site (referred to below as
"the site"). It applies to the shared mechanical plant in the east and west wings:
circulation pumps, air-handling units, the pressurisation set, and the two buffer
tanks in the plant room. It does not cover the kitchen extraction canopy or the
roof-mounted photovoltaic array; those are maintained under separate contracts by
the landlord's own contractors.

The goal of this SOP is to keep plant availability above 99 percent during
workshop opening hours (07:00–19:00, Monday to Saturday) while staying inside the
budgeted labour allocation of 46 technician-hours per month.

## 2. Roles and qualifications

- **Duty technician** — performs the monthly and quarterly rounds described in
  Section 5. Must hold a current site induction badge and the in-house plant
  familiarisation certificate (course PL-3, refreshed every two years).
- **Senior technician** — reviews completed log sheets, signs off conditional
  rule escalations, and owns the spare-parts cupboard inventory.
- **Maintenance planner** — schedules the rounds, tracks overdue tasks, and
  issues the revised interval ladder when the manufacturer guidance changes.

No person may work alone on the pressurisation set. Two qualified staff must be
present for any task that involves opening the expansion vessel.

## 3. Equipment covered

The following fictional equipment references are used throughout this document:

| Tag | Equipment | Location | Installed |
|---|---|---|---|
| MP-01 | Aldervane P-40 circulation pump, east loop | Plant room, bay 1 | 2019-04 |
| MP-02 | Aldervane P-40 circulation pump, west loop | Plant room, bay 2 | 2019-04 |
| AH-01 | Oakmere AH-120 air-handling unit, east wing | Roof plant deck | 2020-09 |
| AH-02 | Oakmere AH-115 air-handling unit, west wing | Roof plant deck | 2021-02 |
| PS-01 | Dunlow PS-6 pressurisation set | Plant room, bay 3 | 2018-11 |
| BT-01 | Site buffer tank, 800 L | Plant room, bay 4 | 2018-11 |
| BT-02 | Site buffer tank, 500 L | Plant room, bay 4 | 2018-11 |

Spare parts are held in the locked cupboard in the plant room. The key is held
by the senior technician and a duplicate hangs in the site office key cabinet.

## 4. Service interval ladder

The interval ladder below defines the minimum service frequency for each
equipment class. The planner may shorten an interval at any time; intervals may
only be lengthened with the written approval of the operations director.

| Tier | Equipment class | Interval | Standard tasks |
|---|---|---|---|
| Tier 1 | Circulation pumps (MP-01, MP-02) | Monthly | Visual check, vibration listen-out, seal drip check, log readings |
| Tier 2 | Air-handling units (AH-01, AH-02) | Monthly | Filter differential pressure reading, belt visual check, condensate tray flush |
| Tier 3 | Pressurisation set (PS-01) | Quarterly | System pressure check, vessel pre-charge check, safety valve lift test |
| Tier 4 | Buffer tanks (BT-01, BT-02) | Quarterly | Insulation jacket check, drain-down sample, sediment inspection |
| Tier 5 | All plant | Annually | Full strip-down service, thermographic survey, alignment check |

A round is "on time" when it is completed within five working days either side
of the scheduled date. Anything later is recorded as overdue and reported at the
Monday operations meeting.

## 5. Standard procedures

### 5.1 Monthly pump round (MP-01, MP-02)

1. Notify workshop coordinators in both wings that a short pump outage may
   occur.
2. Lock out the pump isolator and fit your personal lock. Verify zero energy
   with the plant-room meter.
3. Remove the pump guard and inspect the coupling insert for cracking.
4. Check the shaft seal area. A light weep of up to one drop per minute is
   acceptable; anything more must be logged as a defect.
5. Restore power, start the pump, and record the discharge pressure at the
   panel gauge. Ignore the first five seconds of the pressure reading while
   the gauge settles, then take the value that the needle holds steady.
6. Listen for cavitation at both the pump and the nearest pipework. Record
   "quiet" or describe the noise in the log sheet.
7. Wipe the drip tray and confirm the tray drain is clear.

**Skip Step 3 entirely when servicing the MP-02 pump; the west-loop unit was
fitted with a guarded coupling in 2026 and has no removable guard.** All other
steps apply unchanged to both pumps.

### 5.2 Monthly air-handling unit round (AH-01, AH-02)

1. Access the roof plant deck using the external stair only. The ladder route
   is closed after the 2026 handrail repair.
2. Record the filter differential pressure from each unit's manometer. The
   change-out threshold is 180 Pa; see conditional rule CR-2.
3. Inspect drive belts for glazing or fraying. Do not adjust tension during
   the monthly round; tension adjustment belongs to the annual service.
4. Flush the condensate tray with clean water and confirm free flow to the
   gully.
5. Confirm that the frost-protection setpoint on the unit controller still
   reads 4 degrees Celsius. If it does not, restore it and note the deviation
   in the log sheet.

Always close and latch the unit access doors before leaving the deck. An
unlatched door trips the run-permissive and both wings lose supply air.

### 5.3 Quarterly pressurisation set round (PS-01)

1. Two qualified staff attend. Confirm both hold a current PL-3 certificate.
2. Record system cold-fill pressure. The normal band is 1.2 to 1.5 bar.
3. Isolate the set and open the make-up valve for the pre-charge check.
   Ignore any transient needle movement caused by the valve opening itself;
   the pre-charge value is only valid once the needle has been still for a
   full minute.
4. Compare the vessel pre-charge against the 1.0 bar nameplate value.
5. Perform the safety valve lift test using the test lever, and confirm the
   valve reseats without weeping.
6. Return the set to service, bring the system back into the normal band, and
   record final pressure, pre-charge, and reseat observations.

### 5.4 Quarterly buffer tank round (BT-01, BT-02)

1. Inspect the insulation jacket and vapour barrier for tears or damp patches.
2. Take a drain-down water sample into the site sample bottle and label it
   with the tank tag and the date.
3. Open the sediment port and check for accumulated sludge. More than 15 mm
   of sediment triggers conditional rule CR-4.
4. Close and torque the sediment port to 25 Nm using the calibrated wrench
   from the site office.

## 6. Conditional rules

The following rules are mandatory. A conditional rule that fires must be
recorded in the log sheet with the rule reference, the observed value, and the
action taken.

- **CR-1.** If a pump's discharge pressure at steady reading is below 1.8 bar,
  the duty technician must stop the round, return the pump to standby, and
  raise a priority-2 defect the same day.
- **CR-2.** If an air-handling unit's filter differential pressure exceeds
  180 Pa, replace the filter bank before leaving site and record the old and
  new readings. Never restart the unit with a filter bank above the
  threshold.
- **CR-3.** If the vessel pre-charge on PS-01 measures below 0.8 bar, the set
  must not be returned to service until the vessel has been recharged to
  1.0 bar by the senior technician.
- **CR-4.** If sediment in a buffer tank exceeds 15 mm, schedule a full
  drain-down and clean within ten working days and inform the workshop
  coordinators of the planned hot-water outage.
- **CR-5.** If the safety valve on PS-01 fails to reseat cleanly, treat the
  set as unavailable, fit the loan set from the Wrenholt depot, and notify
  the maintenance planner before the end of the shift.
- **CR-6.** If any round finds an unlatched access door, a missing lock-out
  tag, or an out-of-range frost-protection setpoint, record it as a
  procedural deviation and brief the finding at the Monday operations
  meeting, regardless of whether plant performance was affected.

## 7. Defect priority ladder

Defects raised during or between rounds are graded on the ladder below. The
grade determines the response time and who is informed.

| Grade | Definition | Response target | Notify |
|---|---|---|---|
| Priority 1 | Loss of heating or ventilation to an occupied wing, or any safety-valve failure | Same shift | Operations director and workshop coordinators |
| Priority 2 | Redundancy lost, or a value inside 10 percent of a CR threshold | Next working day | Senior technician |
| Priority 3 | Cosmetic or monitoring-only findings, no loss of capability | Next monthly round | Log sheet only |
| Priority 4 | Improvement suggestions and observation notes | Reviewed at annual service | Maintenance planner |

A defect may be regraded once, by the senior technician, with the reason
written on the defect record. Regrading a Priority 1 defect downward always
requires the operations director's signature.

## 8. Logging and records

Every completed round is written on form HBS-LOG-2 and filed in the site
office binder the same day. The planner transfers the readings into the
maintenance register by the following Friday. Records are retained for five
years. Do not erase original entries; corrections are made with a single
strike-through, initialled and dated.

Electronic copies are stored in the shared drive under
`Sites/Davenlow/Plant records/`. Access is limited to Huber & Sons staff with
a current site induction. Questions about record retention go to the planner
at planner@huberandsons.example.com.

## 9. Safety notes

- Isolate, lock, and verify before removing any guard or panel.
- Roof access is by the external stair only, in daylight or under the deck
  lighting. Single-person roof work is not permitted.
- Water samples and drained tank water are non-potable; wear the nitrile
  gloves from the plant-room PPE box.
- Report any near miss on the HBS-NM-1 form within 24 hours to
  safety@huberandsons.example.com.

## 10. Contacts

| Role | Name | E-mail | Phone (site line) |
|---|---|---|---|
| Maintenance planner | R. Ellcott | r.ellcott@huberandsons.example.com | 01632 960118 |
| Senior technician | J. Ammervale | j.ammervale@huberandsons.example.com | 01632 960121 |
| Operations director | M. Tarver-Huber | m.tarver@huberandsons.example.com | 01632 960104 |
| Wrenholt depot (loan plant) | Depot desk | depot@wrenholt.example.org | 01632 960207 |

All phone numbers above use the reserved fictional 01632 range. This document
is the controlled copy; printed copies are uncontrolled after 30 days.
