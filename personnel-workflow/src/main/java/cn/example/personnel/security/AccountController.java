package cn.example.personnel.security;

import java.nio.charset.StandardCharsets;
import java.util.List;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.bind.annotation.*;
import cn.example.personnel.BusinessException;
import cn.example.personnel.access.AccessPolicy.Role;

/** Administrative account and reviewer-scope management; HTTP access is admin-only. */
@RestController
@RequestMapping("/api/users")
public class AccountController {
    private final JdbcTemplate db;
    private final PasswordEncoder encoder;
    private final MutationAudit audit;
    public AccountController(JdbcTemplate db, PasswordEncoder encoder, MutationAudit audit) { this.db = db; this.encoder = encoder; this.audit = audit; }
    public record CreateAccount(String username, String password, String role, Long employeeId) {}
    public record Account(String username, String role, Long employeeId, boolean enabled) {}
    public record AssignScope(Long employeeId) {}
    public record SetStatus(Boolean enabled) {}
    public record ResetPassword(String password) {}

    @GetMapping
    public List<Account> list() {
        return db.query("SELECT username,role,employee_id,enabled FROM app_user ORDER BY username LIMIT 500",
                (rs, n) -> new Account(rs.getString("username"),rs.getString("role"),rs.getObject("employee_id",Long.class),rs.getBoolean("enabled")));
    }

    @PostMapping
    @Transactional
    public ResponseEntity<Account> create(@RequestBody CreateAccount request) {
        String username = request.username();
        if (username == null || !username.matches("[a-zA-Z0-9._-]{3,64}")) throw bad("INVALID_USERNAME", "用户名格式不正确。");
        String password = request.password();
        if (password == null || password.length() < 12 || password.getBytes(StandardCharsets.UTF_8).length > 72)
            throw bad("INVALID_PASSWORD", "密码至少 12 个字符且不超过 72 个 UTF-8 字节。");
        Role role;
        try { role = Role.valueOf(request.role()); }
        catch (IllegalArgumentException | NullPointerException ex) { throw bad("INVALID_ROLE", "角色不正确。"); }
        Long employeeId = request.employeeId();
        if (role == Role.EMPLOYEE && employeeId == null) throw bad("EMPLOYEE_REQUIRED", "员工账户必须绑定员工编号。");
        if (employeeId != null && (employeeId <= 0 || db.queryForObject("SELECT COUNT(*) FROM employee WHERE id=?", Long.class, employeeId) != 1L))
            throw bad("EMPLOYEE_NOT_FOUND", "关联员工不存在。");
        db.update("INSERT INTO app_user(username,password_hash,role,employee_id,enabled) VALUES (?,?,?,?,1)",
                username, encoder.encode(password), role.name(), employeeId);
        audit.record("CREATE_ACCOUNT", "ACCOUNT", username);
        return ResponseEntity.status(HttpStatus.CREATED).body(new Account(username, role.name(), employeeId, true));
    }

    @PostMapping("/{username}/reviewer-scope")
    @Transactional
    public ResponseEntity<Void> assign(@PathVariable String username, @RequestBody AssignScope request) {
        if (!username.matches("[a-zA-Z0-9._-]{3,64}")) throw bad("INVALID_USERNAME", "用户名格式不正确。");
        Long id = request.employeeId();
        if (id == null || id <= 0 || db.queryForObject("SELECT COUNT(*) FROM employee WHERE id=?", Long.class, id) != 1L)
            throw bad("EMPLOYEE_NOT_FOUND", "关联员工不存在。");
        var roles = db.queryForList("SELECT role FROM app_user WHERE username=? AND enabled=1", String.class, username);
        if (roles.size() != 1 || !roles.getFirst().equals("REVIEWER")) throw bad("REVIEWER_NOT_FOUND", "审批人不存在或不可用。");
        db.update("INSERT INTO reviewer_scope(username,employee_id) VALUES (?,?)", username, id);
        audit.record("GRANT_REVIEW_SCOPE", "REVIEW_SCOPE", username + ":" + id);
        return ResponseEntity.noContent().build();
    }

    @DeleteMapping("/{username}/reviewer-scope/{employeeId}")
    @Transactional
    public ResponseEntity<Void> revoke(@PathVariable String username, @PathVariable long employeeId) {
        if (!username.matches("[a-zA-Z0-9._-]{3,64}") || employeeId <= 0) throw bad("INVALID_SCOPE", "审批范围不正确。");
        int changed = db.update("DELETE FROM reviewer_scope WHERE username=? AND employee_id=?", username, employeeId);
        if (changed > 0) audit.record("REVOKE_REVIEW_SCOPE", "REVIEW_SCOPE", username + ":" + employeeId);
        return ResponseEntity.noContent().build();
    }

    @PutMapping("/{username}/status")
    @Transactional
    public ResponseEntity<Void> status(@PathVariable String username, @RequestBody SetStatus request) {
        if (request.enabled() == null) throw bad("INVALID_STATUS", "必须指定账户状态。");
        requireNonAdmin(username);
        int changed = db.update("UPDATE app_user SET auth_version=auth_version+1, enabled=? WHERE username=? AND role<>'ADMIN' AND enabled<>?",
                request.enabled(), username, request.enabled());
        if (changed > 0) audit.record(request.enabled() ? "ENABLE_ACCOUNT" : "DISABLE_ACCOUNT", "ACCOUNT", username);
        return ResponseEntity.noContent().build();
    }

    @PostMapping("/{username}/password")
    @Transactional
    public ResponseEntity<Void> resetPassword(@PathVariable String username, @RequestBody ResetPassword request) {
        requireNonAdmin(username);
        String password = request.password();
        if (password == null || password.length() < 12 || password.getBytes(StandardCharsets.UTF_8).length > 72)
            throw bad("INVALID_PASSWORD", "密码至少 12 个字符且不超过 72 个 UTF-8 字节。");
        db.update("UPDATE app_user SET password_hash=?, auth_version=auth_version+1 WHERE username=? AND role<>'ADMIN'",
                encoder.encode(password), username);
        audit.record("RESET_PASSWORD", "ACCOUNT", username);
        return ResponseEntity.noContent().build();
    }

    private void requireNonAdmin(String username) {
        if (!username.matches("[a-zA-Z0-9._-]{3,64}")) throw bad("INVALID_USERNAME", "用户名格式不正确。");
        var roles = db.queryForList("SELECT role FROM app_user WHERE username=?", String.class, username);
        if (roles.size() != 1 || "ADMIN".equals(roles.getFirst()))
            throw bad("ACCOUNT_UNAVAILABLE", "账户不存在或不允许通过此接口操作管理员账户。");
    }

    private static BusinessException bad(String code, String message) { return new BusinessException(HttpStatus.BAD_REQUEST, code, message); }
}
