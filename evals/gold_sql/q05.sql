-- Diabetics; numerator: a statin (24 RxNorm codes) active in period.
WITH
denom AS (
  SELECT p.id AS patient FROM patients p
  WHERE (p.deathdate IS NULL OR p.deathdate >= DATE '2026-12-07')
    AND EXISTS (SELECT 1 FROM conditions c WHERE c.patient = p.id AND c.code = '44054006'
                AND c.start < DATE '2026-12-07' AND (c.stop IS NULL OR c.stop >= DATE '2025-12-07'))
),
num AS (
  SELECT d.patient FROM denom d
  WHERE EXISTS (SELECT 1 FROM medications m WHERE m.patient = d.patient
                AND m.code IN ('197903','197904','197905','198211','200345','259255','312961','314231',
                               '476350','617310','617311','617312','617320','859419','859424','859747',
                               '859749','859751','859753','861650','904458','904467','904475','904481')
                AND m.start < DATE '2026-12-07' AND (m.stop IS NULL OR m.stop >= DATE '2025-12-07'))
)
SELECT COUNT(*) AS denominator, COUNT(n.patient) AS numerator,
       ROUND(100.0 * COUNT(n.patient) / NULLIF(COUNT(*), 0), 1) AS rate_pct
FROM denom d LEFT JOIN num n ON n.patient = d.patient
