package cn.example.personnel.security;

import java.time.LocalDateTime;
import java.util.List;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import cn.example.personnel.BusinessException;

/** Admin-only access-decision records; no query terms, results or secrets. */
@RestController
public class AccessAuditController {
    private final JdbcTemplate db;
    public AccessAuditController(JdbcTemplate db) { this.db = db; }
    public record AuditEntry(long id, String actor, String action, Long targetEmployeeId,
                             String decision, LocalDateTime recordedAt) {}
    public record MutationEntry(long id, String actor, String action, String targetType,
                                String targetId, LocalDateTime recordedAt) {}

    @GetMapping("/api/access-audit")
    public List<AuditEntry> list(@RequestParam(defaultValue="100") int limit,
                                 @RequestParam(required=false) Long beforeId) {
        if (limit < 1 || limit > 200 || (beforeId != null && beforeId <= 0))
            throw new BusinessException(HttpStatus.BAD_REQUEST, "INVALID_PAGE", "分页参数不正确。");
        long cursor = beforeId == null ? Long.MAX_VALUE : beforeId;
        return db.query("SELECT id,actor,action,target_employee_id,decision,recorded_at FROM access_audit WHERE id<? ORDER BY id DESC LIMIT ?",
            (rs,n) -> new AuditEntry(rs.getLong("id"),rs.getString("actor"),rs.getString("action"),
                    rs.getObject("target_employee_id",Long.class),rs.getString("decision"),rs.getTimestamp("recorded_at").toLocalDateTime()), cursor, limit);
    }

    @GetMapping("/api/write-audit")
    public List<MutationEntry> listWrites(@RequestParam(defaultValue="100") int limit,
                                          @RequestParam(required=false) Long beforeId) {
        if (limit < 1 || limit > 200 || (beforeId != null && beforeId <= 0))
            throw new BusinessException(HttpStatus.BAD_REQUEST, "INVALID_PAGE", "分页参数不正确。");
        long cursor = beforeId == null ? Long.MAX_VALUE : beforeId;
        return db.query("SELECT id,actor,action,target_type,target_id,recorded_at FROM write_audit WHERE id<? ORDER BY id DESC LIMIT ?",
            (rs,n) -> new MutationEntry(rs.getLong("id"),rs.getString("actor"),rs.getString("action"),
                    rs.getString("target_type"),rs.getString("target_id"),rs.getTimestamp("recorded_at").toLocalDateTime()), cursor, limit);
    }
}
