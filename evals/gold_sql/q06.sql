-- Population measure: alive adults (>= 18) with an encounter in period; numerator BMI (39156-5) recorded in period.
WITH
denom AS (
  SELECT p.id AS patient FROM patients p
  WHERE (p.deathdate IS NULL OR p.deathdate >= DATE '2026-12-07')
    AND date_sub('year', p.birthdate, DATE '2026-12-07') >= 18
    AND EXISTS (SELECT 1 FROM encounters e WHERE e.patient = p.id
                AND e.start >= DATE '2025-12-07' AND e.start < DATE '2026-12-07')
),
num AS (
  SELECT d.patient FROM denom d
  WHERE EXISTS (SELECT 1 FROM observations o WHERE o.patient = d.patient AND o.code = '39156-5'
                AND o.date >= DATE '2025-12-07' AND o.date < DATE '2026-12-07')
)
SELECT COUNT(*) AS denominator, COUNT(n.patient) AS numerator,
       ROUND(100.0 * COUNT(n.patient) / NULLIF(COUNT(*), 0), 1) AS rate_pct
FROM denom d LEFT JOIN num n ON n.patient = d.patient
