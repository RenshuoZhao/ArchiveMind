package cn.example.personnel.security;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;
import org.junit.jupiter.api.Test;
import org.springframework.jdbc.core.JdbcTemplate;
import cn.example.personnel.BusinessException;

class AccessAuditControllerTest {
    @Test
    void invalidPaginationRejectedWithoutQueryingDatabase() {
        JdbcTemplate db = mock(JdbcTemplate.class);
        var controller = new AccessAuditController(db);
        assertEquals("INVALID_PAGE", assertThrows(BusinessException.class, () -> controller.list(0, null)).code());
        assertThrows(BusinessException.class, () -> controller.list(201, null));
        assertThrows(BusinessException.class, () -> controller.list(100, 0L));
        assertThrows(BusinessException.class, () -> controller.listWrites(201, null));
        assertThrows(BusinessException.class, () -> controller.listWrites(20, -1L));
        verifyNoInteractions(db);
    }
}
