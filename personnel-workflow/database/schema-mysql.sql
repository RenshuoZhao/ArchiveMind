-- Run only in a new, dedicated MySQL 8 database. No tables are dropped or reset.
CREATE TABLE department (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(100) NOT NULL UNIQUE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE employee (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    birth_date DATE NULL,
    current_department_id BIGINT NOT NULL,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    FOREIGN KEY (current_department_id) REFERENCES department(id),
    KEY employee_name_birth (name, birth_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE employment_record (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    employee_id BIGINT NOT NULL,
    department_id BIGINT NOT NULL,
    valid_from DATE NOT NULL,
    valid_to DATE NULL,
    current_flag TINYINT NULL,
    recorded_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    FOREIGN KEY (employee_id) REFERENCES employee(id),
    FOREIGN KEY (department_id) REFERENCES department(id),
    UNIQUE KEY one_current_employment (employee_id, current_flag),
    CHECK (current_flag IS NULL OR current_flag = 1),
    CHECK ((current_flag IS NOT NULL AND current_flag = 1 AND valid_to IS NULL) OR (current_flag IS NULL AND valid_to IS NOT NULL)),
    CHECK (valid_to IS NULL OR valid_to > valid_from)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Fictional source material can be linked to any employment record, including initial employment.
CREATE TABLE employment_evidence (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    employment_record_id BIGINT NOT NULL,
    title VARCHAR(200) NOT NULL,
    content TEXT NOT NULL,
    recorded_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    FOREIGN KEY (employment_record_id) REFERENCES employment_record(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Reported change claims for review; does not update employment facts.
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

-- Multiple materials per claim; evidence_id above remains the legacy first item.
CREATE TABLE archive_change_report_evidence (
 report_id BIGINT NOT NULL,
 evidence_id BIGINT NOT NULL,
 PRIMARY KEY (report_id, evidence_id),
 FOREIGN KEY (report_id) REFERENCES archive_change_report(id),
 FOREIGN KEY (evidence_id) REFERENCES employment_evidence(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE archive_change_review (
 id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
 report_id BIGINT NOT NULL,
 decision VARCHAR(24) NOT NULL,
 rationale VARCHAR(1000) NOT NULL,
 reviewed_by VARCHAR(100) NOT NULL,
 reviewed_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 UNIQUE KEY one_review_per_report (report_id),
 FOREIGN KEY (report_id) REFERENCES archive_change_report(id),
 CHECK (decision IN ('SUPPORTED','INSUFFICIENT','CONFLICT'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- A reviewed claim can have one follow-up; both claims and reviews remain intact.
CREATE TABLE archive_change_followup (
 previous_report_id BIGINT NOT NULL PRIMARY KEY,
 followup_report_id BIGINT NOT NULL UNIQUE,
 FOREIGN KEY (previous_report_id) REFERENCES archive_change_report(id),
 FOREIGN KEY (followup_report_id) REFERENCES archive_change_report(id),
 CHECK (previous_report_id <> followup_report_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- System-time history for employment facts. open_version mirrors current_flag because
-- MySQL UNIQUE does not constrain NULL, so "1 / NULL" keeps one open version per record.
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

CREATE TABLE transfer_request (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    employee_id BIGINT NOT NULL,
    source_department_id BIGINT NOT NULL,
    target_department_id BIGINT NOT NULL,
    effective_date DATE NOT NULL,
    reason VARCHAR(500) NOT NULL,
    status VARCHAR(16) NOT NULL,
    reviewer VARCHAR(100) NULL,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    reviewed_at TIMESTAMP(6) NULL,
    FOREIGN KEY (employee_id) REFERENCES employee(id),
    FOREIGN KEY (source_department_id) REFERENCES department(id),
    FOREIGN KEY (target_department_id) REFERENCES department(id),
    CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED')),
    CHECK (source_department_id <> target_department_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE archive_revision (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    transfer_request_id BIGINT NOT NULL UNIQUE,
    employee_id BIGINT NOT NULL,
    old_employment_id BIGINT NOT NULL,
    new_employment_id BIGINT NOT NULL,
    previous_valid_to DATE NULL,
    closed_valid_to DATE NOT NULL,
    operator_name VARCHAR(100) NOT NULL,
    reason VARCHAR(500) NOT NULL,
    recorded_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    FOREIGN KEY (transfer_request_id) REFERENCES transfer_request(id),
    FOREIGN KEY (employee_id) REFERENCES employee(id),
    FOREIGN KEY (old_employment_id) REFERENCES employment_record(id),
    FOREIGN KEY (new_employment_id) REFERENCES employment_record(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Fictional evidence attached to a transfer; not an independent guarantee of truth.
CREATE TABLE evidence (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    transfer_request_id BIGINT NOT NULL,
    title VARCHAR(200) NOT NULL,
    content TEXT NOT NULL,
    recorded_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    FOREIGN KEY (transfer_request_id) REFERENCES transfer_request(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Authentication tables; no default users or passwords are inserted.
CREATE TABLE app_user (
    username VARCHAR(100) NOT NULL PRIMARY KEY,
    password_hash VARCHAR(100) NOT NULL,
    role VARCHAR(20) NOT NULL,
    employee_id BIGINT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    auth_version BIGINT NOT NULL DEFAULT 0,
    FOREIGN KEY (employee_id) REFERENCES employee(id),
    CHECK (role IN ('ADMIN','HR','REVIEWER','EMPLOYEE'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Access decisions for authenticated personnel queries; no prompt or response content.
CREATE TABLE access_audit (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    actor VARCHAR(100) NOT NULL,
    action VARCHAR(32) NOT NULL,
    target_employee_id BIGINT NULL,
    decision VARCHAR(8) NOT NULL,
    recorded_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    KEY audit_recorded (recorded_at, id),
    CHECK (decision IN ('ALLOW','DENY'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE reviewer_scope (
    username VARCHAR(100) NOT NULL,
    employee_id BIGINT NOT NULL,
    PRIMARY KEY(username, employee_id),
    FOREIGN KEY (username) REFERENCES app_user(username),
    FOREIGN KEY (employee_id) REFERENCES employee(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
-- Successful mutations: written in the same transaction as the business change.
CREATE TABLE write_audit (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    actor VARCHAR(100) NOT NULL,
    action VARCHAR(40) NOT NULL,
    target_type VARCHAR(32) NOT NULL,
    target_id VARCHAR(100) NOT NULL,
    recorded_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    KEY write_audit_recorded (recorded_at, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Additive migration. Run explicitly against the selected demo database once.
-- Original UTF-8 text is immutable. Hash is informational, never global dedup authorization.
CREATE TABLE material_task (
 id CHAR(36) NOT NULL PRIMARY KEY,
 owner VARCHAR(100) NOT NULL,
 request_key VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
 request_digest CHAR(64) NOT NULL,
 title VARCHAR(200) NOT NULL,
 content TEXT NOT NULL,
 content_sha256 CHAR(64) NOT NULL,
 state VARCHAR(20) NOT NULL DEFAULT 'UPLOADED',
 version BIGINT NOT NULL DEFAULT 0,
 draft_json TEXT NULL,
 validation_json TEXT NULL,
 employment_snapshot BIGINT NULL,
 submit_key VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
 submit_version BIGINT NULL,
 transfer_id BIGINT NULL UNIQUE,
 created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 updated_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 UNIQUE KEY material_request (owner, request_key),
 KEY material_owner (owner, created_at),
 FOREIGN KEY (owner) REFERENCES app_user(username),
 FOREIGN KEY (transfer_id) REFERENCES transfer_request(id),
 CHECK (state IN ('UPLOADED','DRAFT','BLOCKED','READY','SUBMITTED'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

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

-- Apply to existing databases only through the guarded migration entry.
CREATE TABLE archive_change_review_reopen (
 id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
 report_id BIGINT NOT NULL UNIQUE,
 reason VARCHAR(500) NOT NULL,
 reopened_by VARCHAR(100) NOT NULL,
 reopened_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 FOREIGN KEY (report_id) REFERENCES archive_change_report(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Guarded upgrade only. Corrections append reviewed claims; no fact history is deleted.
CREATE TABLE archive_applied_correction (
 parent_report_id BIGINT NOT NULL PRIMARY KEY,
 corrective_report_id BIGINT NOT NULL UNIQUE,
 base_version_id BIGINT NOT NULL,
 FOREIGN KEY (parent_report_id) REFERENCES archive_change_report(id),
 FOREIGN KEY (corrective_report_id) REFERENCES archive_change_report(id),
 FOREIGN KEY (base_version_id) REFERENCES employment_fact_version(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
