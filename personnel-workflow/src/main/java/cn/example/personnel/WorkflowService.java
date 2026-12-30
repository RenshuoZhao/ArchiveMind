package cn.example.personnel;

import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.time.LocalDate;
import java.time.LocalDateTime;
import java.time.ZoneId;
import java.util.List;

import static cn.example.personnel.ApiModels.*;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.core.RowMapper;
import org.springframework.jdbc.support.GeneratedKeyHolder;
import org.springframework.jdbc.support.KeyHolder;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

@Service
public class WorkflowService {
    private static final ZoneId BUSINESS_ZONE = ZoneId.of("Asia/Shanghai");
    private final JdbcTemplate jdbc;

    public WorkflowService(JdbcTemplate jdbc) { this.jdbc = jdbc; }

    @Transactional
    public Department createDepartment(CreateDepartment request) {
        String name = text(request.name(), "部门名称", 100);
        long id = insert("INSERT INTO department(name) VALUES (?)", name);
        return new Department(id, name);
    }

    public List<Department> departments() {
        return jdbc.query("SELECT id, name FROM department ORDER BY id",
                (rs, n) -> new Department(rs.getLong("id"), rs.getString("name")));
    }

    @Transactional
    public Employee createEmployee(CreateEmployee request) {
        String name = text(request.name(), "员工姓名", 100);
        long departmentId = positive(request.departmentId(), "部门编号");
        LocalDate start = pastOrToday(request.startDate(), "入职日期");
        if (request.birthDate() != null && request.birthDate().isAfter(start)) {
            throw bad("INVALID_BIRTH_DATE", "出生日期不能晚于入职日期。");
        }
        requireDepartment(departmentId);
        long id = insert("INSERT INTO employee(name, current_department_id, birth_date) VALUES (?, ?, ?)", name, departmentId, request.birthDate());
        long employmentId = insert("INSERT INTO employment_record(employee_id, department_id, valid_from, current_flag) VALUES (?, ?, ?, 1)",
                id, departmentId, start);
        // A record created here is a fact from the start; without its first version the record
        // would look unbackfilled and every later transfer or correction would be refused.
        insert("INSERT INTO employment_fact_version(employment_id,version_no,department_id,valid_from,valid_to,current_flag,"
                        + "system_from,system_to,open_version,change_kind,operator_name) VALUES (?,1,?,?,NULL,1,?,NULL,1,'INITIAL','system')",
                employmentId, departmentId, start, dbNow());
        return employee(id);
    }

    public Employee employee(long id) { return employee(id, false); }

    private long cursor(int limit, Long beforeId) {
        if (limit<1 || limit>200 || (beforeId!=null && beforeId<=0)) throw bad("INVALID_PAGE","分页参数不正确。");
        return beforeId==null ? Long.MAX_VALUE : beforeId;
    }
    public List<java.util.Map<String,Object>> listEmployees(int limit, Long beforeId) {
        return jdbc.queryForList("SELECT e.id,e.name,e.birth_date AS birthDate,e.current_department_id AS departmentId,d.name AS departmentName "
            + "FROM employee e JOIN department d ON d.id=e.current_department_id WHERE e.id<? ORDER BY e.id DESC LIMIT ?",cursor(limit,beforeId),limit);
    }
    public List<java.util.Map<String,Object>> listTransfers(String username,int limit,Long beforeId,String status) {
        long cursor=cursor(limit,beforeId);
        if (status!=null && !java.util.Set.of("PENDING","APPROVED","REJECTED").contains(status)) throw bad("INVALID_STATUS","申请状态无效。");
        // Resolve scope from live business identity, never client role or supplied employee IDs.
        String scope=" AND EXISTS (SELECT 1 FROM app_user u WHERE u.username=? AND u.enabled=1 AND (u.role IN ('ADMIN','HR') "
            + "OR (u.role='EMPLOYEE' AND u.employee_id=t.employee_id) OR (u.role='REVIEWER' AND EXISTS "
            + "(SELECT 1 FROM reviewer_scope s WHERE s.username=u.username AND s.employee_id=t.employee_id))))";
        String sql="SELECT t.id,t.employee_id AS employeeId,e.name AS employeeName,t.source_department_id AS sourceDepartmentId,"
            + "sd.name AS sourceDepartmentName,t.target_department_id AS targetDepartmentId,td.name AS targetDepartmentName,"
            + "t.effective_date AS effectiveDate,t.reason,t.status,t.reviewer,t.created_at AS createdAt,t.reviewed_at AS reviewedAt "
            + "FROM transfer_request t JOIN employee e ON e.id=t.employee_id JOIN department sd ON sd.id=t.source_department_id "
            + "JOIN department td ON td.id=t.target_department_id WHERE t.id<?"+scope;
        return status==null ? jdbc.queryForList(sql+" ORDER BY t.id DESC LIMIT ?",cursor,username,limit)
            : jdbc.queryForList(sql+" AND t.status=? ORDER BY t.id DESC LIMIT ?",cursor,username,status,limit);
    }

    public PersonSearch searchEmployees(String name, LocalDate birthDate) {
        String cleanName = text(name, "员工姓名", 100);
        if (birthDate != null && birthDate.isAfter(LocalDate.now(BUSINESS_ZONE))) {
            throw bad("INVALID_BIRTH_DATE", "出生日期不能晚于当前日期。");
        }
        RowMapper<PersonCandidate> candidate = (rs, n) -> new PersonCandidate(rs.getLong("id"), rs.getString("name"));
        // 1) 纯数字视为员工编号：编号比同名更明确，先按主键精确查。
        //    编号在库里不存在时不直接判 not_found —— 继续按姓名查，避免把「姓名恰好是数字」
        //    的情况一刀切掉；仍查不到才返回 not_found。
        Long numericId = numericIdOrNull(cleanName);
        if (numericId != null) {
            List<PersonCandidate> byId = birthDate == null
                    ? jdbc.query("SELECT id, name FROM employee WHERE id=?", candidate, numericId)
                    : jdbc.query("SELECT id, name FROM employee WHERE id=? AND birth_date=?", candidate, numericId, birthDate);
            if (!byId.isEmpty()) return new PersonSearch("ok", byId, "", cleanName, "employee_id");
        }
        // 2) 姓名精确匹配（列值先 TRIM：utf8mb4_0900_ai_ci 是 NO PAD，
        //    导入时留下的尾部空格会让 name=? 永远匹配不到）。
        List<PersonCandidate> rows = searchByName(candidate, cleanName, birthDate, true);
        String matchedBy = "name";
        if (rows.isEmpty()) {
            // 3) 姓名内部含空格（半角/全角）时再退一步；不合并成一条，命中多条仍要求澄清。
            rows = searchByName(candidate, cleanName, birthDate, false);
            matchedBy = "name_ignoring_spaces";
        }
        if (rows.isEmpty()) return new PersonSearch("not_found", List.of(),
                "没有匹配的人员记录。可用姓名或员工编号查询；姓名含空格或生僻写法时请核对后重试。",
                cleanName, "none");
        if (rows.size() != 1) return new PersonSearch("needs_clarification", List.of(), birthDate == null
                ? "至少有两条同名记录，请补充出生日期或由业务人员确认编号。"
                : "姓名与出生日期仍匹配至少两条记录，请由业务人员确认编号。", cleanName, matchedBy);
        return new PersonSearch("ok", rows, "", cleanName, matchedBy);
    }

    /**
     * @param exact true: 仅忽略首尾空白；false: 同时忽略姓名内部的半角/全角空格。
     *              任何情况下都用 LIMIT 2，保证「是否重名」的判定不被截断掩盖。
     */
    private List<PersonCandidate> searchByName(RowMapper<PersonCandidate> mapper, String name,
                                               LocalDate birthDate, boolean exact) {
        String key = exact ? "TRIM(name)" : "REPLACE(REPLACE(TRIM(name),' ',''),'\u3000','')";
        String value = exact ? name : name.replace(" ", "").replace("\u3000", "");
        if (value.isEmpty()) return List.of();
        String sql = "SELECT id, name FROM employee WHERE " + key + "=?"
                + (birthDate == null ? "" : " AND birth_date=?") + " ORDER BY id LIMIT 2";
        return birthDate == null ? jdbc.query(sql, mapper, value) : jdbc.query(sql, mapper, value, birthDate);
    }

    /** Employee numbers are positive integers; anything else is not an identifier. */
    private static Long numericIdOrNull(String value) {
        if (value == null || !value.matches("\\d{1,18}")) return null;
        try {
            long id = Long.parseLong(value);
            return id > 0 ? id : null;
        } catch (NumberFormatException overflow) {
            return null;
        }
    }

    private Employee employee(long id, boolean lock) {
        return one("SELECT e.id, e.name, e.current_department_id, d.name AS department_name "
                        + "FROM employee e JOIN department d ON d.id=e.current_department_id WHERE e.id=?"
                        + (lock ? " FOR UPDATE" : ""), EMPLOYEE, "员工不存在", id);
    }

    public List<Employment> employmentHistory(long employeeId) {
        employee(employeeId);
        return jdbc.query("SELECT r.*, d.name AS department_name FROM employment_record r "
                + "JOIN department d ON d.id=r.department_id WHERE r.employee_id=? ORDER BY r.valid_from, r.id",
                EMPLOYMENT, employeeId);
    }

    public List<Employment> employmentAt(long employeeId, LocalDate asOf) {
        pastOrToday(asOf, "查询日期");
        employee(employeeId);
        return jdbc.query("SELECT r.*, d.name AS department_name FROM employment_record r "
                + "JOIN department d ON d.id=r.department_id WHERE r.employee_id=? "
                + "AND r.valid_from<=? AND (r.valid_to IS NULL OR r.valid_to>?) ORDER BY r.valid_from, r.id",
                EMPLOYMENT, employeeId, asOf, asOf);
    }

    @Transactional
    public Evidence addEvidence(long transferId, CreateEvidence request) {
        transfer(transferId, true);
        String title = text(request.title(), "材料标题", 200);
        String content = text(request.content(), "材料内容", 10000);
        long id = insert("INSERT INTO evidence(transfer_request_id, title, content) VALUES (?, ?, ?)", transferId, title, content);
        return evidence(id);
    }

    public Evidence evidence(long id) {
        return one("SELECT * FROM evidence WHERE id=?", EVIDENCE, "材料不存在", id);
    }

    public List<Evidence> evidenceForTransfer(long transferId) {
        transfer(transferId);
        return jdbc.query("SELECT * FROM evidence WHERE transfer_request_id=? ORDER BY id", EVIDENCE, transferId);
    }

    public List<Revision> revisions(long employeeId) {
        employee(employeeId);
        return jdbc.query("SELECT * FROM archive_revision WHERE employee_id=? ORDER BY id", REVISION, employeeId);
    }

    public List<EmploymentEvidence> employmentEvidence(long employeeId) {
        employee(employeeId);
        return jdbc.query("SELECT e.* FROM employment_evidence e JOIN employment_record r ON r.id=e.employment_record_id WHERE r.employee_id=? ORDER BY e.id",
                (rs, n) -> new EmploymentEvidence(rs.getLong("id"), rs.getLong("employment_record_id"), rs.getString("title"), rs.getString("content"), rs.getTimestamp("recorded_at").toLocalDateTime()), employeeId);
    }

    /**
     * Lexical search inside one employee's evidence. Scope is the employee id the caller is
     * already authorized for, so this can never widen access; an empty query returns nothing
     * rather than the whole corpus.
     */
    public List<EvidenceHit> searchEvidence(long employeeId, String query, int limit) {
        if (limit < 1 || limit > 20) throw bad("INVALID_LIMIT", "返回条数须在 1 到 20 之间。");
        if (query != null && query.length() > 300) throw bad("INVALID_QUERY", "检索词不能超过 300 字。");
        return EvidenceSearch.search(employmentEvidence(employeeId), query, limit);
    }

    @Transactional(readOnly = true)
    public List<ChangeReport> changeReports(long employeeId) {
        employee(employeeId);
        var reports = jdbc.query("SELECT * FROM archive_change_report WHERE employee_id=? ORDER BY id", CHANGE_REPORT, employeeId);
        var links = jdbc.query("SELECT l.report_id,l.evidence_id,e.employment_record_id FROM archive_change_report_evidence l JOIN archive_change_report r ON r.id=l.report_id LEFT JOIN employment_evidence e ON e.id=l.evidence_id WHERE r.employee_id=? ORDER BY l.evidence_id",
                (rs, n) -> new long[]{rs.getLong(1), rs.getLong(2), rs.getLong(3)}, employeeId);
        return reports.stream().map(report -> {
            if (links.stream().anyMatch(link -> link[0] == report.id() && link[2] != report.employmentId()))
                throw new BusinessException(HttpStatus.SERVICE_UNAVAILABLE, "EVIDENCE_INTEGRITY_ERROR", "关联材料与任职记录不一致，请联系管理员核对。");
            var ids = links.stream().filter(link -> link[0] == report.id()).map(link -> link[1]).toList();
            if (report.evidenceId() != null && !ids.contains(report.evidenceId()))
                throw new BusinessException(HttpStatus.SERVICE_UNAVAILABLE, "SCHEMA_NOT_READY", "关联材料迁移尚未完成，请联系管理员核对。");
            return withEvidence(report, ids);
        }).toList();
    }

    private static ChangeReport withEvidence(ChangeReport r, List<Long> ids) {
        return new ChangeReport(r.id(), r.employeeId(), r.employmentId(), r.evidenceId(), r.changeType(), r.fieldName(),
                r.previousValue(), r.reportedValue(), r.reason(), r.submittedBy(), r.recordedAt(), ids);
    }

    private List<Long> validatedEvidenceForUpdate(ChangeReport report) {
        requireNotSupersededCorrection(report.id());
        var links = jdbc.query("SELECT l.evidence_id,e.employment_record_id FROM archive_change_report_evidence l LEFT JOIN employment_evidence e ON e.id=l.evidence_id WHERE l.report_id=? ORDER BY l.evidence_id FOR UPDATE",
                (rs, n) -> new long[]{rs.getLong(1), rs.getLong(2)}, report.id());
        if (links.stream().anyMatch(link -> link[1] != report.employmentId()))
            throw new BusinessException(HttpStatus.SERVICE_UNAVAILABLE, "EVIDENCE_INTEGRITY_ERROR", "关联材料与任职记录不一致，请联系管理员核对。");
        var ids = links.stream().map(link -> link[0]).toList();
        if (report.evidenceId() != null && !ids.contains(report.evidenceId()))
            throw new BusinessException(HttpStatus.SERVICE_UNAVAILABLE, "SCHEMA_NOT_READY", "关联材料迁移尚未完成，请联系管理员核对。");
        return ids;
    }

    public List<EvidenceWithdrawal> evidenceWithdrawals(long employeeId) {
        employee(employeeId);
        return jdbc.query("SELECT w.* FROM archive_change_evidence_withdrawal w JOIN archive_change_report r ON r.id=w.report_id WHERE r.employee_id=? ORDER BY w.id",
            (rs, n) -> new EvidenceWithdrawal(rs.getLong("id"), rs.getLong("report_id"), rs.getLong("evidence_id"),
                rs.getString("reason"), rs.getString("withdrawn_by"), rs.getTimestamp("withdrawn_at").toLocalDateTime()), employeeId);
    }

    @Transactional
    public EvidenceWithdrawal withdrawChangeEvidence(long employeeId, long reportId, long evidenceId,
                                                       WithdrawChangeEvidence request, String actor) {
        String reason = text(request.reason(), "撤回原因", 500);
        String operator = text(actor, "操作人", 100);
        employee(employeeId);
        var report = one("SELECT * FROM archive_change_report WHERE id=? AND employee_id=? FOR UPDATE", CHANGE_REPORT,
            "申报记录不存在", reportId, employeeId);
        // The same report lock is used by review and addition: whichever commits first wins.
        if (!jdbc.queryForList("SELECT id FROM archive_change_review WHERE report_id=? FOR UPDATE", Long.class, reportId).isEmpty())
            throw conflict("ALREADY_REVIEWED", "该申报已有核查结论，不能撤回材料关联。");
        var ids = validatedEvidenceForUpdate(report);
        if (!ids.contains(evidenceId)) throw conflict("EVIDENCE_NOT_LINKED", "材料未关联该申报，或已撤回，请刷新核对。");
        long id = insert("INSERT INTO archive_change_evidence_withdrawal(report_id,evidence_id,reason,withdrawn_by) VALUES (?,?,?,?)",
            reportId, evidenceId, reason, operator);
        jdbc.update("DELETE FROM archive_change_report_evidence WHERE report_id=? AND evidence_id=?", reportId, evidenceId);
        if (java.util.Objects.equals(report.evidenceId(), evidenceId)) {
            Long next = ids.stream().filter(value -> value != evidenceId).findFirst().orElse(null);
            jdbc.update("UPDATE archive_change_report SET evidence_id=? WHERE id=?", next, reportId);
        }
        return jdbc.queryForObject("SELECT * FROM archive_change_evidence_withdrawal WHERE id=?",
            (rs, n) -> new EvidenceWithdrawal(rs.getLong("id"), rs.getLong("report_id"), rs.getLong("evidence_id"),
                rs.getString("reason"), rs.getString("withdrawn_by"), rs.getTimestamp("withdrawn_at").toLocalDateTime()), id);
    }

    private boolean correctionSchemaReady() {
        Integer count = jdbc.queryForObject("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='archive_applied_correction'", Integer.class);
        return count != null && count == 1;
    }

    private void requireNotSupersededCorrection(long reportId) {
        if(correctionSchemaReady() && !jdbc.queryForList("SELECT corrective_report_id FROM archive_applied_correction WHERE parent_report_id=? FOR UPDATE",Long.class,reportId).isEmpty())
            throw conflict("CORRECTION_SUPERSEDED","该申请已转后续办理，不能修改或继续核查旧申请。");
    }

    public List<AppliedCorrection> appliedCorrections(long employeeId) {
        employee(employeeId);
        return jdbc.query("SELECT x.*,v.open_version=1 AS base_current FROM archive_applied_correction x JOIN archive_change_report r ON r.id=x.parent_report_id JOIN employment_fact_version v ON v.id=x.base_version_id WHERE r.employee_id=? ORDER BY x.parent_report_id",
            (rs,n) -> new AppliedCorrection(rs.getLong(1),rs.getLong(2),rs.getLong(3),rs.getBoolean(4)),employeeId);
    }

    @Transactional(readOnly = true)
    public java.util.Map<String,Object> correctionRenewalContext(long employeeId, long reportId) {
        employee(employeeId);
        var prior = one("SELECT * FROM archive_change_report WHERE id=? AND employee_id=?",CHANGE_REPORT,"申报记录不存在",reportId,employeeId);
        var bases = jdbc.queryForList("SELECT base_version_id FROM archive_applied_correction WHERE corrective_report_id=?",Long.class,reportId);
        if (bases.size()!=1) throw conflict("NOT_CORRECTION", "该申报不是执行后纠错申请。");
        var current = jdbc.queryForList("SELECT id FROM employment_fact_version WHERE employment_id=? AND open_version=1",Long.class,prior.employmentId());
        if (current.size()!=1) throw conflict("SCHEMA_NOT_READY", "当前事实版本不完整，请联系管理员核对。");
        var record = one("SELECT r.*, d.name AS department_name FROM employment_record r JOIN department d ON d.id=r.department_id WHERE r.id=? AND r.employee_id=?",EMPLOYMENT,"任职记录不存在",prior.employmentId(),employeeId);
        String value=switch(prior.fieldName()){case "department" -> record.departmentName();case "valid_from" -> record.validFrom().toString();default -> record.validTo()==null?"":record.validTo().toString();};
        return java.util.Map.of("currentBaseVersionId",current.getFirst(),"previousBaseVersionId",bases.getFirst(),"currentValue",value,"fieldName",prior.fieldName());
    }

    @Transactional
    public ChangeReport renewAppliedCorrection(long employeeId,long reportId,RenewAppliedCorrection request,String actor) {
        employee(employeeId);
        var prior=one("SELECT * FROM archive_change_report WHERE id=? AND employee_id=? FOR UPDATE",CHANGE_REPORT,"申报记录不存在",reportId,employeeId);
        one("SELECT r.*, d.name AS department_name FROM employment_record r JOIN department d ON d.id=r.department_id WHERE r.id=? AND r.employee_id=? FOR UPDATE",EMPLOYMENT,"任职记录不存在",prior.employmentId(),employeeId);
        var bases=jdbc.queryForList("SELECT base_version_id FROM archive_applied_correction WHERE corrective_report_id=? FOR UPDATE",Long.class,reportId);
        if(bases.size()!=1) throw conflict("NOT_CORRECTION","该申报不是纠错申请。");
        if(!jdbc.queryForList("SELECT id FROM employment_fact_version WHERE source_report_id=? FOR UPDATE",Long.class,reportId).isEmpty()) throw conflict("ALREADY_APPLIED","该纠错申请已执行。");
        if(!jdbc.queryForList("SELECT corrective_report_id FROM archive_applied_correction WHERE parent_report_id=? FOR UPDATE",Long.class,reportId).isEmpty()
            || !jdbc.queryForList("SELECT followup_report_id FROM archive_change_followup WHERE previous_report_id=? FOR UPDATE",Long.class,reportId).isEmpty()) throw conflict("CORRECTION_EXISTS","已有后续申请，请查看后续记录。");
        var current=jdbc.queryForList("SELECT id FROM employment_fact_version WHERE employment_id=? AND open_version=1 FOR UPDATE",Long.class,prior.employmentId());
        if(current.size()!=1) throw conflict("SCHEMA_NOT_READY","当前事实版本不完整。");
        if(current.equals(bases)) throw conflict("CORRECTION_NOT_STALE","基准尚未过期，请继续原申请核查。");
        if(request.expectedBaseVersionId()==null || !current.getFirst().equals(request.expectedBaseVersionId())) throw conflict("CORRECTION_BASE_CHANGED","当前版本再次变化，请重新核对后提交。");
        if(request.evidenceIds()==null||request.evidenceIds().isEmpty()) throw bad("INVALID_EVIDENCE","重新办理须关联证据。");
        var created=submitChangeReport(employeeId,new CreateChangeReport(prior.employmentId(),null,"CORRECTION",prior.fieldName(),null,request.reportedValue(),request.reason(),request.evidenceIds()),actor);
        jdbc.update("INSERT INTO archive_applied_correction(parent_report_id,corrective_report_id,base_version_id) VALUES (?,?,?)",reportId,created.id(),current.getFirst());
        return created;
    }

    @Transactional
    public ChangeReport correctAppliedChange(long employeeId, long reportId, CorrectAppliedChange request, String actor) {
        employee(employeeId);
        var prior = one("SELECT * FROM archive_change_report WHERE id=? AND employee_id=? FOR UPDATE", CHANGE_REPORT,
            "申报记录不存在", reportId, employeeId);
        one("SELECT r.*, d.name AS department_name FROM employment_record r JOIN department d ON d.id=r.department_id WHERE r.id=? AND r.employee_id=? FOR UPDATE",
            EMPLOYMENT,"任职记录不存在",prior.employmentId(),employeeId);
        var base = jdbc.queryForList("SELECT id FROM employment_fact_version WHERE employment_id=? AND source_report_id=? AND open_version=1 FOR UPDATE",
            Long.class, prior.employmentId(), reportId);
        if (base.size()!=1) throw conflict("APPLIED_BASE_NOT_CURRENT", "该申报未执行或其版本已被后续变更替代，请核对当前事实后重新申报。");
        if (!jdbc.queryForList("SELECT corrective_report_id FROM archive_applied_correction WHERE parent_report_id=? FOR UPDATE",Long.class,reportId).isEmpty())
            throw conflict("CORRECTION_EXISTS", "该执行记录已有纠错申请，请查看后续记录。");
        if (request.evidenceIds()==null || request.evidenceIds().isEmpty()) throw bad("INVALID_EVIDENCE", "纠错申请须关联证据。");
        var created = submitChangeReport(employeeId, new CreateChangeReport(prior.employmentId(),null,"CORRECTION",prior.fieldName(),
            null,request.reportedValue(),request.reason(),request.evidenceIds()),actor);
        jdbc.update("INSERT INTO archive_applied_correction(parent_report_id,corrective_report_id,base_version_id) VALUES (?,?,?)", reportId,created.id(),base.getFirst());
        return created;
    }

    private boolean reviewReopened(long reportId) {
        // Old databases have no reopen markers; existing reads/apply keep their old contract.
        Integer present = jdbc.queryForObject("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='archive_change_review_reopen'", Integer.class);
        // Callers already hold the report lock. Read current committed markers, not the
        // REPEATABLE READ snapshot opened by the earlier employee lookup before waiting.
        return present != null && present == 1 && !jdbc.queryForList(
            "SELECT id FROM archive_change_review_reopen WHERE report_id=? FOR UPDATE", Long.class, reportId).isEmpty();
    }

    public List<ReviewReopen> reviewReopens(long employeeId) {
        employee(employeeId);
        return jdbc.query("SELECT x.* FROM archive_change_review_reopen x JOIN archive_change_report r ON r.id=x.report_id WHERE r.employee_id=? ORDER BY x.id",
            (rs, n) -> new ReviewReopen(rs.getLong("id"), rs.getLong("report_id"), rs.getString("reason"),
                rs.getString("reopened_by"), rs.getTimestamp("reopened_at").toLocalDateTime()), employeeId);
    }

    @Transactional
    public ReviewReopen reopenChangeReview(long employeeId, long reportId, ReopenChangeReview request, String actor) {
        String reason = text(request.reason(), "重新核查原因", 500);
        String operator = text(actor, "操作人", 100);
        employee(employeeId);
        one("SELECT * FROM archive_change_report WHERE id=? AND employee_id=? FOR UPDATE", CHANGE_REPORT,
            "申报记录不存在", reportId, employeeId);
        requireNotSupersededCorrection(reportId);
        if (jdbc.queryForList("SELECT id FROM archive_change_review WHERE report_id=? FOR UPDATE", Long.class, reportId).isEmpty())
            throw conflict("REVIEW_REQUIRED", "该申报尚未核查，请先完成首次核查。");
        if (!jdbc.queryForList("SELECT id FROM employment_fact_version WHERE source_report_id=? FOR UPDATE", Long.class, reportId).isEmpty())
            throw conflict("ALREADY_APPLIED", "该申报已执行，不能通过重新核查标记撤销事实。");
        if (!jdbc.queryForList("SELECT followup_report_id FROM archive_change_followup WHERE previous_report_id=? FOR UPDATE", Long.class, reportId).isEmpty())
            throw conflict("FOLLOWUP_EXISTS", "该申报已有后续申报，请核对后续记录。");
        if (reviewReopened(reportId)) throw conflict("REVIEW_ALREADY_REOPENED", "该申报已标记重新核查。");
        long id = insert("INSERT INTO archive_change_review_reopen(report_id,reason,reopened_by) VALUES (?,?,?)", reportId, reason, operator);
        return jdbc.queryForObject("SELECT * FROM archive_change_review_reopen WHERE id=?",
            (rs, n) -> new ReviewReopen(rs.getLong("id"), rs.getLong("report_id"), rs.getString("reason"),
                rs.getString("reopened_by"), rs.getTimestamp("reopened_at").toLocalDateTime()), id);
    }

    public List<ChangeReview> changeReviews(long employeeId) {
        employee(employeeId);
        return jdbc.query("SELECT v.* FROM archive_change_review v JOIN archive_change_report r ON r.id=v.report_id WHERE r.employee_id=? ORDER BY v.id", CHANGE_REVIEW, employeeId);
    }

    public List<ChangeFollowup> changeFollowups(long employeeId) {
        employee(employeeId);
        return jdbc.query("SELECT f.previous_report_id,f.followup_report_id FROM archive_change_followup f JOIN archive_change_report r ON r.id=f.previous_report_id JOIN archive_change_report n ON n.id=f.followup_report_id WHERE r.employee_id=? AND n.employee_id=r.employee_id ORDER BY f.previous_report_id",
                (rs, n) -> new ChangeFollowup(rs.getLong(1), rs.getLong(2)), employeeId);
    }

    @Transactional
    public ChangeReport createChangeFollowup(long employeeId, long reportId, CreateChangeFollowup request, String actor) {
        employee(employeeId);
        var prior = one("SELECT * FROM archive_change_report WHERE id=? AND employee_id=? FOR UPDATE", CHANGE_REPORT,
                "申报记录不存在", reportId, employeeId);
        var reviews = jdbc.query("SELECT * FROM archive_change_review WHERE report_id=? FOR UPDATE", CHANGE_REVIEW, reportId);
        if (reviews.size() != 1 || (!java.util.Set.of("INSUFFICIENT", "CONFLICT").contains(reviews.getFirst().decision())
                && !reviewReopened(reportId)))
            throw conflict("FOLLOWUP_NOT_ALLOWED", "仅证据不足、冲突或已标记重新核查的申报可提交补充核查。");
        if (!jdbc.queryForList("SELECT followup_report_id FROM archive_change_followup WHERE previous_report_id=? FOR UPDATE", Long.class, reportId).isEmpty())
            throw conflict("FOLLOWUP_EXISTS", "该申报已有补充核查，请查看后续申报。");
        var existing = validatedEvidenceForUpdate(prior);
        if (request.evidenceIds() == null || request.evidenceIds().isEmpty() || request.evidenceIds().size() > 20)
            throw bad("INVALID_EVIDENCE", "请提供1至20份新增材料编号。");
        var added = new java.util.LinkedHashSet<Long>();
        for (Long item : request.evidenceIds()) added.add(positive(item, "证据编号"));
        if (added.stream().anyMatch(existing::contains))
            throw conflict("EVIDENCE_ALREADY_LINKED", "新增材料已关联原申报。");
        if (existing.size() + added.size() > 20) throw bad("TOO_MANY_EVIDENCE", "每次申报最多关联20份材料。");
        for (long evidenceId : added)
            if (jdbc.queryForObject("SELECT COUNT(*) FROM employment_evidence WHERE id=? AND employment_record_id=?", Long.class, evidenceId, prior.employmentId()) != 1L)
                throw bad("EVIDENCE_MISMATCH", "证据不存在或不属于该任职记录。");
        var combined = new java.util.ArrayList<Long>(existing);
        combined.addAll(added);
        String reason = text(request.reason(), "补充核查说明", 500);
        long id = insert("INSERT INTO archive_change_report(employee_id,employment_record_id,evidence_id,change_type,field_name,previous_value,reported_value,reason,submitted_by) VALUES (?,?,?,?,?,?,?,?,?)",
                employeeId, prior.employmentId(), prior.evidenceId() != null ? prior.evidenceId() : combined.getFirst(), prior.changeType(), prior.fieldName(), prior.previousValue(), prior.reportedValue(), reason, text(actor, "提交人", 100));
        for (long evidenceId : combined) jdbc.update("INSERT INTO archive_change_report_evidence(report_id,evidence_id) VALUES (?,?)", id, evidenceId);
        jdbc.update("INSERT INTO archive_change_followup(previous_report_id,followup_report_id) VALUES (?,?)", reportId, id);
        if (correctionSchemaReady()) {
            var bases = jdbc.queryForList("SELECT base_version_id FROM archive_applied_correction WHERE corrective_report_id=? FOR UPDATE",Long.class,reportId);
            if (!bases.isEmpty()) jdbc.update("INSERT INTO archive_applied_correction(parent_report_id,corrective_report_id,base_version_id) VALUES (?,?,?)",reportId,id,bases.getFirst());
        }
        var result = one("SELECT * FROM archive_change_report WHERE id=? AND employee_id=?", CHANGE_REPORT, "申报记录不存在", id, employeeId);
        return withEvidence(result, combined.stream().sorted().toList());
    }

    public List<FactVersion> factVersions(long employeeId) {
        employee(employeeId);
        return jdbc.query("SELECT v.version_no,v.employment_id,v.department_id,d.name AS department_name,"
                + "v.valid_from,v.valid_to,v.current_flag,v.system_from,v.system_to,v.source_report_id,v.change_kind,v.operator_name "
                + "FROM employment_fact_version v JOIN employment_record r ON r.id=v.employment_id "
                + "JOIN department d ON d.id=v.department_id WHERE r.employee_id=? "
                + "ORDER BY v.employment_id,v.version_no", FACT_VERSION, employeeId);
    }

    /** Versions that the system considered valid at the given system time; left-closed, right-open. */
    public List<FactVersion> factVersionsAt(long employeeId, LocalDateTime systemTime) {
        employee(employeeId);
        if (systemTime == null) throw bad("MISSING_TIME", "系统时间不能为空。");
        return jdbc.query("SELECT v.version_no,v.employment_id,v.department_id,d.name AS department_name,"
                + "v.valid_from,v.valid_to,v.current_flag,v.system_from,v.system_to,v.source_report_id,v.change_kind,v.operator_name "
                + "FROM employment_fact_version v JOIN employment_record r ON r.id=v.employment_id "
                + "JOIN department d ON d.id=v.department_id "
                + "WHERE r.employee_id=? AND v.system_from<=? AND (v.system_to IS NULL OR v.system_to>?) "
                + "ORDER BY v.employment_id,v.version_no", FACT_VERSION, employeeId, systemTime, systemTime);
    }

    /**
     * Deterministic conflict signals for one claim. This only describes what the data
     * already contradicts; it never sets a review decision and never touches the fact.
     */
    public ChangeConflictReport changeConflicts(long employeeId, long reportId) {
        employee(employeeId);
        var report = one("SELECT * FROM archive_change_report WHERE id=? AND employee_id=?", CHANGE_REPORT,
                "申报记录不存在", reportId, employeeId);
        return inspectConflicts(report);
    }

    /** Same signals for every claim still waiting for a review, so a reviewer can triage. */
    public List<ChangeConflictReport> pendingChangeConflicts(long employeeId) {
        employee(employeeId);
        return jdbc.query("SELECT r.* FROM archive_change_report r WHERE r.employee_id=? AND NOT EXISTS "
                        + "(SELECT 1 FROM archive_change_review v WHERE v.report_id=r.id) ORDER BY r.id",
                CHANGE_REPORT, employeeId).stream().map(this::inspectConflicts).toList();
    }

    private ChangeConflictReport inspectConflicts(ChangeReport report) {
        long employeeId = report.employeeId();
        var record = one("SELECT r.*, d.name AS department_name FROM employment_record r JOIN department d ON d.id=r.department_id "
                + "WHERE r.id=?", EMPLOYMENT, "任职记录不存在", report.employmentId());
        String field = report.fieldName();
        String claimed = report.reportedValue();
        String actual = switch (field) {
            case "department" -> record.departmentName();
            case "valid_from" -> record.validFrom().toString();
            default -> record.validTo() == null ? null : record.validTo().toString();
        };
        var linked = new java.util.LinkedHashSet<>(jdbc.queryForList(
                "SELECT evidence_id FROM archive_change_report_evidence WHERE report_id=? ORDER BY evidence_id", Long.class, report.id()));
        if (linked.isEmpty() && report.evidenceId() != null) linked.add(report.evidenceId());
        var signals = new java.util.ArrayList<ChangeConflict>();
        // An applied claim is settled history: reporting staleness or evidence quality for it
        // would only be noise, because the fact already moved and the report is never rewritten.
        if (jdbc.queryForObject("SELECT COUNT(*) FROM employment_fact_version WHERE source_report_id=?", Long.class, report.id()) != 0) {
            signals.add(signal("ALREADY_APPLIED", "BLOCKING", "该申报已执行并产生过事实版本。", ""));
            return new ChangeConflictReport(report.id(), employeeId, field, claimed, actual, linked.size(),
                    LocalDateTime.now(BUSINESS_ZONE), signals);
        }
        if (linked.isEmpty())
            signals.add(signal("NO_EVIDENCE", "ADVISORY", "申报没有关联任何材料，无法据此判断依据是否充分。", ""));
        var texts = new java.util.ArrayList<String>();
        if (!linked.isEmpty()) {
            var thin = new java.util.ArrayList<Long>();
            jdbc.query("SELECT id,title,content FROM employment_evidence WHERE employment_record_id=? ORDER BY id", rs -> {
                long id = rs.getLong("id");
                if (!linked.contains(id)) return;
                String content = rs.getString("content");
                texts.add((rs.getString("title") == null ? "" : rs.getString("title")) + "\n" + (content == null ? "" : content));
                if (content == null || content.strip().length() < 10) thin.add(id);
            }, report.employmentId());
            if (!thin.isEmpty())
                signals.add(signal("EVIDENCE_TOO_THIN", "ADVISORY", "有材料正文过短，难以作为依据。", "材料编号 " + thin));
        }
        if (report.previousValue() != null && !report.previousValue().equals(actual))
            signals.add(signal("STALE_PREVIOUS_VALUE", "BLOCKING", "申报原值与当前任职事实不一致，执行会被拒绝。",
                    "申报原值 " + report.previousValue() + "，当前 " + actual));
        boolean claimUsable = true;
        switch (field) {
            case "department" -> {
                Long found = jdbc.queryForObject("SELECT COUNT(*) FROM department WHERE name=?", Long.class, claimed);
                if (found == null || found != 1L) {
                    claimUsable = false;
                    signals.add(signal("CLAIM_VALUE_INVALID", "BLOCKING", "申报的部门名称不存在或重名，执行会被拒绝。", "申报值 " + claimed));
                }
            }
            case "valid_from" -> {
                try {
                    validateClaimDate(claimed);
                    LocalDate from = LocalDate.parse(claimed);
                    if (from.isAfter(LocalDate.now(BUSINESS_ZONE))) {
                        claimUsable = false;
                        signals.add(signal("CLAIM_VALUE_INVALID", "BLOCKING", "任职开始日不能晚于今天，执行会被拒绝。", "申报值 " + claimed));
                    } else if (record.validTo() != null && !record.validTo().isAfter(from)) {
                        claimUsable = false;
                        signals.add(signal("CLAIM_VALUE_INVALID", "BLOCKING", "任职开始日必须早于结束日，执行会被拒绝。", "申报值 " + claimed));
                    }
                } catch (BusinessException ex) {
                    claimUsable = false;
                    signals.add(signal("CLAIM_VALUE_INVALID", "BLOCKING", "申报日期格式不受支持，执行会被拒绝。", "申报值 " + claimed));
                }
            }
            default -> {
                try {
                    validateClaimDate(claimed);
                    if (!LocalDate.parse(claimed).isAfter(record.validFrom())) {
                        claimUsable = false;
                        signals.add(signal("CLAIM_VALUE_INVALID", "BLOCKING", "任职结束日必须晚于开始日，执行会被拒绝。", "申报值 " + claimed));
                    }
                } catch (BusinessException ex) {
                    claimUsable = false;
                    signals.add(signal("CLAIM_VALUE_INVALID", "BLOCKING", "申报日期格式不受支持，执行会被拒绝。", "申报值 " + claimed));
                }
                if (record.current())
                    signals.add(signal("REQUIRES_TRANSFER_PATH", "BLOCKING",
                            "结束当前任职需走调岗或离职流程，执行会被拒绝。", ""));
            }
        }
        if (claimUsable && !"department".equals(field)) {
            LocalDate from = "valid_from".equals(field) ? LocalDate.parse(claimed) : record.validFrom();
            LocalDate to = "valid_to".equals(field) ? LocalDate.parse(claimed) : record.validTo();
            LocalDate upper = to == null ? LocalDate.of(9999, 12, 31) : to;
            Long clashes = jdbc.queryForObject("SELECT COUNT(*) FROM employment_record WHERE employee_id=? AND id<>? "
                    + "AND valid_from<? AND (valid_to IS NULL OR valid_to>?)", Long.class, employeeId, record.id(), upper, from);
            if (clashes != null && clashes != 0)
                signals.add(signal("OVERLAPPING_EMPLOYMENT", "BLOCKING", "变更后的任职区间与既有任职重叠，执行会被拒绝。", "重叠记录 " + clashes + " 条"));
            LocalDate claimedDate = LocalDate.parse(claimed);
            var dates = new java.util.TreeSet<LocalDate>();
            for (String text : texts) dates.addAll(datesIn(text));
            if (!dates.isEmpty() && !dates.contains(claimedDate))
                signals.add(signal("EVIDENCE_DATE_MISMATCH", "ADVISORY", "材料中出现的日期与申报值不一致，需人工核对依据。",
                        "材料日期 " + dates + "，申报值 " + claimed));
            else if (dates.size() > 1)
                signals.add(signal("EVIDENCE_DATES_AMBIGUOUS", "ADVISORY", "材料中出现多个不同日期，需人工确认哪一个是依据。",
                        "材料日期 " + dates + "，申报值 " + claimed));
        }
        var rivals = jdbc.query("SELECT r.id,r.reported_value FROM archive_change_report r "
                        + "JOIN archive_change_review v ON v.report_id=r.id WHERE r.employment_record_id=? AND r.field_name=? "
                        + "AND r.id<>? AND v.decision='SUPPORTED' AND r.reported_value<>? ORDER BY r.id",
                (rs, n) -> rs.getLong("id") + "=" + rs.getString("reported_value"), record.id(), field, report.id(), claimed);
        if (!rivals.isEmpty())
            signals.add(signal("CONFLICTING_SUPPORTED_CLAIMS", "ADVISORY",
                    "同一字段另有已判定为证据支持但取值不同的申报，两者不可能同时成立。", "申报 " + rivals));
        return new ChangeConflictReport(report.id(), employeeId, field, claimed, actual, linked.size(),
                LocalDateTime.now(BUSINESS_ZONE), signals);
    }

    private static ChangeConflict signal(String code, String severity, String message, String detail) {
        return new ChangeConflict(code, severity, message, detail);
    }

    /** Dates written as 2023-06-30, 2023/6/30 or 2023年6月30日; invalid dates are ignored. */
    static java.util.Set<LocalDate> datesIn(String text) {
        var found = new java.util.TreeSet<LocalDate>();
        if (text == null) return found;
        var matcher = java.util.regex.Pattern.compile("(\\d{4})[-/.年](\\d{1,2})[-/.月](\\d{1,2})日?").matcher(text);
        while (matcher.find()) {
            try {
                found.add(LocalDate.of(Integer.parseInt(matcher.group(1)), Integer.parseInt(matcher.group(2)),
                        Integer.parseInt(matcher.group(3))));
            } catch (java.time.DateTimeException ignored) {
                // A shape-valid but impossible date such as 2023-02-30 is not evidence of anything.
            }
        }
        return found;
    }

    /**
     * Applies a human-reviewed change claim to the employment fact.
     * Claims stay claims until this runs; the report and its review are never rewritten.
     */
    @Transactional
    public AppliedChange applyChangeReport(long employeeId, long reportId, String actor) {
        employee(employeeId);
        var report = one("SELECT * FROM archive_change_report WHERE id=? AND employee_id=? FOR UPDATE",
                CHANGE_REPORT, "申报记录不存在", reportId, employeeId);
        var review = one("SELECT * FROM archive_change_review WHERE report_id=? FOR UPDATE",
                CHANGE_REVIEW, "申报尚未核查，不能执行。", reportId);
        if (!"SUPPORTED".equals(review.decision()))
            throw conflict("REPORT_NOT_SUPPORTED", "仅证据支持的已核查申报可执行。");
        var record = one("SELECT r.*, d.name AS department_name FROM employment_record r JOIN department d ON d.id=r.department_id "
                + "WHERE r.id=? AND r.employee_id=? FOR UPDATE", EMPLOYMENT, "任职记录不存在", report.employmentId(), employeeId);
        // Idempotency: one report produces at most one fact version. This runs after the
        // record lock and is a locking (current) read, so a concurrent apply that already
        // committed is visible here even under REPEATABLE READ.
        if (!jdbc.queryForList("SELECT id FROM employment_fact_version WHERE employment_id=? AND source_report_id=? FOR UPDATE",
                Long.class, record.id(), reportId).isEmpty())
            throw conflict("ALREADY_APPLIED", "该申报已执行，不能重复执行。");
        if (reviewReopened(reportId))
            throw conflict("REVIEW_REOPEN_REQUIRED", "该申报已标记重新核查，不能执行原结论；请完成后续申报核查。");
        if (correctionSchemaReady()) {
            var bases = jdbc.queryForList("SELECT base_version_id FROM archive_applied_correction WHERE corrective_report_id=? FOR UPDATE",Long.class,reportId);
            if (!bases.isEmpty() && !jdbc.queryForList("SELECT corrective_report_id FROM archive_applied_correction WHERE parent_report_id=? FOR UPDATE",Long.class,reportId).isEmpty())
                throw conflict("CORRECTION_SUPERSEDED", "该申请已有后续办理记录，请查看新申请。");
            if (!bases.isEmpty() && !jdbc.queryForList("SELECT id FROM employment_fact_version WHERE employment_id=? AND open_version=1 FOR UPDATE",Long.class,record.id()).equals(bases))
                throw conflict("CORRECTION_BASE_CHANGED", "纠错申请基于的事实版本已变化，请重新核对并申报。");
        }
        String field = report.fieldName();
        String actual = switch (field) {
            case "department" -> record.departmentName();
            case "valid_from" -> record.validFrom().toString();
            default -> record.validTo() == null ? null : record.validTo().toString();
        };
        if (report.previousValue() != null && !report.previousValue().equals(actual))
            throw conflict("STALE_PREVIOUS_VALUE", "申报原值与当前任职记录不一致，请重新申报后执行。");
        String claimed = report.reportedValue();
        long departmentId = record.departmentId();
        LocalDate validFrom = record.validFrom();
        LocalDate validTo = record.validTo();
        boolean current = record.current();
        switch (field) {
            case "department" -> {
                var ids = jdbc.queryForList("SELECT id FROM department WHERE name=?", Long.class, claimed);
                if (ids.size() != 1) throw bad("INVALID_CLAIM_VALUE", "申报的部门名称不存在或重名。");
                departmentId = ids.getFirst();
            }
            case "valid_from" -> {
                validateClaimDate(claimed);
                validFrom = LocalDate.parse(claimed);
                if (validFrom.isAfter(LocalDate.now(BUSINESS_ZONE))) throw bad("FUTURE_DATE_UNSUPPORTED", "任职开始日不能晚于今天。");
                if (validTo != null && !validTo.isAfter(validFrom)) throw bad("INVALID_CLAIM_VALUE", "任职开始日必须早于结束日。");
            }
            default -> {
                validateClaimDate(claimed);
                validTo = LocalDate.parse(claimed);
                if (!validTo.isAfter(validFrom)) throw bad("INVALID_CLAIM_VALUE", "任职结束日必须晚于开始日。");
                // Ending the current employment changes current_flag semantics; the transfer path owns that.
                if (current) throw conflict("REQUIRES_TRANSFER_PATH", "结束当前任职需走调岗或离职流程。");
            }
        }
        if (!"department".equals(field)) requireNoOverlap(employeeId, record.id(), validFrom, validTo);
        // One timestamp closes the old version and opens the new one, so the two system windows meet
        // exactly: no instant reports neither belief, and none reports both.
        LocalDateTime now = dbNow();
        int closed = jdbc.update("UPDATE employment_fact_version SET system_to=?, open_version=NULL, current_flag=NULL "
                + "WHERE employment_id=? AND open_version=1", now, record.id());
        if (closed != 1) throw conflict("SCHEMA_NOT_READY", "任职版本记录缺失，请先完成 011 迁移并回填。");
        Integer previous = jdbc.queryForObject("SELECT COALESCE(MAX(version_no),0) FROM employment_fact_version WHERE employment_id=?",
                Integer.class, record.id());
        int versionNo = (previous == null ? 0 : previous) + 1;
        insert("INSERT INTO employment_fact_version(employment_id,version_no,department_id,valid_from,valid_to,current_flag,"
                        + "system_from,system_to,open_version,source_report_id,change_kind,operator_name) "
                        + "VALUES (?,?,?,?,?,?,?,NULL,1,?,?,?)",
                record.id(), versionNo, departmentId, validFrom, validTo, current ? 1 : null, now, reportId, report.changeType(),
                text(actor, "操作人", 100));
        jdbc.update("UPDATE employment_record SET department_id=?, valid_from=?, valid_to=?, current_flag=? WHERE id=?",
                departmentId, validFrom, validTo, current ? 1 : null, record.id());
        if ("department".equals(field) && current)
            jdbc.update("UPDATE employee SET current_department_id=? WHERE id=?", departmentId, employeeId);
        return new AppliedChange(reportId, record.id(), field, actual, claimed, versionNo, now);
    }

    /** The database clock, so every row written by one transaction shares one system time. */
    private LocalDateTime dbNow() {
        return jdbc.queryForObject("SELECT CURRENT_TIMESTAMP(6)", LocalDateTime.class);
    }

    private void requireNoOverlap(long employeeId, long employmentId, LocalDate from, LocalDate to) {
        LocalDate upper = to == null ? LocalDate.of(9999, 12, 31) : to;
        Long conflicts = jdbc.queryForObject("SELECT COUNT(*) FROM employment_record WHERE employee_id=? AND id<>? "
                + "AND valid_from < ? AND (valid_to IS NULL OR valid_to > ?)", Long.class, employeeId, employmentId, upper, from);
        if (conflicts != null && conflicts != 0)
            throw bad("OVERLAPPING_EMPLOYMENT", "变更后的任职区间与既有任职重叠。");
    }

    @Transactional
    public ChangeReport addChangeEvidence(long employeeId, long reportId, AddChangeEvidence request) {
        employee(employeeId);
        var report = one("SELECT * FROM archive_change_report WHERE id=? AND employee_id=? FOR UPDATE", CHANGE_REPORT,
                "申报记录不存在", reportId, employeeId);
        if (!jdbc.queryForList("SELECT id FROM archive_change_review WHERE report_id=? FOR UPDATE", Long.class, reportId).isEmpty())
            throw conflict("ALREADY_REVIEWED", "该申报已有核查结论，不能再补充材料。");
        if (request.evidenceIds() == null || request.evidenceIds().isEmpty() || request.evidenceIds().size() > 20)
            throw bad("INVALID_EVIDENCE", "请提供1至20份材料编号。");
        var requested = new java.util.LinkedHashSet<Long>();
        for (Long item : request.evidenceIds()) requested.add(positive(item, "证据编号"));
        var existing = validatedEvidenceForUpdate(report);
        if (requested.stream().anyMatch(existing::contains))
            throw conflict("EVIDENCE_ALREADY_LINKED", "材料已关联该申报，请刷新后核对。");
        if (existing.size() + requested.size() > 20)
            throw bad("TOO_MANY_EVIDENCE", "每次申报最多关联20份材料。");
        for (long evidenceId : requested) {
            if (jdbc.queryForObject("SELECT COUNT(*) FROM employment_evidence WHERE id=? AND employment_record_id=?", Long.class, evidenceId, report.employmentId()) != 1L)
                throw bad("EVIDENCE_MISMATCH", "证据不存在或不属于该任职记录。");
        }
        for (long evidenceId : requested)
            jdbc.update("INSERT INTO archive_change_report_evidence(report_id,evidence_id) VALUES (?,?)", reportId, evidenceId);
        if (report.evidenceId() == null)
            jdbc.update("UPDATE archive_change_report SET evidence_id=? WHERE id=?", requested.getFirst(), reportId);
        var updated = one("SELECT * FROM archive_change_report WHERE id=? AND employee_id=? FOR UPDATE", CHANGE_REPORT, "申报记录不存在", reportId, employeeId);
        var ids = jdbc.queryForList("SELECT evidence_id FROM archive_change_report_evidence WHERE report_id=? ORDER BY evidence_id FOR UPDATE", Long.class, reportId);
        return withEvidence(updated, ids);
    }

    @Transactional
    public ChangeReview reviewChangeReport(long employeeId, long reportId, CreateChangeReview request, String actor) {
        employee(employeeId);
        var report = one("SELECT * FROM archive_change_report WHERE id=? AND employee_id=? FOR UPDATE", CHANGE_REPORT, "申报记录不存在", reportId, employeeId);
        String decision = text(request.decision(), "核查结论", 24);
        if (!java.util.Set.of("SUPPORTED", "INSUFFICIENT", "CONFLICT").contains(decision))
            throw bad("INVALID_DECISION", "核查结论不受支持。");
        String rationale = text(request.rationale(), "核查依据", 1000);
        if (!jdbc.queryForList("SELECT id FROM archive_change_review WHERE report_id=? FOR UPDATE", Long.class, reportId).isEmpty())
            throw conflict("ALREADY_REVIEWED", "该申报已有核查结论，请刷新后查看。");
        validatedEvidenceForUpdate(report);
        long id = insert("INSERT INTO archive_change_review(report_id,decision,rationale,reviewed_by) VALUES (?,?,?,?)", reportId, decision, rationale, text(actor, "核查人", 100));
        return one("SELECT * FROM archive_change_review WHERE id=?", CHANGE_REVIEW, "核查记录不存在", id);
    }

    @Transactional
    public ChangeReport submitChangeReport(long employeeId, CreateChangeReport request, String actor) {
        employee(employeeId);
        long employmentId = positive(request.employmentId(), "任职记录编号");
        var records = jdbc.query("SELECT r.*, d.name AS department_name FROM employment_record r JOIN department d ON d.id=r.department_id "
                + "WHERE r.id=? AND r.employee_id=? FOR UPDATE", EMPLOYMENT, employmentId, employeeId);
        if (records.size() != 1)
            throw bad("EMPLOYMENT_NOT_FOUND", "任职记录不存在或不属于该员工。");
        Employment record = records.getFirst();
        var evidenceIds = new java.util.LinkedHashSet<Long>();
        if (request.evidenceId() != null) evidenceIds.add(positive(request.evidenceId(), "证据编号"));
        if (request.evidenceIds() != null) {
            if (request.evidenceIds().size() > 20) throw bad("TOO_MANY_EVIDENCE", "每次申报最多关联20份材料。");
            for (Long item : request.evidenceIds()) evidenceIds.add(positive(item, "证据编号"));
        }
        if (evidenceIds.size() > 20) throw bad("TOO_MANY_EVIDENCE", "每次申报最多关联20份材料。");
        for (long evidenceId : evidenceIds) {
            if (jdbc.queryForObject("SELECT COUNT(*) FROM employment_evidence WHERE id=? AND employment_record_id=?", Long.class, evidenceId, employmentId) != 1L)
                throw bad("EVIDENCE_MISMATCH", "证据不存在或不属于该任职记录。");
        }
        String type = text(request.changeType(), "变更类型", 16);
        String field = text(request.fieldName(), "变更字段", 32);
        if (!java.util.Set.of("CORRECTION", "BACKFILL").contains(type) || !java.util.Set.of("department", "valid_from", "valid_to").contains(field))
            throw bad("INVALID_CHANGE", "变更类型或字段不受支持。");
        String before = request.previousValue() == null ? null : text(request.previousValue(), "原值", 500);
        String after = text(request.reportedValue(), "申报值", 500);
        String actual = switch (field) {
            case "department" -> record.departmentName();
            case "valid_from" -> record.validFrom().toString();
            default -> record.validTo() == null ? null : record.validTo().toString();
        };
        if (!field.equals("department")) {
            validateClaimDate(after);
            if (before != null) validateClaimDate(before);
        } else if (after.length() > 100) {
            throw bad("INVALID_FIELD", "申报部门名称长度不能超过 100。");
        }
        if (before != null && !before.equals(actual))
            throw conflict("STALE_PREVIOUS_VALUE", "原值与当前任职记录不一致，请刷新核对后重新申报。");
        // Missing previousValue means capture the database value, not an unknown
        // or caller-asserted historical fact. The proposed value remains a claim.
        before = actual;
        String reason = text(request.reason(), "申报原因", 500);
        long id = insert("INSERT INTO archive_change_report(employee_id,employment_record_id,evidence_id,change_type,field_name,previous_value,reported_value,reason,submitted_by) VALUES (?,?,?,?,?,?,?,?,?)",
                employeeId, employmentId, evidenceIds.stream().findFirst().orElse(null), type, field, before, after, reason, text(actor, "提交人", 100));
        for (long evidenceId : evidenceIds)
            jdbc.update("INSERT INTO archive_change_report_evidence(report_id,evidence_id) VALUES (?,?)", id, evidenceId);
        var report = one("SELECT * FROM archive_change_report WHERE id=? AND employee_id=?", CHANGE_REPORT, "核查记录不存在", id, employeeId);
        return withEvidence(report, evidenceIds.stream().sorted().toList());
    }

    @Transactional
    public EmploymentEvidence addEmploymentEvidence(long employeeId, CreateEmploymentEvidence request) {
        employee(employeeId);
        long employmentId = positive(request.employmentId(), "任职记录编号");
        if (jdbc.queryForObject("SELECT COUNT(*) FROM employment_record WHERE id=? AND employee_id=?", Long.class, employmentId, employeeId) != 1L)
            throw bad("EMPLOYMENT_NOT_FOUND", "任职记录不存在或不属于该员工。");
        String title = text(request.title(), "材料标题", 200);
        String content = text(request.content(), "材料内容", 10000);
        long id = insert("INSERT INTO employment_evidence(employment_record_id,title,content) VALUES (?,?,?)", employmentId, title, content);
        return one("SELECT * FROM employment_evidence WHERE id=?", (rs,n) -> new EmploymentEvidence(rs.getLong("id"), rs.getLong("employment_record_id"), rs.getString("title"), rs.getString("content"), rs.getTimestamp("recorded_at").toLocalDateTime()), "材料不存在", id);
    }

    @Transactional
    public Transfer createTransfer(CreateTransfer request) {
        long employeeId = positive(request.employeeId(), "员工编号");
        long targetId = positive(request.targetDepartmentId(), "目标部门编号");
        LocalDate date = pastOrToday(request.effectiveDate(), "生效日期");
        String reason = text(request.reason(), "申请原因", 500);
        Employee current = employee(employeeId, true);
        // The employee lock serializes all service creation paths. A locking
        // read sees committed pending rows even inside an older outer snapshot.
        if (!jdbc.queryForList("SELECT id FROM transfer_request WHERE employee_id=? AND status='PENDING' LIMIT 1 FOR UPDATE", Long.class, employeeId).isEmpty())
            throw conflict("PENDING_TRANSFER_EXISTS", "该员工已有待审批申请，请先处理后再发起。");
        requireDepartment(targetId);
        if (current.departmentId() == targetId) throw bad("SAME_DEPARTMENT", "目标部门不能与当前部门相同。");
        Employment active = activeEmployment(employeeId);
        validateEffectiveDate(date, active.validFrom());
        long id = insert("INSERT INTO transfer_request(employee_id, source_department_id, target_department_id, "
                        + "effective_date, reason, status) VALUES (?, ?, ?, ?, ?, 'PENDING')",
                employeeId, current.departmentId(), targetId, date, reason);
        return transfer(id);
    }

    public Transfer transfer(long id) { return transfer(id, false); }

    private Transfer transfer(long id, boolean lock) {
        return one("SELECT * FROM transfer_request WHERE id=?" + (lock ? " FOR UPDATE" : ""), TRANSFER, "调岗申请不存在", id);
    }

    @Transactional
    public Transfer approve(long id, ReviewTransfer request) {
        String reviewer = text(request.reviewer(), "审批人", 100);
        Transfer transfer = transfer(id, true);
        requirePending(transfer);
        Employee current = employee(transfer.employeeId(), true);
        if (current.departmentId() != transfer.sourceDepartmentId()) {
            throw conflict("STALE_REQUEST", "员工当前部门已变化，请重新发起申请。");
        }
        Employment active = activeEmployment(transfer.employeeId());
        if (active.departmentId() != current.departmentId()) {
            throw conflict("INCONSISTENT_ARCHIVE", "员工当前部门与任职记录不一致，请先核查。");
        }
        pastOrToday(transfer.effectiveDate(), "生效日期");
        validateEffectiveDate(transfer.effectiveDate(), active.validFrom());

        // The request, employee, current history and audit change share one database transaction.
        int closed = jdbc.update("UPDATE employment_record SET valid_to=?, current_flag=NULL WHERE id=? AND current_flag=1",
                transfer.effectiveDate(), active.id());
        if (closed != 1) throw conflict("STALE_ARCHIVE", "任职记录已变化，请重试。");
        // The version table follows the same transaction: the old record's ending is itself a fact change,
        // so it becomes a new version rather than an edit of the version that described it before.
        LocalDateTime now = dbNow();
        if (jdbc.update("UPDATE employment_fact_version SET system_to=?, open_version=NULL, current_flag=NULL "
                + "WHERE employment_id=? AND open_version=1", now, active.id()) != 1)
            throw conflict("SCHEMA_NOT_READY", "任职版本记录缺失，请先完成 011 迁移并回填。");
        Integer previous = jdbc.queryForObject("SELECT COALESCE(MAX(version_no),0) FROM employment_fact_version WHERE employment_id=?",
                Integer.class, active.id());
        insert("INSERT INTO employment_fact_version(employment_id,version_no,department_id,valid_from,valid_to,current_flag,"
                        + "system_from,system_to,open_version,change_kind,operator_name) VALUES (?,?,?,?,?,NULL,?,NULL,1,'TRANSFER',?)",
                active.id(), (previous == null ? 0 : previous) + 1, active.departmentId(), active.validFrom(),
                transfer.effectiveDate(), now, reviewer);
        long newId = insert("INSERT INTO employment_record(employee_id, department_id, valid_from, current_flag) VALUES (?, ?, ?, 1)",
                transfer.employeeId(), transfer.targetDepartmentId(), transfer.effectiveDate());
        insert("INSERT INTO employment_fact_version(employment_id,version_no,department_id,valid_from,valid_to,current_flag,"
                        + "system_from,system_to,open_version,change_kind,operator_name) VALUES (?,1,?,?,NULL,1,?,NULL,1,'TRANSFER',?)",
                newId, transfer.targetDepartmentId(), transfer.effectiveDate(), now, reviewer);
        jdbc.update("UPDATE employee SET current_department_id=? WHERE id=?", transfer.targetDepartmentId(), transfer.employeeId());
        jdbc.update("UPDATE transfer_request SET status='APPROVED', reviewer=?, reviewed_at=CURRENT_TIMESTAMP(6) WHERE id=?",
                reviewer, id);
        insert("INSERT INTO archive_revision(transfer_request_id, employee_id, old_employment_id, new_employment_id, "
                        + "previous_valid_to, closed_valid_to, operator_name, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                id, transfer.employeeId(), active.id(), newId, active.validTo(), transfer.effectiveDate(), reviewer, transfer.reason());
        return transfer(id);
    }

    @Transactional
    public Transfer reject(long id, ReviewTransfer request) {
        String reviewer = text(request.reviewer(), "审批人", 100);
        Transfer transfer = transfer(id, true);
        requirePending(transfer);
        jdbc.update("UPDATE transfer_request SET status='REJECTED', reviewer=?, reviewed_at=CURRENT_TIMESTAMP(6) WHERE id=?",
                reviewer, id);
        return transfer(id);
    }

    private Employment activeEmployment(long employeeId) {
        return one("SELECT r.*, d.name AS department_name FROM employment_record r JOIN department d ON d.id=r.department_id "
                + "WHERE r.employee_id=? AND r.current_flag=1 FOR UPDATE", EMPLOYMENT, "没有当前任职记录", employeeId);
    }

    private void requireDepartment(long id) {
        one("SELECT id, name FROM department WHERE id=?", (rs, n) -> new Department(rs.getLong(1), rs.getString(2)), "部门不存在", id);
    }

    private void requirePending(Transfer transfer) {
        if (!"PENDING".equals(transfer.status())) throw conflict("ALREADY_REVIEWED", "申请已处理，不能重复审批。");
    }

    private static void validateEffectiveDate(LocalDate effective, LocalDate start) {
        if (!effective.isAfter(start)) throw bad("INVALID_EFFECTIVE_DATE", "调岗生效日期必须晚于当前任职开始日。");
    }

    private static void validateClaimDate(String value) {
        try {
            if (!value.matches("[0-9]{4}-[0-9]{2}-[0-9]{2}") || LocalDate.parse(value).getYear() < 1000)
                throw new java.time.DateTimeException("unsupported date");
        } catch (java.time.DateTimeException ex) {
            throw bad("INVALID_CHANGE_DATE", "日期申报值和原值必须是有效的 YYYY-MM-DD 日期（1000–9999 年）。");
        }
    }

    private static LocalDate pastOrToday(LocalDate date, String label) {
        if (date == null) throw bad("MISSING_DATE", label + "不能为空。");
        if (date.isAfter(LocalDate.now(BUSINESS_ZONE))) throw bad("FUTURE_DATE_UNSUPPORTED", "第一阶段暂不支持未来生效日期。");
        return date;
    }

    private static String text(String value, String label, int max) {
        if (value == null || value.isBlank() || value.trim().length() > max) {
            throw bad("INVALID_FIELD", label + "不能为空且长度不能超过 " + max + "。");
        }
        return value.trim();
    }

    private static long positive(Long value, String label) {
        if (value == null || value <= 0) throw bad("INVALID_ID", label + "必须为正整数。");
        return value;
    }

    private static BusinessException bad(String code, String message) { return new BusinessException(HttpStatus.BAD_REQUEST, code, message); }
    private static BusinessException conflict(String code, String message) { return new BusinessException(HttpStatus.CONFLICT, code, message); }

    private <T> T one(String sql, RowMapper<T> mapper, String missing, Object... args) {
        List<T> result = jdbc.query(sql, mapper, args);
        if (result.isEmpty()) throw new BusinessException(HttpStatus.NOT_FOUND, "NOT_FOUND", missing);
        if (result.size() != 1) throw conflict("DATA_INCONSISTENT", "发现多条不应重复的记录。");
        return result.getFirst();
    }

    private long insert(String sql, Object... values) {
        KeyHolder keys = new GeneratedKeyHolder();
        jdbc.update(con -> {
            PreparedStatement ps = con.prepareStatement(sql, Statement.RETURN_GENERATED_KEYS);
            for (int i = 0; i < values.length; i++) ps.setObject(i + 1, values[i]);
            return ps;
        }, keys);
        Number key = keys.getKey();
        if (key == null) throw new IllegalStateException("数据库未返回新记录编号。");
        return key.longValue();
    }

    private static final RowMapper<Employee> EMPLOYEE = (rs, n) -> new Employee(
            rs.getLong("id"), rs.getString("name"), rs.getLong("current_department_id"), rs.getString("department_name"));
    private static final RowMapper<ChangeReport> CHANGE_REPORT = (rs, n) -> new ChangeReport(
            rs.getLong("id"), rs.getLong("employee_id"), rs.getLong("employment_record_id"), rs.getObject("evidence_id", Long.class),
            rs.getString("change_type"), rs.getString("field_name"), rs.getString("previous_value"), rs.getString("reported_value"),
            rs.getString("reason"), rs.getString("submitted_by"), rs.getTimestamp("recorded_at").toLocalDateTime(), List.of());
    private static final RowMapper<ChangeReview> CHANGE_REVIEW = (rs, n) -> new ChangeReview(
            rs.getLong("id"), rs.getLong("report_id"), rs.getString("decision"), rs.getString("rationale"),
            rs.getString("reviewed_by"), rs.getTimestamp("reviewed_at").toLocalDateTime());
    private static final RowMapper<Employment> EMPLOYMENT = (rs, n) -> new Employment(
            rs.getLong("id"), rs.getLong("employee_id"), rs.getLong("department_id"), rs.getString("department_name"),
            date(rs, "valid_from"), date(rs, "valid_to"), rs.getObject("current_flag") != null,
            rs.getTimestamp("recorded_at").toLocalDateTime());
    private static final RowMapper<FactVersion> FACT_VERSION = (rs, n) -> new FactVersion(
            rs.getLong("version_no"), rs.getLong("employment_id"), rs.getLong("department_id"), rs.getString("department_name"),
            date(rs, "valid_from"), date(rs, "valid_to"), rs.getObject("current_flag") != null,
            rs.getTimestamp("system_from").toLocalDateTime(),
            rs.getTimestamp("system_to") == null ? null : rs.getTimestamp("system_to").toLocalDateTime(),
            rs.getObject("source_report_id", Long.class), rs.getString("change_kind"), rs.getString("operator_name"));
    private static final RowMapper<Transfer> TRANSFER = (rs, n) -> new Transfer(
            rs.getLong("id"), rs.getLong("employee_id"), rs.getLong("source_department_id"), rs.getLong("target_department_id"),
            date(rs, "effective_date"), rs.getString("reason"), rs.getString("status"), rs.getString("reviewer"),
            rs.getTimestamp("created_at").toLocalDateTime(), rs.getTimestamp("reviewed_at") == null ? null : rs.getTimestamp("reviewed_at").toLocalDateTime());
    private static final RowMapper<Revision> REVISION = (rs, n) -> new Revision(
            rs.getLong("id"), rs.getLong("transfer_request_id"), rs.getLong("employee_id"), rs.getLong("old_employment_id"),
            rs.getLong("new_employment_id"), date(rs, "previous_valid_to"), date(rs, "closed_valid_to"),
            rs.getString("operator_name"), rs.getString("reason"), rs.getTimestamp("recorded_at").toLocalDateTime());
    private static final RowMapper<Evidence> EVIDENCE = (rs, n) -> new Evidence(
            rs.getLong("id"), rs.getLong("transfer_request_id"), rs.getString("title"), rs.getString("content"),
            rs.getTimestamp("recorded_at").toLocalDateTime());
    private static LocalDate date(ResultSet rs, String column) throws SQLException {
        var value = rs.getDate(column);
        return value == null ? null : value.toLocalDate();
    }
}
