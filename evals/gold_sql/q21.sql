-- Broadened diabetes: 44054006 OR any of the 8 'due to type 2 diabetes' complication codes, active in period.
WITH
denom AS (
  SELECT p.id AS patient FROM patients p
  WHERE (p.deathdate IS NULL OR p.deathdate >= DATE '2026-12-07')
    AND EXISTS (SELECT 1 FROM conditions c WHERE c.patient = p.id
                AND c.code IN ('44054006', '127013003', '90781000119102', '157141000119108', '368581000119106',
                               '1551000119108', '97331000119101', '1501000119109', '60951000119105')
                AND c.start < DATE '2026-12-07' AND (c.stop IS NULL OR c.stop >= DATE '2025-12-07'))
),
num AS (
  SELECT d.patient FROM denom d
  WHERE EXISTS (SELECT 1 FROM observations o WHERE o.patient = d.patient AND o.code = '4548-4'
                AND o.date >= DATE '2025-12-07' AND o.date < DATE '2026-12-07')
)
SELECT COUNT(*) AS denominator, COUNT(n.patient) AS numerator,
       ROUND(100.0 * COUNT(n.patient) / NULLIF(COUNT(*), 0), 1) AS rate_pct
FROM denom d LEFT JOIN num n ON n.patient = d.patient
