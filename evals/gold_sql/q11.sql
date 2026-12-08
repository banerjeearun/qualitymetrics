-- Diabetics; numerator: most recent BMI (39156-5) in period >= 30.
WITH
denom AS (
  SELECT p.id AS patient FROM patients p
  WHERE (p.deathdate IS NULL OR p.deathdate >= DATE '2026-12-07')
    AND EXISTS (SELECT 1 FROM conditions c WHERE c.patient = p.id AND c.code = '44054006'
                AND c.start < DATE '2026-12-07' AND (c.stop IS NULL OR c.stop >= DATE '2025-12-07'))
),
last_bmi AS (
  SELECT o.patient, o.value_num FROM observations o
  WHERE o.code = '39156-5' AND o.date >= DATE '2025-12-07' AND o.date < DATE '2026-12-07'
  QUALIFY row_number() OVER (PARTITION BY o.patient ORDER BY o.date DESC) = 1
),
num AS (SELECT d.patient FROM denom d JOIN last_bmi l ON l.patient = d.patient WHERE l.value_num >= 30)
SELECT COUNT(*) AS denominator, COUNT(n.patient) AS numerator,
       ROUND(100.0 * COUNT(n.patient) / NULLIF(COUNT(*), 0), 1) AS rate_pct
FROM denom d LEFT JOIN num n ON n.patient = d.patient
