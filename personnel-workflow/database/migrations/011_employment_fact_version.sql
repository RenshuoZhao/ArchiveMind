-- One-time migration after 007, 008, 009 and 010. Back up and verify before applying.
-- This file creates the table only. The guarded entry backfills one open version per
-- existing employment record; it never rewrites employment_record.
CREATE TABLE employment_fact_version (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    employment_id BIGINT NOT NULL,
    version_no INT NOT NULL,
    department_id BIGINT NOT NULL,
    valid_from DATE NOT NULL,
    valid_to DATE NULL,
    current_flag TINYINT NULL,
    system_from TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    system_to TIMESTAMP(6) NULL,
    open_version TINYINT NULL,
    source_report_id BIGINT NULL,
    change_kind VARCHAR(16) NOT NULL,
    operator_name VARCHAR(100) NOT NULL,
    UNIQUE KEY one_open_version (employment_id, open_version),
    UNIQUE KEY version_no_unique (employment_id, version_no),
    UNIQUE KEY one_version_per_report (source_report_id),
    KEY version_system_window (employment_id, system_from),
    FOREIGN KEY (employment_id) REFERENCES employment_record(id),
    FOREIGN KEY (department_id) REFERENCES department(id),
    FOREIGN KEY (source_report_id) REFERENCES archive_change_report(id),
    CHECK (open_version IS NULL OR open_version = 1),
    CHECK (change_kind IN ('INITIAL','TRANSFER','CORRECTION','BACKFILL'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
