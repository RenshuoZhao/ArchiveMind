package cn.example.personnel.security;

import static org.junit.jupiter.api.Assertions.*;

import org.junit.jupiter.api.Test;

/** The trace id is echoed only when it is well formed; otherwise a new one is issued. */
class TraceFilterTest {

    @Test
    void aWellFormedHeaderIsHonoured() {
        String trace = "4bf92f3577b34da6a3ce929d0e0e4736";
        assertEquals(trace, TraceFilter.acceptedTraceId("00-" + trace + "-00f067aa0ba902b7-01"));
    }

    @Test
    void theHeaderIsCaseInsensitiveAndTrimmed() {
        String trace = "4bf92f3577b34da6a3ce929d0e0e4736";
        assertEquals(trace, TraceFilter.acceptedTraceId(
                "  00-4BF92F3577B34DA6A3CE929D0E0E4736-00F067AA0BA902B7-01  "));
    }

    @Test
    void aMissingHeaderGetsAFreshId() {
        String generated = TraceFilter.acceptedTraceId(null);
        assertEquals(32, generated.length());
        assertTrue(generated.matches("[0-9a-f]{32}"));
        assertNotEquals(generated, TraceFilter.acceptedTraceId(null));
    }

    @Test
    void malformedHeadersAreReplacedRatherThanEchoed() {
        String[] rejected = {
                "",
                "garbage",
                "01-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
                "00-short-00f067aa0ba902b7-01",
                "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7",
                "00-00000000000000000000000000000000-00f067aa0ba902b7-01",
                "00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01",
                "00-zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz-00f067aa0ba902b7-01"
        };
        for (String header : rejected) {
            String result = TraceFilter.acceptedTraceId(header);
            assertEquals(32, result.length(), header);
            assertTrue(result.matches("[0-9a-f]{32}"), header);
            assertNotEquals("4bf92f3577b34da6a3ce929d0e0e4736", result, header);
        }
    }
}
