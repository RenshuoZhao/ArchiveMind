-- Apply only once to the dedicated demo database after backup and inspection.
-- There are no default accounts or passwords; existing business data is untouched.
CREATE TABLE app_user (
    username VARCHAR(100) NOT NULL PRIMARY KEY,
    password_hash VARCHAR(100) NOT NULL,
    role VARCHAR(20) NOT NULL,
    employee_id BIGINT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    FOREIGN KEY (employee_id) REFERENCES employee(id),
    CHECK (role IN ('ADMIN','HR','REVIEWER','EMPLOYEE'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE reviewer_scope (
    username VARCHAR(100) NOT NULL,
    employee_id BIGINT NOT NULL,
    PRIMARY KEY(username, employee_id),
    FOREIGN KEY (username) REFERENCES app_user(username),
    FOREIGN KEY (employee_id) REFERENCES employee(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
