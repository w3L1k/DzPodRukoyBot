-- Лабораторная №2. Базы данных
SELECT subject, COUNT(*) AS assignment_count
FROM homework
GROUP BY subject
ORDER BY assignment_count DESC;
