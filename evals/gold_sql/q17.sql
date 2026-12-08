-- Diabetics; numerator: an A1c AND an LDL (18262-6) in period.
WITH
denom AS (
  SELECT p.id AS patient FROM patients p
  WHERE (p.deathdate IS NULL OR p.deathdate >= DATE '2026-12-07')
    AND EXISTS (SELECT 1 FROM conditions c WHERE c.patient = p.id AND c.code = '44054006'
                AND c.start < DATE '2026-12-07' AND (c.stop IS NULL OR c.stop >= DATE '2025-12-07'))
),
num AS (
  SELECT d.patient FROM denom d
  WHERE EXISTS (SELECT 1 FROM observations o WHERE o.patient = d.patient AND o.code = '4548-4'
                AND o.date >= DATE '2025-12-07' AND o.date < DATE '2026-12-07')
    AND EXISTS (SELECT 1 FROM observations o WHERE o.patient = d.patient AND o.code = '18262-6'
                AND o.date >= DATE '2025-12-07' AND o.date < DATE '2026-12-07')
)
SELECT COUNT(*) AS denominator, COUNT(n.patient) AS numerator,
       ROUND(100.0 * COUNT(n.patient) / NULLIF(COUNT(*), 0), 1) AS rate_pct
FROM denom d LEFT JOIN num n ON n.patient = d.patient
