package cn.example.personnel.security;

import java.util.List;
import java.util.Set;
import java.util.function.Supplier;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import jakarta.servlet.DispatcherType;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;

import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.http.HttpMethod;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.dao.DataAccessException;
import org.springframework.security.authorization.AuthorizationDecision;
import org.springframework.security.authorization.AuthorizationManager;
import org.springframework.security.config.annotation.web.builders.HttpSecurity;
import org.springframework.security.config.http.SessionCreationPolicy;
import org.springframework.security.core.Authentication;
import org.springframework.security.core.userdetails.User;
import org.springframework.security.core.userdetails.UserDetailsService;
import org.springframework.security.core.userdetails.UsernameNotFoundException;
import org.springframework.security.crypto.bcrypt.BCryptPasswordEncoder;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.security.web.SecurityFilterChain;
import org.springframework.security.web.access.intercept.RequestAuthorizationContext;
import org.springframework.security.web.access.intercept.AuthorizationFilter;
import org.springframework.web.filter.OncePerRequestFilter;

import cn.example.personnel.access.AccessPolicy;
import cn.example.personnel.access.AccessPolicy.Action;
import cn.example.personnel.access.AccessPolicy.Actor;
import cn.example.personnel.access.AccessPolicy.Role;

/** Session authentication and server-side business-scope checks. */
@Configuration
public class SecurityConfig {
    private static final String AUTH_VERSION = SecurityConfig.class.getName() + ".AUTH_VERSION";
    private static final String STALE_SESSION = SecurityConfig.class.getName() + ".STALE_SESSION";
    private static final class AuditUnavailable extends RuntimeException {
        AuditUnavailable(DataAccessException cause) { super(cause); }
    }
    private static Long safeId(String raw) {
        try { long id = Long.parseLong(raw); return id > 0 ? id : null; }
        catch (NumberFormatException ex) { return null; }
    }
    @Bean PasswordEncoder encoder() { return new BCryptPasswordEncoder(); }

    @Bean UserDetailsService users(JdbcTemplate db) {
        return username -> {
            var rows = db.query("SELECT username,password_hash,role,enabled FROM app_user WHERE username=?",
                    (rs, n) -> User.withUsername(rs.getString("username"))
                            .password(rs.getString("password_hash"))
                            .roles(Role.valueOf(rs.getString("role")).name())
                            .disabled(!rs.getBoolean("enabled")).build(), username);
            if (rows.size() != 1) throw new UsernameNotFoundException("Invalid credentials");
            return rows.getFirst();
        };
    }

    @Bean SecurityFilterChain chain(HttpSecurity http, JdbcTemplate db) throws Exception {
        AuthorizationManager<RequestAuthorizationContext> authorization = (Supplier<Authentication> auth, RequestAuthorizationContext ctx) -> {
            var principal = auth.get();
            if (principal == null || !principal.isAuthenticated() || "anonymousUser".equals(principal.getPrincipal())) return new AuthorizationDecision(false);
            var rows = db.query("SELECT role,employee_id,auth_version FROM app_user WHERE username=? AND enabled=1",
                    (rs, n) -> new Object[]{rs.getString("role"), rs.getObject("employee_id", Long.class), rs.getLong("auth_version")}, principal.getName());
            if (rows.size() != 1) { ctx.getRequest().setAttribute(STALE_SESSION, true); return new AuthorizationDecision(false); }
            var session = ctx.getRequest().getSession(false);
            if (session == null || !Long.valueOf((Long) rows.getFirst()[2]).equals(session.getAttribute(AUTH_VERSION))) {
                ctx.getRequest().setAttribute(STALE_SESSION, true);
                return new AuthorizationDecision(false);
            }
            Role role;
            try { role = Role.valueOf((String) rows.getFirst()[0]); } catch (IllegalArgumentException ex) { return new AuthorizationDecision(false); }
            Set<Long> assigned = Set.copyOf(db.queryForList("SELECT employee_id FROM reviewer_scope WHERE username=?", Long.class, principal.getName()));
            Actor actor = new Actor(principal.getName(), role, (Long) rows.getFirst()[1], assigned);
            String path = ctx.getRequest().getServletPath();
            String method = ctx.getRequest().getMethod();
            if (path.equals("/api/system/schema") && method.equals("GET")) return new AuthorizationDecision(role==Role.ADMIN);
            if (path.equals("/api/system/change-report-capability") && method.equals("GET")) return new AuthorizationDecision(role==Role.ADMIN || role==Role.HR);
            if (path.equals("/api/transfer-requests") && method.equals("GET")) {
                boolean all = role == Role.ADMIN || role == Role.HR;
                Set<Long> targets = role == Role.REVIEWER ? assigned
                        : role == Role.EMPLOYEE && actor.employeeId() != null ? Set.of(actor.employeeId()) : Set.of();
                boolean allowed = all || !targets.isEmpty();
                String scopeAction = all ? "LIST_TRANSFERS_ALL" : role == Role.EMPLOYEE ? "LIST_TRANSFERS_SELF" : "LIST_TRANSFERS_ASSIGNED";
                try {
                    if (targets.isEmpty())
                        db.update("INSERT INTO access_audit(actor,action,target_employee_id,decision) VALUES (?,?,NULL,?)",
                                principal.getName(),scopeAction,allowed ? "ALLOW" : "DENY");
                    else for (Long employeeId : targets)
                        db.update("INSERT INTO access_audit(actor,action,target_employee_id,decision) VALUES (?,?,?,'ALLOW')",
                                principal.getName(),scopeAction,employeeId);
                }
                catch (DataAccessException ex) { throw new AuditUnavailable(ex); }
                return new AuthorizationDecision(allowed); // SQL independently applies live account/assignment scope.
            }
            if (path.equals("/api/me") && method.equals("GET")) return new AuthorizationDecision(true);
            if (path.equals("/api/auth/verify") && method.equals("POST")) return new AuthorizationDecision(true);
            if (path.matches("^/api/material-tasks(?:/upload|/[0-9a-f-]{36}(?:/(draft|verify|submit|review-report))?)?$"))
                return new AuthorizationDecision(role == Role.ADMIN || role == Role.HR);
            Action action = null;
            Long target = null;
            Matcher employee = Pattern.compile("^/api/employees/(\\d+)(?:/(employment-history|employment-at|archive-revisions|employment-evidence|change-reports|change-reviews|change-followups|change-conflicts|fact-versions))?$").matcher(path);
            Matcher evidenceSearch = Pattern.compile("^/api/employees/(\\d+)/employment-evidence/search$").matcher(path);
            Matcher withdrawalRead = Pattern.compile("^/api/employees/(\\d+)/change-evidence-withdrawals$").matcher(path);
            Matcher renewalContext = Pattern.compile("^/api/employees/(\\d+)/change-reports/(\\d+)/renewal-context$").matcher(path);
            Matcher correctionRead = Pattern.compile("^/api/employees/(\\d+)/applied-corrections$").matcher(path);
            Matcher correctionWrite = Pattern.compile("^/api/employees/(\\d+)/change-reports/(\\d+)/(?:correction|renew)$").matcher(path);
            Matcher reopenRead = Pattern.compile("^/api/employees/(\\d+)/change-review-reopens$").matcher(path);
            Matcher reopenWrite = Pattern.compile("^/api/employees/(\\d+)/change-reports/(\\d+)/reopen$").matcher(path);
            Matcher withdrawalWrite = Pattern.compile("^/api/employees/(\\d+)/change-reports/(\\d+)/evidence/(\\d+)/withdraw$").matcher(path);
            Matcher factVersionsAt = Pattern.compile("^/api/employees/(\\d+)/fact-versions/at$").matcher(path);
            Matcher changeConflicts = Pattern.compile("^/api/employees/(\\d+)/change-reports/(\\d+)/conflicts$").matcher(path);
            Matcher changeReview = Pattern.compile("^/api/employees/(\\d+)/change-reports/(\\d+)/review$").matcher(path);
            Matcher changeApply = Pattern.compile("^/api/employees/(\\d+)/change-reports/(\\d+)/apply$").matcher(path);
            Matcher changeEvidence = Pattern.compile("^/api/employees/(\\d+)/change-reports/(\\d+)/evidence$").matcher(path);
            Matcher changeFollowup = Pattern.compile("^/api/employees/(\\d+)/change-reports/(\\d+)/followup$").matcher(path);
            Matcher transfer = Pattern.compile("^/api/transfer-requests/(\\d+)(?:/(approve|reject|evidence))?$").matcher(path);
            Matcher evidence = Pattern.compile("^/api/evidence/(\\d+)$").matcher(path);
            if (renewalContext.matches() && method.equals("GET")) {
                target=safeId(renewalContext.group(1)); action=Action.READ_EVIDENCE;
            } else if (correctionRead.matches() && method.equals("GET")) {
                target = safeId(correctionRead.group(1)); action = Action.READ_EVIDENCE;
            } else if (correctionWrite.matches() && method.equals("POST")) {
                target = safeId(correctionWrite.group(1)); action = Action.ADD_EVIDENCE;
            } else if (reopenRead.matches() && method.equals("GET")) {
                target = safeId(reopenRead.group(1)); action = Action.READ_EVIDENCE;
            } else if (reopenWrite.matches() && method.equals("POST")) {
                target = safeId(reopenWrite.group(1)); action = Action.ADD_EVIDENCE;
            } else if (withdrawalRead.matches() && method.equals("GET")) {
                target = safeId(withdrawalRead.group(1)); action = Action.READ_EVIDENCE;
            } else if (withdrawalWrite.matches() && method.equals("POST")) {
                target = safeId(withdrawalWrite.group(1)); action = Action.ADD_EVIDENCE;
            } else if (evidenceSearch.matches() && method.equals("GET")) {
                // Searching inside evidence is reading evidence; the employee scope is the same one.
                target = safeId(evidenceSearch.group(1));
                action = Action.READ_EVIDENCE;
            } else if (changeApply.matches() && method.equals("POST")) {
                // Applying a reviewed claim changes the fact itself, so reviewers and employees are excluded.
                target = safeId(changeApply.group(1));
                action = Action.APPLY_CHANGE;
            } else if (factVersionsAt.matches() && method.equals("GET")) {
                target = safeId(factVersionsAt.group(1));
                action = Action.READ_ARCHIVE;
            } else if (changeConflicts.matches() && method.equals("GET")) {
                // Conflict signals expose an assessment of the evidence, not the archive itself.
                target = safeId(changeConflicts.group(1));
                action = Action.READ_EVIDENCE;
            } else if (changeFollowup.matches() && method.equals("POST")) {
                target = safeId(changeFollowup.group(1));
                action = Action.ADD_EVIDENCE;
            } else if (changeEvidence.matches() && method.equals("POST")) {
                target = safeId(changeEvidence.group(1));
                action = Action.ADD_EVIDENCE;
            } else if (changeReview.matches() && method.equals("POST")) {
                target = safeId(changeReview.group(1));
                action = Action.REVIEW_TRANSFER;
            } else if (employee.matches() && (method.equals("GET") || (method.equals("POST") && ("employment-evidence".equals(employee.group(2)) || "change-reports".equals(employee.group(2)))))) {
                action = ("employment-evidence".equals(employee.group(2)) || "change-reports".equals(employee.group(2)) || "change-reviews".equals(employee.group(2)) || "change-followups".equals(employee.group(2)) || "change-conflicts".equals(employee.group(2))) ? (method.equals("POST") ? Action.ADD_EVIDENCE : Action.READ_EVIDENCE) : Action.READ_ARCHIVE;
                target = safeId(employee.group(1));
            } else if (transfer.matches()) {
                Long transferId = safeId(transfer.group(1));
                if (transferId == null) return new AuthorizationDecision(false);
                List<Long> ids = db.queryForList("SELECT employee_id FROM transfer_request WHERE id=?", Long.class, transferId);
                if (ids.size() != 1) return new AuthorizationDecision(false);
                target = ids.getFirst();
                String suffix = transfer.group(2);
                if (suffix == null && method.equals("GET")) action = Action.READ_ARCHIVE;
                else if ("evidence".equals(suffix) && method.equals("GET")) action = Action.READ_EVIDENCE;
                else if ("evidence".equals(suffix) && method.equals("POST")) action = Action.ADD_EVIDENCE;
                else if (("approve".equals(suffix) || "reject".equals(suffix)) && method.equals("POST")) action = Action.REVIEW_TRANSFER;
            } else if (evidence.matches() && method.equals("GET")) {
                Long evidenceId = safeId(evidence.group(1));
                if (evidenceId == null) return new AuthorizationDecision(false);
                List<Long> ids = db.queryForList("SELECT t.employee_id FROM evidence e JOIN transfer_request t ON t.id=e.transfer_request_id WHERE e.id=?", Long.class, evidenceId);
                if (ids.size() != 1) return new AuthorizationDecision(false);
                target = ids.getFirst(); action = Action.READ_EVIDENCE;
            } else if (path.equals("/api/employees/search") && method.equals("GET")) action = Action.SEARCH_EMPLOYEES;
            else if (path.equals("/api/employees") && method.equals("GET")) action = Action.SEARCH_EMPLOYEES;
            else if (path.equals("/api/employees") && method.equals("POST")) action = Action.CREATE_EMPLOYEE;
            else if (path.equals("/api/departments") && (method.equals("GET") || method.equals("POST"))) action = Action.CREATE_EMPLOYEE;
            else if (path.equals("/api/users") && (method.equals("GET") || method.equals("POST"))) action = Action.MANAGE_ACCOUNTS;
            else if (path.matches("^/api/users/[A-Za-z0-9._-]{3,64}/reviewer-scope$") && method.equals("POST")) action = Action.MANAGE_ACCOUNTS;
            else if (path.matches("^/api/users/[A-Za-z0-9._-]{3,64}/reviewer-scope/\\d+$") && method.equals("DELETE")) action = Action.MANAGE_ACCOUNTS;
            else if (path.matches("^/api/users/[A-Za-z0-9._-]{3,64}/status$") && method.equals("PUT")) action = Action.MANAGE_ACCOUNTS;
            else if (path.matches("^/api/users/[A-Za-z0-9._-]{3,64}/password$") && method.equals("POST")) action = Action.MANAGE_ACCOUNTS;
            else if ((path.equals("/api/access-audit") || path.equals("/api/write-audit")) && method.equals("GET")) action = Action.MANAGE_ACCOUNTS;
            // Creating transfers is restricted to HR/admin in this first probe: body is not a trusted scope source.
            else if (path.equals("/api/transfer-requests") && method.equals("POST")) return new AuthorizationDecision(role == Role.HR || role == Role.ADMIN);
            boolean allowed = new AccessPolicy().allows(actor, action, target);
            if (method.equals("GET") && (action == Action.READ_ARCHIVE || action == Action.READ_EVIDENCE || action == Action.SEARCH_EMPLOYEES)) {
                try {
                    db.update("INSERT INTO access_audit(actor,action,target_employee_id,decision) VALUES (?,?,?,?)",
                            principal.getName(), action.name(), target, allowed ? "ALLOW" : "DENY");
                } catch (DataAccessException ex) { throw new AuditUnavailable(ex); }
            }
            return new AuthorizationDecision(allowed);
        };
        return http.sessionManagement(s -> s.sessionCreationPolicy(SessionCreationPolicy.IF_REQUIRED)
                        .sessionFixation(f -> f.changeSessionId()))
                .formLogin(form -> form.loginProcessingUrl("/api/auth/login")
                        .successHandler((request, response, authentication) -> {
                            Long version = db.queryForObject("SELECT auth_version FROM app_user WHERE username=? AND enabled=1", Long.class, authentication.getName());
                            request.getSession().setAttribute(AUTH_VERSION, version);
                            response.setStatus(204);
                        })
                        .failureHandler((request, response, exception) -> response.setStatus(401)))
                .logout(logout -> logout.logoutUrl("/api/auth/logout")
                        .logoutSuccessHandler((request, response, authentication) -> response.setStatus(204)))
                .exceptionHandling(e -> e.authenticationEntryPoint((request, response, exception) -> response.setStatus(401))
                        .accessDeniedHandler((request, response, exception) -> {
                            boolean stale = Boolean.TRUE.equals(request.getAttribute(STALE_SESSION));
                            response.setStatus(stale ? 401 : 403);
                            response.setContentType("application/json;charset=UTF-8");
                            response.getWriter().write(stale ? "{\"code\":\"SESSION_EXPIRED\",\"message\":\"会话已失效，请重新登录。\"}" : "{\"code\":\"FORBIDDEN\",\"message\":\"无权执行该操作。\"}");
                        }))
                .addFilterBefore(new OncePerRequestFilter() {
                    @Override protected void doFilterInternal(HttpServletRequest req, HttpServletResponse res, FilterChain chain)
                            throws ServletException, IOException {
                        try { chain.doFilter(req, res); }
                        catch (AuditUnavailable ex) {
                            if (res.isCommitted()) throw ex;
                            res.setStatus(503);
                            res.setContentType("application/json;charset=UTF-8");
                            res.getWriter().write("{\"code\":\"AUDIT_UNAVAILABLE\",\"message\":\"审计服务暂不可用，请稍后重试。\"}");
                        }
                    }
                }, AuthorizationFilter.class)
                .authorizeHttpRequests(a -> a.dispatcherTypeMatchers(DispatcherType.ERROR).permitAll()
                        .requestMatchers("/api/auth/csrf", "/api/auth/login").permitAll()
                        .anyRequest().access(authorization))
                .build();
    }
}
