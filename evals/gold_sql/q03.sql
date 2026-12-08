-- Population measure: alive, age >= 65 at period end, >= 1 encounter in period; numerator flu vaccine CVX 140 in period.
WITH
denom AS (
  SELECT p.id AS patient FROM patients p
  WHERE (p.deathdate IS NULL OR p.deathdate >= DATE '2026-12-07')
    AND date_sub('year', p.birthdate, DATE '2026-12-07') >= 65
    AND EXISTS (SELECT 1 FROM encounters e WHERE e.patient = p.id
                AND e.start >= DATE '2025-12-07' AND e.start < DATE '2026-12-07')
),
num AS (
  SELECT d.patient FROM denom d
  WHERE EXISTS (SELECT 1 FROM immunizations i WHERE i.patient = d.patient AND i.code = '140'
                AND i.date >= DATE '2025-12-07' AND i.date < DATE '2026-12-07')
)
SELECT COUNT(*) AS denominator, COUNT(n.patient) AS numerator,
       ROUND(100.0 * COUNT(n.patient) / NULLIF(COUNT(*), 0), 1) AS rate_pct
FROM denom d LEFT JOIN num n ON n.patient = d.patient
