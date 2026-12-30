package cn.example.personnel.security;

import java.util.Map;
import org.springframework.security.core.Authentication;
import org.springframework.security.web.csrf.CsrfToken;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.http.ResponseEntity;
import org.springframework.jdbc.core.JdbcTemplate;

@RestController
public class IdentityController {
    private final JdbcTemplate db;
    public IdentityController(JdbcTemplate db) { this.db = db; }
    @GetMapping("/api/auth/csrf")
    public Map<String, String> csrf(CsrfToken token) {
        return Map.of("token", token.getToken(), "headerName", token.getHeaderName());
    }
    @GetMapping("/api/me")
    public Map<String, String> me(Authentication authentication) {
        String role = db.queryForObject("SELECT role FROM app_user WHERE username=? AND enabled=1", String.class, authentication.getName());
        return Map.of("username", authentication.getName(), "role", role);
    }
    /** A gateway can check the authenticated session and CSRF token without side effects. */
    @PostMapping("/api/auth/verify")
    public ResponseEntity<Void> verify() { return ResponseEntity.noContent().build(); }
}
