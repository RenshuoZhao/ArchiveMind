-- Apply to existing databases only through the guarded migration entry.
CREATE TABLE archive_change_review_reopen (
 id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
 report_id BIGINT NOT NULL UNIQUE,
 reason VARCHAR(500) NOT NULL,
 reopened_by VARCHAR(100) NOT NULL,
 reopened_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 FOREIGN KEY (report_id) REFERENCES archive_change_report(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
