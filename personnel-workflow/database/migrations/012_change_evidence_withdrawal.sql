-- Existing databases: apply through the guarded migration entry after backup and stopped writes.
CREATE TABLE archive_change_evidence_withdrawal (
 id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
 report_id BIGINT NOT NULL,
 evidence_id BIGINT NOT NULL,
 reason VARCHAR(500) NOT NULL,
 withdrawn_by VARCHAR(100) NOT NULL,
 withdrawn_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 KEY withdrawal_report (report_id, id),
 FOREIGN KEY (report_id) REFERENCES archive_change_report(id),
 FOREIGN KEY (evidence_id) REFERENCES employment_evidence(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
