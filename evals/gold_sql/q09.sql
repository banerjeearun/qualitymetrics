-- Hypertensives; numerator: most recent systolic < 140 AND most recent diastolic < 90. By age band at period end.
WITH
denom AS (
  SELECT p.id AS patient, date_sub('year', p.birthdate, DATE '2026-12-07') AS age FROM patients p
  WHERE (p.deathdate IS NULL OR p.deathdate >= DATE '2026-12-07')
    AND EXISTS (SELECT 1 FROM conditions c WHERE c.patient = p.id AND c.code = '59621000'
                AND c.start < DATE '2026-12-07' AND (c.stop IS NULL OR c.stop >= DATE '2025-12-07'))
),
last_sys AS (
  SELECT o.patient, o.value_num FROM observations o
  WHERE o.code = '8480-6' AND o.date >= DATE '2025-12-07' AND o.date < DATE '2026-12-07'
  QUALIFY row_number() OVER (PARTITION BY o.patient ORDER BY o.date DESC) = 1
),
last_dia AS (
  SELECT o.patient, o.value_num FROM observations o
  WHERE o.code = '8462-4' AND o.date >= DATE '2025-12-07' AND o.date < DATE '2026-12-07'
  QUALIFY row_number() OVER (PARTITION BY o.patient ORDER BY o.date DESC) = 1
),
num AS (
  SELECT d.patient FROM denom d
  WHERE EXISTS (SELECT 1 FROM last_sys s WHERE s.patient = d.patient AND s.value_num < 140)
    AND EXISTS (SELECT 1 FROM last_dia a WHERE a.patient = d.patient AND a.value_num < 90)
)
SELECT CASE WHEN d.age < 18 THEN '0-17' WHEN d.age < 45 THEN '18-44'
            WHEN d.age < 65 THEN '45-64' ELSE '65+' END AS age_band,
       COUNT(*) AS denominator, COUNT(n.patient) AS numerator,
       ROUND(100.0 * COUNT(n.patient) / NULLIF(COUNT(*), 0), 1) AS rate_pct
FROM denom d LEFT JOIN num n ON n.patient = d.patient
GROUP BY 1 ORDER BY 1
