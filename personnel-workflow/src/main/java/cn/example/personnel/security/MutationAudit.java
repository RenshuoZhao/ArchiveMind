package cn.example.personnel.security;

import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.dao.DataAccessException;
import org.springframework.http.HttpStatus;
import org.springframework.security.core.context.SecurityContextHolder;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;
import cn.example.personnel.BusinessException;

/** Successful mutations; caller must already have an active transaction. */
@Component
public class MutationAudit {
    private final JdbcTemplate db;
    public MutationAudit(JdbcTemplate db) { this.db = db; }
    @Transactional(propagation = Propagation.MANDATORY)
    public void record(String action, String targetType, Object targetId) {
        var auth = SecurityContextHolder.getContext().getAuthentication();
        if (auth == null || !auth.isAuthenticated()) throw new IllegalStateException("Authenticated actor required");
        try {
            db.update("INSERT INTO write_audit(actor,action,target_type,target_id) VALUES (?,?,?,?)",
                      auth.getName(), action, targetType, String.valueOf(targetId));
        } catch (DataAccessException ex) {
            throw new BusinessException(HttpStatus.SERVICE_UNAVAILABLE, "AUDIT_UNAVAILABLE", "审计服务暂不可用，操作未完成。") ;
        }
    }
}
