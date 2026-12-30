# ArchiveMind — Personnel Workflow Backend (`personnel-workflow`)

The strongly consistent **Spring Boot 3.5 + Spring Security 6 + MySQL 8.3** business system of record for **ArchiveMind**.

> **Design Principle:** The LLM never writes directly to business tables and never decides authorization. All fact truth, bitemporal version intervals, row-locked transfer transactions, per-request re-authorization, and mandatory audit logging stay in this backend.
>
> All schemas, fixtures, and demo records are 100% synthetic and contain no real personal data.

---

## Core Capabilities

- **Bitemporal Fact Versioning (`employment_fact_version`)**: Tracks both business validity `[valid_from, valid_to)` (left-closed, right-open) and system assertion timelines, supporting post-execution corrections, reopen workflows, and evidence withdrawals without overwriting history.
- **Deadlock-Free Transactional Transfers**: Approving a transfer acquires row locks in deterministic order (`transfer_request → employee → employment_record`), closing the prior interval, opening the new assignment, updating department state, recording archive revisions, and committing `write_audit` atomically.
- **Zero-Trust Session & Instant Revocation**: BCrypt authentication + CSRF protection + 4 RBAC roles (`ADMIN`, `HR`, `REVIEWER`, `EMPLOYEE`). Sessions store `auth_version`; disabling an account, resetting a password, or revoking `reviewer_scope` takes effect on the very next request.
- **Mandatory Access & Write Auditing**: Protected reads log `ALLOW`/`DENY` decisions to `access_audit`; state mutations commit to `write_audit` in the same transaction. If audit persistence fails, the operation aborts (`503`) and rolls back.

---

## Database Schema & Migrations

- **Fresh setup**: Apply `database/schema-mysql.sql` (20 tables covering business records, bitemporal fact versions, material tasks, security accounts, and audit logs), then optionally load the 30 synthetic employees via `database/enterprise_demo_seed.sql`.
- **Incremental history**: `database/migrations/001_*.sql` through `014_*.sql` document the controlled schema evolution. Do **not** re-run migrations on top of a fresh `schema-mysql.sql` database.
- **No default credentials**: No admin password is hard-coded in SQL or Docker images. Bootstrap the initial administrator interactively after startup.

---

## Build, Run & Test

### Prerequisites
- JDK 21
- Maven `>=3.9`
- MySQL 8.3 (provided automatically when using root `docker-compose.yml`)

### Local Commands

```bash
# Run unit & concurrency/security tests (no external MySQL required)
mvn test

# Build executable Spring Boot JAR
mvn -DskipTests package

# Start against a local MySQL database
export DB_URL="jdbc:mysql://127.0.0.1:3306/personnel_workflow?useUnicode=true&characterEncoding=utf8&serverTimezone=Asia/Shanghai&allowPublicKeyRetrieval=true&useSSL=false"
export DB_USERNAME="root"
export DB_PASSWORD="archivemind_dev"
export APP_PORT=8081
java -jar target/personnel-workflow-0.1.0-SNAPSHOT.jar
```

### Bootstrap First Administrator

With Docker Compose (from repository root):

```bash
docker compose exec java-backend java -cp app.jar \
  -Dloader.main=cn.example.personnel.security.BootstrapAdmin \
  org.springframework.boot.loader.launch.PropertiesLauncher
```

---

## Key REST Endpoints

| Method & Path | Description |
| --- | --- |
| `GET /api/auth/csrf` | Issue CSRF token & header name for the current session |
| `POST /api/auth/login`, `/api/auth/logout` | Session login (rotates session ID) and logout (requires CSRF) |
| `GET /api/me` | Return server-verified username and role |
| `GET / POST /api/users` | Admin account listing & creation (password hashes never returned) |
| `POST / DELETE /api/users/{username}/reviewer-scope` | Grant or revoke reviewer employee scope |
| `PUT /api/users/{username}/status`, `POST /api/users/{username}/password` | Enable/disable accounts & reset passwords (bumps `auth_version`) |
| `GET /api/access-audit`, `GET /api/write-audit` | Paginated read-authorization and write-mutation audit logs |
| `GET / POST /api/departments`, `/api/employees` | Department and employee management with name + birth-date disambiguation |
| `GET /api/employees/{id}/employment-history`, `/employment-at?date=YYYY-MM-DD`, `/archive-revisions` | Point-in-time and historical assignment lookups |
| `POST /api/transfer-requests`, `/{id}/approve`, `/{id}/reject` | Transfer request creation and server-authenticated approval/rejection |
| `GET / POST /api/transfer-requests/{id}/evidence`, `/api/employees/{id}/employment-evidence` | Attach and inspect supporting materials |
| `GET /api/system/schema` | Database schema readiness & health check |
