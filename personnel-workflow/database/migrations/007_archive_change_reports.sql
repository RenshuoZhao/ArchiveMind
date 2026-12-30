-- Optional additive migration for a selected demo database; never run automatically.
-- These are submitted claims for review, not verified changes to employment_record.
CREATE TABLE archive_change_report (
 id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
 employee_id BIGINT NOT NULL,
 employment_record_id BIGINT NOT NULL,
 evidence_id BIGINT NULL,
 change_type VARCHAR(16) NOT NULL,
 field_name VARCHAR(32) NOT NULL,
 previous_value VARCHAR(500) NULL,
 reported_value VARCHAR(500) NOT NULL,
 reason VARCHAR(500) NOT NULL,
 submitted_by VARCHAR(100) NOT NULL,
 recorded_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 KEY change_report_employee (employee_id, id),
 FOREIGN KEY (employee_id) REFERENCES employee(id),
 FOREIGN KEY (employment_record_id) REFERENCES employment_record(id),
 FOREIGN KEY (evidence_id) REFERENCES employment_evidence(id),
 CHECK (change_type IN ('CORRECTION','BACKFILL')),
 CHECK (field_name IN ('department','valid_from','valid_to'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
