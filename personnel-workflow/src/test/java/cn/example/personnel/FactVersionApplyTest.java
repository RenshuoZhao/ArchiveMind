package cn.example.personnel;

import static cn.example.personnel.ApiModels.*;
import static org.junit.jupiter.api.Assertions.*;

import java.time.LocalDate;
import java.time.LocalDateTime;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.core.RowMapper;

/**
 * Rejection paths for applying a reviewed change claim. The success path needs a real
 * transaction and is covered by the isolated MySQL run, not by this fake.
 */
class FactVersionApplyTest {
    private static final ChangeReport REPORT = new ChangeReport(7, 1, 3, null, "CORRECTION", "valid_to",
            null, "2023-06-01", "补录结束日", "hr", LocalDateTime.of(2026, 11, 6, 9, 0), List.of());

    @Test
    void unreviewedReportCannotBeApplied() {
        var db = new FakeJdbc(null, 0);
        var ex = assertThrows(BusinessException.class, () -> new WorkflowService(db).applyChangeReport(1, 7, "hr"));
        assertEquals("NOT_FOUND", ex.code());
        assertEquals(0, db.writes);
    }

    @Test
    void unsupportedDecisionCannotBeApplied() {
        var db = new FakeJdbc("INSUFFICIENT", 0);
        var ex = assertThrows(BusinessException.class, () -> new WorkflowService(db).applyChangeReport(1, 7, "hr"));
        assertEquals("REPORT_NOT_SUPPORTED", ex.code());
        assertEquals(0, db.writes);
    }

    @Test
    void appliedReportCannotBeAppliedTwice() {
        var db = new FakeJdbc("SUPPORTED", 1);
        var ex = assertThrows(BusinessException.class, () -> new WorkflowService(db).applyChangeReport(1, 7, "hr"));
        assertEquals("ALREADY_APPLIED", ex.code());
        assertEquals(0, db.writes);
    }

    @Test
    void endingCurrentEmploymentRequiresTransferPath() {
        var db = new FakeJdbc("SUPPORTED", 0);
        var ex = assertThrows(BusinessException.class, () -> new WorkflowService(db).applyChangeReport(1, 7, "hr"));
        assertEquals("REQUIRES_TRANSFER_PATH", ex.code());
        assertEquals(0, db.writes);
    }

    @Test
    void reopenedReviewCannotBeAppliedWithoutWritingFacts() {
        var db = new FakeJdbc("SUPPORTED", 0, true);
        var ex = assertThrows(BusinessException.class, () -> new WorkflowService(db).applyChangeReport(1, 7, "hr"));
        assertEquals("REVIEW_REOPEN_REQUIRED", ex.code());
        assertEquals(0, db.writes);
    }

    private static final class FakeJdbc extends JdbcTemplate {
        private final String decision;
        private final long appliedVersions;
        private final boolean reopened;
        int writes;

        FakeJdbc(String decision, long appliedVersions) {
            this(decision, appliedVersions, false);
        }

        FakeJdbc(String decision, long appliedVersions, boolean reopened) {
            this.decision = decision;
            this.appliedVersions = appliedVersions;
            this.reopened = reopened;
        }

        @Override
        @SuppressWarnings("unchecked")
        public <T> List<T> query(String sql, RowMapper<T> mapper, Object... args) {
            if (sql.startsWith("SELECT e.id, e.name")) {
                return (List<T>) List.of(new Employee(1, "林舟", 1, "测试部门"));
            }
            if (sql.startsWith("SELECT * FROM archive_change_report")) {
                return (List<T>) List.of(REPORT);
            }
            if (sql.startsWith("SELECT * FROM archive_change_review")) {
                return decision == null ? List.of()
                        : (List<T>) List.of(new ChangeReview(3, 7, decision, "理由", "reviewer",
                                LocalDateTime.of(2026, 11, 6, 10, 0)));
            }
            if (sql.startsWith("SELECT r.*, d.name AS department_name FROM employment_record")) {
                return (List<T>) List.of(new Employment(3, 1, 1, "测试部门",
                        LocalDate.of(2022, 1, 1), null, true, LocalDateTime.of(2022, 1, 1, 0, 0)));
            }
            throw new AssertionError("Unexpected query: " + sql);
        }

        @Override
        public <T> List<T> queryForList(String sql, Class<T> type, Object... args) {
            if (sql.startsWith("SELECT id FROM archive_change_review_reopen")) {
                assertTrue(sql.endsWith("FOR UPDATE"), "Marker lookup must bypass a pre-lock transaction snapshot");
                return reopened ? List.of(type.cast(1L)) : List.of();
            }
            if (sql.contains("SELECT id FROM employment_fact_version")) {
                return appliedVersions == 0 ? List.of() : (List<T>) List.of(type.cast(1L));
            }
            throw new AssertionError("Unexpected queryForList: " + sql);
        }

        @Override
        public <T> T queryForObject(String sql, Class<T> type) {
            if (sql.contains("table_name='archive_applied_correction'")) return type.cast(0);
            if (sql.contains("table_name='archive_change_review_reopen'")) return type.cast(1);
            throw new AssertionError("Unexpected queryForObject: " + sql);
        }

        @Override
        public <T> T queryForObject(String sql, Class<T> type, Object... args) {
            throw new AssertionError("Unexpected queryForObject: " + sql);
        }

        @Override
        public int update(String sql, Object... args) {
            writes++;
            throw new AssertionError("Unexpected write: " + sql);
        }
    }
}
