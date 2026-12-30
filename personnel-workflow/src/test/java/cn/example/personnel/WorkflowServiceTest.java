package cn.example.personnel;

import static cn.example.personnel.ApiModels.*;
import static org.junit.jupiter.api.Assertions.*;

import java.time.LocalDate;
import java.time.LocalDateTime;
import java.time.ZoneId;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.core.RowMapper;
import org.springframework.jdbc.core.PreparedStatementCreator;
import org.springframework.jdbc.support.KeyHolder;

class WorkflowServiceTest {
    @Test
    void alreadyApprovedRequestCannotBeApprovedAgain() {
        var db = new FakeJdbc("APPROVED", 1);
        var service = new WorkflowService(db);
        var ex = assertThrows(BusinessException.class, () -> service.approve(9, new ReviewTransfer("审核员")));
        assertEquals("ALREADY_REVIEWED", ex.code());
        assertEquals(0, db.writes);
    }

    @Test
    void rejectThenApproveIsRejectedWithoutWriting() {
        var db = new FakeJdbc("REJECTED", 1);
        var ex = assertThrows(BusinessException.class, () -> new WorkflowService(db).approve(9, new ReviewTransfer("审核员")));
        assertEquals("ALREADY_REVIEWED", ex.code());
        assertEquals(0, db.writes);
    }

    @Test
    void staleRequestCannotMoveEmployeeFromChangedDepartment() {
        var db = new FakeJdbc("PENDING", 3);
        var ex = assertThrows(BusinessException.class, () -> new WorkflowService(db).approve(9, new ReviewTransfer("审核员")));
        assertEquals("STALE_REQUEST", ex.code());
        assertEquals(0, db.writes);
    }

    @Test
    void blankReviewerCannotTriggerAnyDatabaseQueryOrWrite() {
        var db = new FakeJdbc("PENDING", 1);
        var ex = assertThrows(BusinessException.class, () -> new WorkflowService(db).approve(9, new ReviewTransfer("  ")));
        assertEquals("INVALID_FIELD", ex.code());
        assertEquals(0, db.reads);
        assertEquals(0, db.writes);
    }

    @Test
    void futureEffectiveDateIsRejectedBeforeAnyDatabaseWrite() {
        var db = new FakeJdbc("PENDING", 1);
        LocalDate tomorrow = LocalDate.now(ZoneId.of("Asia/Shanghai")).plusDays(1);
        var ex = assertThrows(BusinessException.class, () -> new WorkflowService(db)
                .createTransfer(new CreateTransfer(1L, 2L, tomorrow, "调岗")));
        assertEquals("FUTURE_DATE_UNSUPPORTED", ex.code());
        assertEquals(0, db.reads);
        assertEquals(0, db.writes);
    }

    /** Exercises rejection branches only; it does not emulate MySQL transactions. */
    private static final class FakeJdbc extends JdbcTemplate {
        private final String status;
        private final long departmentId;
        int reads;
        int writes;
        FakeJdbc(String status, long departmentId) { this.status = status; this.departmentId = departmentId; }

        @Override
        @SuppressWarnings("unchecked")
        public <T> List<T> query(String sql, RowMapper<T> mapper, Object... args) {
            reads++;
            if (sql.startsWith("SELECT * FROM transfer_request")) {
                return (List<T>) List.of(new Transfer(9, 1, 1, 2, LocalDate.of(2024, 3, 1), "调岗", status,
                        null, LocalDateTime.of(2024, 1, 1, 0, 0), null));
            }
            if (sql.startsWith("SELECT e.id, e.name")) {
                return (List<T>) List.of(new Employee(1, "林舟", departmentId, "测试部门"));
            }
            throw new AssertionError("Unexpected query: " + sql);
        }

        @Override
        public int update(String sql, Object... args) { writes++; throw new AssertionError("Unexpected write"); }

        @Override
        public int update(PreparedStatementCreator creator, KeyHolder holder) { writes++; throw new AssertionError("Unexpected write"); }
    }
}
