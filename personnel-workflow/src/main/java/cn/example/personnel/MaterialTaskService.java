package cn.example.personnel;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.time.LocalDate;
import java.time.ZoneId;
import java.util.*;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import cn.example.personnel.security.MutationAudit;

/** Durable, owner-scoped text-material workflow. No model result can approve a transfer. */
@Service
public class MaterialTaskService {
    public record Upload(String requestKey, String title, String content) {}
    public record Draft(Long employeeId, Long sourceDepartmentId, Long targetDepartmentId,
                        LocalDate effectiveDate, String reason, Map<String,String> quotes) {}
    public record DraftUpdate(long version, Draft draft) {}
    public record Version(long version) {}
    public record Submit(long version, String requestKey, boolean confirmed) {}
    private final JdbcTemplate db;
    private final WorkflowService workflow;
    private final MutationAudit audit;
    private final ObjectMapper json;
    public MaterialTaskService(JdbcTemplate db, WorkflowService workflow, MutationAudit audit, ObjectMapper json) {
        this.db=db; this.workflow=workflow; this.audit=audit; this.json=json;
    }
    private static BusinessException error(HttpStatus status, String code, String message) {
        return new BusinessException(status, code, message);
    }
    private static String text(String value, int max) {
        if (value == null || value.isBlank() || value.length()>max)
            throw error(HttpStatus.BAD_REQUEST,"INVALID_FIELD","材料或字段为空、超长。");
        return value;
    }
    private static String key(String value) {
        if (value == null || !value.matches("[A-Za-z0-9_-]{8,64}"))
            throw error(HttpStatus.BAD_REQUEST,"INVALID_KEY","请求键须为8至64位字母、数字、下划线或连字符。");
        return value;
    }
    private String encode(Object value) {
        try { return json.writeValueAsString(value); }
        catch (Exception ex) { throw new IllegalStateException("Cannot encode task", ex); }
    }
    private static String digest(String value) {
        try { return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(value.getBytes(StandardCharsets.UTF_8))); }
        catch (Exception ex) { throw new IllegalStateException(ex); }
    }
    @Transactional
    public Map<String,Object> create(String owner, Upload input) {
        String requestKey=key(input.requestKey()), title=text(input.title(),200), content=text(input.content(),10000);
        return create(owner, requestKey, title, content);
    }
    /** Extract first, then store: the database only ever holds the canonical text, never raw bytes. */
    @Transactional
    public Map<String,Object> createFromDocument(String owner, String requestKey, String title, String filename, byte[] bytes) {
        String validKey=key(requestKey), validTitle=text(title,200);
        return create(owner, validKey, validTitle, DocumentText.parse(filename, bytes).text());
    }
    private Map<String,Object> create(String owner, String requestKey, String title, String content) {
        String hash=digest(encode(List.of(title,content)));
        // Lock the account to serialize same-owner create retries, including initially absent request keys.
        db.queryForList("SELECT username FROM app_user WHERE username=? FOR UPDATE", owner);
        var previous=db.queryForList("SELECT id,request_digest FROM material_task WHERE owner=? AND request_key=?", owner,requestKey);
        if (!previous.isEmpty()) {
            if (!hash.equals(previous.getFirst().get("request_digest")))
                throw error(HttpStatus.CONFLICT,"KEY_REUSED","同一请求键不能用于不同材料。");
            return get(owner,(String)previous.getFirst().get("id"));
        }
        String id=UUID.randomUUID().toString();
        db.update("INSERT INTO material_task(id,owner,request_key,request_digest,title,content,content_sha256) VALUES (?,?,?,?,?,?,?)",
                  id,owner,requestKey,hash,title,content,digest(content));
        audit.record("CREATE_MATERIAL_TASK","MATERIAL_TASK",id);
        return get(owner,id);
    }
    public List<Map<String,Object>> list(String owner) {
        return db.queryForList("SELECT id,title,state,version,transfer_id,created_at,updated_at FROM material_task WHERE owner=? ORDER BY created_at DESC LIMIT 100",owner);
    }
    public Map<String,Object> get(String owner,String id) { return row(owner,id,false); }
    @Transactional(readOnly=true,isolation=org.springframework.transaction.annotation.Isolation.REPEATABLE_READ)
    public Map<String,Object> report(String owner,String id){
        var task=row(owner,id,false);
        if(task.get("draft_json")==null)return Map.of("taskVersion",task.get("version"),"readiness","NEEDS_DRAFT",
            "findings",List.of("请先提取字段或填写草案。"),"nextActions",List.of("填写或提取草案","确认身份与原部门"),"references",List.of());
        Draft d=readDraft(task);List<String> findings=new ArrayList<>();
        ApiModels.Employee employee=null;
        try{findings.addAll(check(d));if(d.employeeId()!=null&&d.employeeId()>0)employee=workflow.employee(d.employeeId());}
        catch(BusinessException ex){findings.add(ex.getMessage());}
        var references=new ArrayList<Map<String,Object>>();
        for(var key:List.of("employeeId","sourceDepartmentId","targetDepartmentId","effectiveDate","reason")){
            String quote=d.quotes()==null?null:d.quotes().get(key);
            references.add(Map.of("field",key,"hasOriginalQuote",quote!=null&&!quote.isBlank()&&((String)task.get("content")).contains(quote),"quote",quote==null?"":quote));
        }
        List<Long> pending=d.employeeId()==null?List.of():db.queryForList("SELECT id FROM transfer_request WHERE employee_id=? AND status='PENDING' ORDER BY id LIMIT 20",Long.class,d.employeeId());
        if(!pending.isEmpty()&&task.get("transfer_id")==null)findings.add("存在待审批申请，请先处理，避免重复办理。");
        var result=new LinkedHashMap<String,Object>();result.put("taskVersion",task.get("version"));result.put("materialHash",task.get("content_sha256"));
        result.put("readiness",task.get("transfer_id")!=null?"SUBMITTED":findings.isEmpty()?"REVIEWABLE":"NEEDS_ATTENTION");
        result.put("employee",employee);result.put("findings",findings);result.put("pendingTransferIds",pending);result.put("references",references);
        result.put("nextActions",task.get("transfer_id")!=null?List.of("查看关联申请审批结果"):findings.isEmpty()?List.of("逐项核对原文与引用","保存并核验草案","人工确认后提交待审批申请"):List.of("处理报告中列出的缺项或冲突","修改草案后重新核验"));
        result.put("limitations","规则与业务记录交叉核验，不代表材料真实或制度合规结论；提交仍会重新校验并要求人工确认。");return result;
    }
    private Map<String,Object> row(String owner,String id,boolean lock) {
        var rows=db.queryForList("SELECT * FROM material_task WHERE id=? AND owner=?"+(lock?" FOR UPDATE":""),id,owner);
        if (rows.isEmpty()) throw error(HttpStatus.NOT_FOUND,"TASK_NOT_FOUND","任务不存在或不属于当前账户。");
        var result=rows.getFirst();
        result.remove("request_digest"); result.remove("request_key");
        return result;
    }
    private void version(Map<String,Object> task,long version) {
        if (((Number)task.get("version")).longValue()!=version)
            throw error(HttpStatus.CONFLICT,"STALE_TASK","任务版本已变化，请刷新后操作。");
    }
    private void editable(Map<String,Object> task) {
        if (task.get("transfer_id")!=null) throw error(HttpStatus.CONFLICT,"TASK_SUBMITTED","已提交材料不能覆盖或重新提交。");
    }
    @Transactional
    public Map<String,Object> draft(String owner,String id,DraftUpdate input) {
        var task=row(owner,id,true); version(task,input.version()); editable(task);
        Draft draft=input.draft();
        if (draft==null || draft.quotes()==null || draft.quotes().size()>6)
            throw error(HttpStatus.BAD_REQUEST,"INVALID_DRAFT","草案或原句引用格式无效。");
        String original=(String)task.get("content");
        for (var entry:draft.quotes().entrySet()) {
            if (!Set.of("employeeId","sourceDepartmentId","targetDepartmentId","effectiveDate","reason").contains(entry.getKey())
                    || entry.getValue()==null || entry.getValue().isBlank() || !original.contains(entry.getValue()))
                throw error(HttpStatus.BAD_REQUEST,"INVALID_QUOTE","引用必须是本材料中逐字存在的非空原句。");
        }
        if (encode(draft).length()>20000) throw error(HttpStatus.BAD_REQUEST,"INVALID_DRAFT","草案过长。");
        db.update("UPDATE material_task SET draft_json=?,state='DRAFT',validation_json=NULL,employment_snapshot=NULL,version=version+1 WHERE id=?",encode(draft),id);
        audit.record("SAVE_MATERIAL_DRAFT","MATERIAL_TASK",id);
        return get(owner,id);
    }
    private Draft readDraft(Map<String,Object> task) {
        try { return json.readValue((String)task.get("draft_json"),Draft.class); }
        catch (Exception ex) { throw error(HttpStatus.CONFLICT,"DRAFT_REQUIRED","请先提取或保存草案。"); }
    }
    private List<String> check(Draft d) {
        List<String> errors=new ArrayList<>();
        if (d.employeeId()==null || d.employeeId()<=0 || d.sourceDepartmentId()==null || d.sourceDepartmentId()<=0
                || d.targetDepartmentId()==null || d.targetDepartmentId()<=0) errors.add("请人工确认员工、原部门和目标部门编号");
        if (d.reason()==null || d.reason().isBlank() || d.reason().length()>500) errors.add("请补充500字以内的办理原因");
        if (d.effectiveDate()==null || d.effectiveDate().isAfter(LocalDate.now(ZoneId.of("Asia/Shanghai")))) errors.add("生效日期缺失或为暂不支持的未来日期");
        if (!errors.isEmpty()) return errors;
        var employee=workflow.employee(d.employeeId());
        if (employee.departmentId()!=d.sourceDepartmentId()) errors.add("材料原部门与档案当前部门不一致，请核查原部门而非目标部门");
        if (d.sourceDepartmentId().equals(d.targetDepartmentId())) errors.add("原部门与目标部门相同");
        if (workflow.departments().stream().noneMatch(x->x.id()==d.targetDepartmentId())) errors.add("目标部门不存在");
        var active=workflow.employmentHistory(d.employeeId()).stream().filter(ApiModels.Employment::current).toList();
        if (active.size()!=1 || active.getFirst().departmentId()!=employee.departmentId()) errors.add("当前任职档案不一致");
        else if (!d.effectiveDate().isAfter(active.getFirst().validFrom())) errors.add("生效日期必须晚于当前任职开始日");
        return errors;
    }
    @Transactional
    public Map<String,Object> verify(String owner,String id,long expected) {
        var task=row(owner,id,true); version(task,expected); editable(task);
        Draft d=readDraft(task); var errors=check(d);
        Long snapshot=null;
        if (errors.isEmpty()) snapshot=workflow.employmentHistory(d.employeeId()).stream().filter(ApiModels.Employment::current).findFirst().orElseThrow().id();
        db.update("UPDATE material_task SET state=?,validation_json=?,employment_snapshot=?,version=version+1 WHERE id=?",
                errors.isEmpty()?"READY":"BLOCKED",encode(errors),snapshot,id);
        audit.record("VERIFY_MATERIAL_TASK","MATERIAL_TASK",id);
        return get(owner,id);
    }
    @Transactional
    public Map<String,Object> submit(String owner,String id,Submit input) {
        String requestKey=key(input.requestKey());
        var task=row(owner,id,true);
        if (!input.confirmed()) throw error(HttpStatus.BAD_REQUEST,"CONFIRM_REQUIRED","必须由业务人员明确确认草案。");
        if (task.get("transfer_id")!=null) {
            if (!requestKey.equals(task.get("submit_key")) || input.version()!=((Number)task.get("submit_version")).longValue())
                throw error(HttpStatus.CONFLICT,"KEY_REUSED","已提交任务仅允许用原请求键和原版本查询提交结果。");
            return task; // Handles committed transaction followed by lost HTTP response.
        }
        version(task,input.version());
        if (!"READY".equals(task.get("state"))) throw error(HttpStatus.CONFLICT,"VERIFY_REQUIRED","草案须先通过核验。");
        Draft d=readDraft(task);
        db.queryForList("SELECT id FROM employee WHERE id=? FOR UPDATE",d.employeeId());
        var current=db.queryForList("SELECT id FROM employment_record WHERE employee_id=? AND current_flag=1 FOR UPDATE",d.employeeId());
        if (current.size()!=1 || !Objects.equals(((Number)current.getFirst().get("id")).longValue(),((Number)task.get("employment_snapshot")).longValue()))
            throw error(HttpStatus.CONFLICT,"STALE_ARCHIVE","档案已变化，请重新核验并确认。");
        var errors=check(d);
        if (!errors.isEmpty()) throw error(HttpStatus.CONFLICT,"STALE_ARCHIVE",String.join("；",errors));
        var pending=db.queryForList("SELECT id FROM transfer_request WHERE employee_id=? AND status='PENDING'",d.employeeId());
        if (!pending.isEmpty()) throw error(HttpStatus.CONFLICT,"PENDING_TRANSFER_EXISTS","该员工已有待审批申请，请先处理或人工核查。");
        var transfer=workflow.createTransfer(new ApiModels.CreateTransfer(d.employeeId(),d.targetDepartmentId(),d.effectiveDate(),d.reason()));
        workflow.addEvidence(transfer.id(),new ApiModels.CreateEvidence((String)task.get("title"),(String)task.get("content")));
        db.update("UPDATE material_task SET state='SUBMITTED',transfer_id=?,submit_key=?,submit_version=?,version=version+1 WHERE id=?",transfer.id(),requestKey,input.version(),id);
        audit.record("SUBMIT_MATERIAL_TASK","MATERIAL_TASK",id);
        audit.record("CREATE_TRANSFER","TRANSFER",transfer.id());
        return get(owner,id);
    }
}
