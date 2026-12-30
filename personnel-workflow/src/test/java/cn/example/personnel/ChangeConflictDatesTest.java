package cn.example.personnel;

import static org.junit.jupiter.api.Assertions.*;

import java.time.LocalDate;
import java.util.Set;
import org.junit.jupiter.api.Test;

/** Date extraction is the only heuristic in conflict detection, so it is pinned here. */
class ChangeConflictDatesTest {

    @Test
    void recognisesTheFormatsThatAppearInEvidence() {
        assertEquals(Set.of(LocalDate.of(2023, 6, 30)), WorkflowService.datesIn("自 2023-06-30 起"));
        assertEquals(Set.of(LocalDate.of(2023, 6, 30)), WorkflowService.datesIn("自2023年6月30日起调岗"));
        assertEquals(Set.of(LocalDate.of(2023, 6, 30)), WorkflowService.datesIn("2023/6/30 生效"));
        assertEquals(Set.of(LocalDate.of(2023, 6, 30)), WorkflowService.datesIn("2023.6.30"));
    }

    @Test
    void collectsEveryDistinctDateAndIgnoresDuplicates() {
        assertEquals(Set.of(LocalDate.of(2020, 1, 1), LocalDate.of(2023, 6, 30)),
                WorkflowService.datesIn("2020-01-01 入职，2023-06-30 结束；再次确认 2023-06-30"));
    }

    @Test
    void ignoresImpossibleAndPartialValues() {
        assertEquals(Set.of(), WorkflowService.datesIn("2023-02-30 不是有效日期"));
        assertEquals(Set.of(), WorkflowService.datesIn("编号 2023-06 与 2023"));
        assertEquals(Set.of(), WorkflowService.datesIn("没有日期的材料"));
        assertEquals(Set.of(), WorkflowService.datesIn(null));
    }

    @Test
    void doesNotInventDatesFromUnrelatedNumbers() {
        assertEquals(Set.of(), WorkflowService.datesIn("工号 20230101，材料 3 份，共 2023 字"));
    }
}
