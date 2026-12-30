-- One-time migration after 007, 008 and 009. Back up and verify before applying.
CREATE TABLE archive_change_followup (
 previous_report_id BIGINT NOT NULL PRIMARY KEY,
 followup_report_id BIGINT NOT NULL UNIQUE,
 FOREIGN KEY (previous_report_id) REFERENCES archive_change_report(id),
 FOREIGN KEY (followup_report_id) REFERENCES archive_change_report(id),
 CHECK (previous_report_id <> followup_report_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
