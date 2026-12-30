package cn.example.personnel;

import java.time.LocalDate;
import java.time.LocalDateTime;

/** HTTP contract for the first, local-only business milestone. */
public final class ApiModels {
    private ApiModels() {}

    public record CreateDepartment(String name) {}
    public record Department(long id, String name) {}
    public record CreateEmployee(String name, Long departmentId, LocalDate startDate, LocalDate birthDate) {}
    public record Employee(long id, String name, long departmentId, String departmentName) {}
    public record PersonCandidate(long id, String name) {}
    /**
     * `query` echoes what was actually searched (trimmed) and `matchedBy` says which rule
     * matched: employee_id / name / name_ignoring_spaces / none. Without the echo a
     * not_found is indistinguishable from "the caller passed a polluted name", which is
     * exactly how a name query used to turn into a silent "找不到这个人".
     */
    public record PersonSearch(String status, java.util.List<PersonCandidate> data, String message,
                               String query, String matchedBy) {}
    public record Employment(long id, long employeeId, long departmentId, String departmentName,
                             LocalDate validFrom, LocalDate validTo, boolean current,
                             LocalDateTime recordedAt) {}
    public record CreateTransfer(Long employeeId, Long targetDepartmentId, LocalDate effectiveDate, String reason) {}
    public record ReviewTransfer(String reviewer) {}
    public record Transfer(long id, long employeeId, long sourceDepartmentId, long targetDepartmentId,
                           LocalDate effectiveDate, String reason, String status, String reviewer,
                           LocalDateTime createdAt, LocalDateTime reviewedAt) {}
    public record Revision(long id, long transferRequestId, long employeeId,
                           long oldEmploymentId, long newEmploymentId, LocalDate previousValidTo,
                           LocalDate closedValidTo, String operatorName, String reason, LocalDateTime recordedAt) {}
    public record CreateEvidence(String title, String content) {}
    public record CreateEmploymentEvidence(Long employmentId, String title, String content) {}
    public record EmploymentEvidence(long id, long employmentId, String title, String content, LocalDateTime recordedAt) {}
    /** One ranked hit inside an employee's evidence; offsets point back into the stored content. */
    public record EvidenceHit(long evidenceId, long employmentId, String title, String snippet,
                              int start, int end, double score) {}
    public record CreateChangeReport(Long employmentId, Long evidenceId, String changeType, String fieldName,
                                     String previousValue, String reportedValue, String reason, java.util.List<Long> evidenceIds) {}
    public record ChangeReport(long id, long employeeId, long employmentId, Long evidenceId, String changeType,
                               String fieldName, String previousValue, String reportedValue, String reason,
                               String submittedBy, LocalDateTime recordedAt, java.util.List<Long> evidenceIds) {}
    public record CreateChangeReview(String decision, String rationale) {}
    public record AddChangeEvidence(java.util.List<Long> evidenceIds) {}
    public record WithdrawChangeEvidence(String reason) {}
    public record ReopenChangeReview(String reason) {}
    public record CorrectAppliedChange(String reportedValue, String reason, java.util.List<Long> evidenceIds) {}
    public record AppliedCorrection(long parentReportId, long correctiveReportId, long baseVersionId, boolean baseCurrent) {}
    public record RenewAppliedCorrection(String reportedValue, String reason, java.util.List<Long> evidenceIds, Long expectedBaseVersionId) {}
    public record ReviewReopen(long id, long reportId, String reason, String reopenedBy, LocalDateTime reopenedAt) {}
    public record EvidenceWithdrawal(long id, long reportId, long evidenceId, String reason,
                                     String withdrawnBy, LocalDateTime withdrawnAt) {}
    public record CreateChangeFollowup(java.util.List<Long> evidenceIds, String reason) {}
    public record ChangeFollowup(long previousReportId, long followupReportId) {}
    public record ChangeReview(long id, long reportId, String decision, String rationale, String reviewedBy, LocalDateTime reviewedAt) {}
    public record FactVersion(long versionNo, long employmentId, long departmentId, String departmentName,
                              LocalDate validFrom, LocalDate validTo, boolean current,
                              LocalDateTime systemFrom, LocalDateTime systemTo,
                              Long sourceReportId, String changeKind, String operatorName) {}
    public record AppliedChange(long reportId, long employmentId, String field, String previousValue,
                                String newValue, int versionNo, LocalDateTime appliedAt) {}
    /** One deterministic signal. Severity BLOCKING means execution is impossible as claimed. */
    public record ChangeConflict(String code, String severity, String message, String detail) {}
    public record ChangeConflictReport(long reportId, long employmentId, String fieldName, String reportedValue,
                                       String currentValue, int evidenceCount, LocalDateTime checkedAt,
                                       java.util.List<ChangeConflict> signals) {}
    public record Evidence(long id, long transferRequestId, String title, String content, LocalDateTime recordedAt) {}
    public record ErrorResponse(String code, String message) {}
}
