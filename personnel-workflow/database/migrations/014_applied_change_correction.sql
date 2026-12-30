-- Guarded upgrade only. Corrections append reviewed claims; no fact history is deleted.
CREATE TABLE archive_applied_correction (
 parent_report_id BIGINT NOT NULL PRIMARY KEY,
 corrective_report_id BIGINT NOT NULL UNIQUE,
 base_version_id BIGINT NOT NULL,
 FOREIGN KEY (parent_report_id) REFERENCES archive_change_report(id),
 FOREIGN KEY (corrective_report_id) REFERENCES archive_change_report(id),
 FOREIGN KEY (base_version_id) REFERENCES employment_fact_version(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
