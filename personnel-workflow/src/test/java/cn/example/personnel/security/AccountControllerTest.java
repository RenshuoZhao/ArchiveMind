package cn.example.personnel.security;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;

import java.util.List;
import org.junit.jupiter.api.Test;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.security.crypto.password.PasswordEncoder;
import cn.example.personnel.BusinessException;

class AccountControllerTest {
    @Test
    void missingStatusRejectedBeforeDatabaseAccess() {
        JdbcTemplate db = mock(JdbcTemplate.class);
        PasswordEncoder encoder = mock(PasswordEncoder.class);
        var controller = new AccountController(db, encoder, mock(MutationAudit.class));
        assertEquals("INVALID_STATUS", assertThrows(BusinessException.class,
                () -> controller.status("employee1", new AccountController.SetStatus(null))).code());
        verifyNoInteractions(db, encoder);
    }

    @Test
    void administratorCannotBeDisabledOrHavePasswordReset() {
        JdbcTemplate db = mock(JdbcTemplate.class);
        PasswordEncoder encoder = mock(PasswordEncoder.class);
        when(db.queryForList(anyString(), eq(String.class), eq("admin1"))).thenReturn(List.of("ADMIN"));
        var controller = new AccountController(db, encoder, mock(MutationAudit.class));
        assertEquals("ACCOUNT_UNAVAILABLE", assertThrows(BusinessException.class,
                () -> controller.status("admin1", new AccountController.SetStatus(false))).code());
        assertEquals("ACCOUNT_UNAVAILABLE", assertThrows(BusinessException.class,
                () -> controller.resetPassword("admin1", new AccountController.ResetPassword("long-enough-password"))).code());
        verify(db, never()).update(anyString(), any(Object[].class));
        verifyNoInteractions(encoder);
    }

    @Test
    void resetRejectsWeakPasswordAndNeverEncodesOrWritesIt() {
        JdbcTemplate db = mock(JdbcTemplate.class);
        PasswordEncoder encoder = mock(PasswordEncoder.class);
        when(db.queryForList(anyString(), eq(String.class), eq("worker1"))).thenReturn(List.of("EMPLOYEE"));
        var ex = assertThrows(BusinessException.class, () -> new AccountController(db, encoder, mock(MutationAudit.class))
                .resetPassword("worker1", new AccountController.ResetPassword("short")));
        assertEquals("INVALID_PASSWORD", ex.code());
        verify(db, never()).update(anyString(), any(Object[].class));
        verifyNoInteractions(encoder);
    }

    @Test
    void resetStoresEncodedPasswordAndInvalidatesPreviousSessionVersion() {
        JdbcTemplate db = mock(JdbcTemplate.class);
        PasswordEncoder encoder = mock(PasswordEncoder.class);
        when(db.queryForList(anyString(), eq(String.class), eq("worker1"))).thenReturn(List.of("EMPLOYEE"));
        when(encoder.encode("test-password-long")).thenReturn("encoded-only");
        var response = new AccountController(db, encoder, mock(MutationAudit.class)).resetPassword("worker1", new AccountController.ResetPassword("test-password-long"));
        assertEquals(204, response.getStatusCode().value());
        verify(db).update(contains("auth_version=auth_version+1"), eq("encoded-only"), eq("worker1"));
    }

    @Test
    void revokeRejectsInvalidScopeAndDeletesOnlyTheSpecifiedPair() {
        JdbcTemplate db = mock(JdbcTemplate.class);
        var controller = new AccountController(db, mock(PasswordEncoder.class), mock(MutationAudit.class));
        assertThrows(BusinessException.class, () -> controller.revoke("reviewer1", 0));
        verifyNoInteractions(db);
        assertEquals(204, controller.revoke("reviewer1", 17).getStatusCode().value());
        verify(db).update(contains("DELETE FROM reviewer_scope"), eq("reviewer1"), eq(17L));
    }
}

