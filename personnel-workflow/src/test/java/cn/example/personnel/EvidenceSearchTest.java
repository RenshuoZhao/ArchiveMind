package cn.example.personnel;

import cn.example.personnel.ApiModels.EmploymentEvidence;
import org.junit.jupiter.api.Test;

import java.time.LocalDateTime;
import java.util.List;

import static org.junit.jupiter.api.Assertions.*;

class EvidenceSearchTest {
    private static EmploymentEvidence row(long id, String title, String content) {
        return new EmploymentEvidence(id, 10L, title, content, LocalDateTime.of(2026, 1, 1, 9, 0));
    }

    @Test
    void tokensSplitLatinWordsAndCjkBigrams() {
        assertEquals(List.of("调岗", "2024", "notice"), EvidenceSearch.tokens("调岗2024 notice"));
        assertEquals(List.of("任"), EvidenceSearch.tokens("任"));
        assertEquals(List.of(), EvidenceSearch.tokens("，。！"));
    }

    @Test
    void theDocumentMatchingMoreTermsRanksFirst() {
        var rows = List.of(row(1, "岗位说明", "本岗位职责为日常维护，无日期。"),
                row(2, "调岗通知", "经研究，自 2024-03-01 起调岗至产品部。"));
        var hits = EvidenceSearch.search(rows, "调岗 2024", 5);
        assertEquals(2L, hits.getFirst().evidenceId());
        assertTrue(hits.getFirst().score() > 0);
    }

    @Test
    void offsetsPointBackIntoTheStoredContent() {
        String content = "经研究，自 2024-03-01 起调岗至产品部，原岗位不再保留。";
        var hits = EvidenceSearch.search(List.of(row(7, "通知", content)), "产品部", 3);
        var hit = hits.getFirst();
        assertEquals(content.substring(hit.start(), hit.end()), hit.snippet());
        assertTrue(hit.snippet().contains("产品部"));
    }

    @Test
    void anEmptyQueryReturnsNothingRatherThanTheWholeCorpus() {
        var rows = List.of(row(1, "材料一", "内容"), row(2, "材料二", "内容"));
        assertTrue(EvidenceSearch.search(rows, "", 5).isEmpty());
        assertTrue(EvidenceSearch.search(rows, "   ", 5).isEmpty());
        assertTrue(EvidenceSearch.search(rows, null, 5).isEmpty());
    }

    @Test
    void aQueryThatMatchesNothingReturnsNoHits() {
        var rows = List.of(row(1, "材料一", "完全无关的内容"));
        assertTrue(EvidenceSearch.search(rows, "财务报销", 5).isEmpty());
    }

    @Test
    void limitCapsTheHitsAndOutOfRangeIsRejected() {
        var rows = List.of(row(1, "通知一", "调岗"), row(2, "通知二", "调岗"), row(3, "通知三", "调岗"));
        assertEquals(1, EvidenceSearch.search(rows, "调岗", 1).size());
        assertThrows(IllegalArgumentException.class, () -> EvidenceSearch.search(rows, "调岗", 0));
        assertThrows(IllegalArgumentException.class, () -> EvidenceSearch.search(rows, "调岗", 21));
    }

    @Test
    void anOverlongQueryIsRejectedRatherThanScored() {
        var rows = List.of(row(1, "通知", "调岗"));
        assertTrue(EvidenceSearch.search(rows, "调".repeat(301), 5).isEmpty());
    }
}
