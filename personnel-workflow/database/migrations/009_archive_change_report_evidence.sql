-- One-time, manual upgrade after 007/008. Back up and verify structure first.
-- MySQL DDL commits independently; if interrupted, inspect table and data before recovery.
CREATE TABLE archive_change_report_evidence (
 report_id BIGINT NOT NULL,
 evidence_id BIGINT NOT NULL,
 PRIMARY KEY (report_id, evidence_id),
 FOREIGN KEY (report_id) REFERENCES archive_change_report(id),
 FOREIGN KEY (evidence_id) REFERENCES employment_evidence(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

INSERT INTO archive_change_report_evidence (report_id, evidence_id)
SELECT id, evidence_id FROM archive_change_report WHERE evidence_id IS NOT NULL;
