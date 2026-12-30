package cn.example.personnel;

import java.net.URI;
import java.util.List;
import java.time.LocalDate;
import java.time.LocalDateTime;
import org.springframework.format.annotation.DateTimeFormat;

import static cn.example.personnel.ApiModels.*;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;
import org.springframework.security.core.Authentication;
import org.springframework.transaction.annotation.Transactional;
import cn.example.personnel.security.MutationAudit;

@RestController
@RequestMapping("/api")
public class WorkflowController {
    private final WorkflowService service;
    private final MutationAudit audit;
    public WorkflowController(WorkflowService service, MutationAudit audit) { this.service = service; this.audit = audit; }

    @PostMapping("/departments")
    @Transactional
    public ResponseEntity<Department> createDepartment(@RequestBody CreateDepartment request) {
        var created = service.createDepartment(request);
        audit.record("CREATE_DEPARTMENT", "DEPARTMENT", created.id());
        return ResponseEntity.created(URI.create("/api/departments/" + created.id())).body(created);
    }
    @GetMapping("/departments")
    public List<Department> departments() { return service.departments(); }

    @PostMapping("/employees")
    @Transactional
    public ResponseEntity<Employee> createEmployee(@RequestBody CreateEmployee request) {
        var created = service.createEmployee(request);
        audit.record("CREATE_EMPLOYEE", "EMPLOYEE", created.id());
        return ResponseEntity.created(URI.create("/api/employees/" + created.id())).body(created);
    }
    @GetMapping("/employees/{id}")
    public Employee employee(@PathVariable long id) { return service.employee(id); }
    @GetMapping("/employees")
    public List<java.util.Map<String,Object>> employees(@RequestParam(defaultValue="100") int limit,
            @RequestParam(required=false) Long beforeId) { return service.listEmployees(limit,beforeId); }
    @GetMapping("/employees/search")
    public PersonSearch search(@RequestParam String name,
            @RequestParam(required = false) @DateTimeFormat(iso = DateTimeFormat.ISO.DATE) LocalDate birthDate) {
        return service.searchEmployees(name, birthDate);
    }
    @GetMapping("/employees/{id}/employment-at")
    public List<Employment> employmentAt(@PathVariable long id,
            @RequestParam @DateTimeFormat(iso = DateTimeFormat.ISO.DATE) LocalDate date) {
        return service.employmentAt(id, date);
    }
    @GetMapping("/employees/{id}/employment-history")
    public List<Employment> history(@PathVariable long id) { return service.employmentHistory(id); }
    @GetMapping("/employees/{id}/archive-revisions")
    public List<Revision> revisions(@PathVariable long id) { return service.revisions(id); }
    @GetMapping("/employees/{id}/change-reports")
    public List<ChangeReport> changeReports(@PathVariable long id) { return service.changeReports(id); }
    @GetMapping("/employees/{id}/change-reviews")
    public List<ChangeReview> changeReviews(@PathVariable long id) { return service.changeReviews(id); }
    @GetMapping("/employees/{id}/change-evidence-withdrawals")
    public List<EvidenceWithdrawal> evidenceWithdrawals(@PathVariable long id) { return service.evidenceWithdrawals(id); }
    @GetMapping("/employees/{id}/change-review-reopens")
    public List<ReviewReopen> reviewReopens(@PathVariable long id) { return service.reviewReopens(id); }
    @GetMapping("/employees/{id}/applied-corrections")
    public List<AppliedCorrection> appliedCorrections(@PathVariable long id) { return service.appliedCorrections(id); }
    @GetMapping("/employees/{id}/change-reports/{reportId}/renewal-context")
    public java.util.Map<String,Object> correctionRenewalContext(@PathVariable long id,@PathVariable long reportId) { return service.correctionRenewalContext(id,reportId); }
    @PostMapping("/employees/{id}/change-reports/{reportId}/renew")
    @Transactional
    public ResponseEntity<ChangeReport> renewAppliedCorrection(@PathVariable long id,@PathVariable long reportId,@RequestBody RenewAppliedCorrection request,Authentication principal) {
        var created=service.renewAppliedCorrection(id,reportId,request,principal.getName());
        audit.record("RENEW_APPLIED_CORRECTION","CHANGE_REPORT",reportId+":"+created.id());
        return ResponseEntity.status(201).body(created);
    }
    @PostMapping("/employees/{id}/change-reports/{reportId}/correction")
    @Transactional
    public ResponseEntity<ChangeReport> correctAppliedChange(@PathVariable long id, @PathVariable long reportId,
            @RequestBody CorrectAppliedChange request, Authentication principal) {
        var result = service.correctAppliedChange(id,reportId,request,principal.getName());
        audit.record("REQUEST_APPLIED_CORRECTION","CHANGE_REPORT",reportId+":"+result.id());
        return ResponseEntity.status(201).body(result);
    }
    @PostMapping("/employees/{id}/change-reports/{reportId}/reopen")
    @Transactional
    public ReviewReopen reopenChangeReview(@PathVariable long id, @PathVariable long reportId,
            @RequestBody ReopenChangeReview request, Authentication principal) {
        var result = service.reopenChangeReview(id, reportId, request, principal.getName());
        audit.record("REOPEN_CHANGE_REVIEW", "CHANGE_REPORT", reportId);
        return result;
    }
    @PostMapping("/employees/{id}/change-reports/{reportId}/evidence/{evidenceId}/withdraw")
    @Transactional
    public EvidenceWithdrawal withdrawChangeEvidence(@PathVariable long id, @PathVariable long reportId,
            @PathVariable long evidenceId, @RequestBody WithdrawChangeEvidence request, Authentication principal) {
        var result = service.withdrawChangeEvidence(id, reportId, evidenceId, request, principal.getName());
        audit.record("WITHDRAW_CHANGE_EVIDENCE", "CHANGE_REPORT_EVIDENCE", reportId + ":" + evidenceId);
        return result;
    }
    @GetMapping("/employees/{id}/change-followups")
    public List<ChangeFollowup> changeFollowups(@PathVariable long id) { return service.changeFollowups(id); }
    @GetMapping("/employees/{id}/change-reports/{reportId}/conflicts")
    public ChangeConflictReport changeConflicts(@PathVariable long id, @PathVariable long reportId) {
        return service.changeConflicts(id, reportId);
    }
    @GetMapping("/employees/{id}/change-conflicts")
    public List<ChangeConflictReport> pendingChangeConflicts(@PathVariable long id) {
        return service.pendingChangeConflicts(id);
    }
    @GetMapping("/employees/{id}/fact-versions")
    public List<FactVersion> factVersions(@PathVariable long id) { return service.factVersions(id); }
    @GetMapping("/employees/{id}/fact-versions/at")
    public List<FactVersion> factVersionsAt(@PathVariable long id,
            @RequestParam @DateTimeFormat(iso = DateTimeFormat.ISO.DATE_TIME) LocalDateTime systemTime) {
        return service.factVersionsAt(id, systemTime);
    }
    @PostMapping("/employees/{id}/change-reports/{reportId}/apply")
    @Transactional
    public ResponseEntity<AppliedChange> applyChangeReport(@PathVariable long id, @PathVariable long reportId, Authentication principal) {
        var applied = service.applyChangeReport(id, reportId, principal.getName());
        audit.record("APPLY_CHANGE_REPORT", "EMPLOYMENT_FACT", reportId + ":" + applied.employmentId() + ":" + applied.field());
        return ResponseEntity.status(201).body(applied);
    }
    @PostMapping("/employees/{id}/change-reports/{reportId}/followup")
    @Transactional
    public ResponseEntity<ChangeReport> createChangeFollowup(@PathVariable long id, @PathVariable long reportId, @RequestBody CreateChangeFollowup request, Authentication principal) {
        var created = service.createChangeFollowup(id, reportId, request, principal.getName());
        audit.record("CREATE_CHANGE_FOLLOWUP", "CHANGE_REPORT", reportId + ":" + created.id());
        return ResponseEntity.status(201).body(created);
    }
    @PostMapping("/employees/{id}/change-reports/{reportId}/evidence")
    @Transactional
    public ChangeReport addChangeEvidence(@PathVariable long id, @PathVariable long reportId, @RequestBody AddChangeEvidence request) {
        var updated = service.addChangeEvidence(id, reportId, request);
        for (Long evidenceId : new java.util.LinkedHashSet<>(request.evidenceIds()))
            audit.record("ADD_CHANGE_REPORT_EVIDENCE", "CHANGE_REPORT_EVIDENCE", reportId + ":" + evidenceId);
        return updated;
    }
    @PostMapping("/employees/{id}/change-reports/{reportId}/review")
    @Transactional
    public ResponseEntity<ChangeReview> reviewChangeReport(@PathVariable long id, @PathVariable long reportId, @RequestBody CreateChangeReview request, Authentication principal) {
        var created = service.reviewChangeReport(id, reportId, request, principal.getName());
        audit.record("REVIEW_CHANGE_REPORT", "CHANGE_REPORT", reportId);
        return ResponseEntity.status(201).body(created);
    }
    @PostMapping("/employees/{id}/change-reports")
    @Transactional
    public ResponseEntity<ChangeReport> submitChangeReport(@PathVariable long id, @RequestBody CreateChangeReport request, Authentication principal) {
        var created = service.submitChangeReport(id, request, principal.getName());
        audit.record("SUBMIT_CHANGE_REPORT", "CHANGE_REPORT", created.id());
        return ResponseEntity.status(201).body(created);
    }
    @GetMapping("/employees/{id}/employment-evidence")
    public List<EmploymentEvidence> employmentEvidence(@PathVariable long id) { return service.employmentEvidence(id); }
    @GetMapping("/employees/{id}/employment-evidence/search")
    public List<EvidenceHit> searchEvidence(@PathVariable long id,
            @RequestParam(name = "q", defaultValue = "") String query,
            @RequestParam(defaultValue = "5") int limit) {
        return service.searchEvidence(id, query, limit);
    }
    @PostMapping("/employees/{id}/employment-evidence")
    @Transactional
    public ResponseEntity<EmploymentEvidence> addEmploymentEvidence(@PathVariable long id, @RequestBody CreateEmploymentEvidence request) {
        var created = service.addEmploymentEvidence(id, request);
        audit.record("ADD_EMPLOYMENT_EVIDENCE", "EMPLOYMENT_EVIDENCE", created.id());
        return ResponseEntity.status(201).body(created);
    }

    @PostMapping("/transfer-requests")
    @Transactional
    public ResponseEntity<Transfer> createTransfer(@RequestBody CreateTransfer request) {
        var created = service.createTransfer(request);
        audit.record("CREATE_TRANSFER", "TRANSFER", created.id());
        return ResponseEntity.created(URI.create("/api/transfer-requests/" + created.id())).body(created);
    }
    @GetMapping("/transfer-requests/{id}")
    public Transfer transfer(@PathVariable long id) { return service.transfer(id); }
    @GetMapping("/transfer-requests")
    public List<java.util.Map<String,Object>> transfers(Authentication principal,
            @RequestParam(defaultValue="100") int limit, @RequestParam(required=false) Long beforeId,
            @RequestParam(required=false) String status) {
        return service.listTransfers(principal.getName(),limit,beforeId,status);
    }
    @PostMapping("/transfer-requests/{id}/evidence")
    @Transactional
    public ResponseEntity<Evidence> addEvidence(@PathVariable long id, @RequestBody CreateEvidence request) {
        var created = service.addEvidence(id, request);
        audit.record("ADD_TRANSFER_EVIDENCE", "EVIDENCE", created.id());
        return ResponseEntity.created(URI.create("/api/evidence/" + created.id())).body(created);
    }
    @GetMapping("/transfer-requests/{id}/evidence")
    public List<Evidence> evidence(@PathVariable long id) { return service.evidenceForTransfer(id); }
    @GetMapping("/evidence/{id}")
    public Evidence evidenceById(@PathVariable long id) { return service.evidence(id); }
    @PostMapping("/transfer-requests/{id}/approve")
    @Transactional
    public Transfer approve(@PathVariable long id, Authentication principal) {
        var result = service.approve(id, new ReviewTransfer(principal.getName()));
        audit.record("APPROVE_TRANSFER", "TRANSFER", id);
        return result;
    }
    @PostMapping("/transfer-requests/{id}/reject")
    @Transactional
    public Transfer reject(@PathVariable long id, Authentication principal) {
        var result = service.reject(id, new ReviewTransfer(principal.getName()));
        audit.record("REJECT_TRANSFER", "TRANSFER", id);
        return result;
    }
}
