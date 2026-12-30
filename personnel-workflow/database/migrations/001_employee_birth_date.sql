-- Optional one-time migration for an existing dedicated demo database only.
-- Back up and inspect the target first. Existing employees remain unchanged;
-- their unknown birth date is NULL. This script does not populate or delete data.
-- Do not run on a fresh schema (schema-mysql.sql already contains this column).
ALTER TABLE employee ADD COLUMN birth_date DATE NULL AFTER name;
CREATE INDEX employee_name_birth ON employee (name, birth_date);
