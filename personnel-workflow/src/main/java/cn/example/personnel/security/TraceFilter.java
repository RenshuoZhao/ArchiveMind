package cn.example.personnel.security;

import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.security.SecureRandom;
import java.util.HexFormat;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.slf4j.MDC;
import org.springframework.core.Ordered;
import org.springframework.core.annotation.Order;
import org.springframework.stereotype.Component;
import org.springframework.web.filter.OncePerRequestFilter;

/**
 * Carries one W3C trace id across the Java boundary.
 *
 * <p>The agent side already starts a trace and sends {@code traceparent}. Without this filter
 * the business service would be a black box in the middle of an otherwise traceable chain:
 * the agent would know it called something, and nothing would record what that something did.
 *
 * <p>Three deliberate limits. An incoming header is only honoured when it is well formed —
 * a malformed one is replaced rather than echoed, because echoing it would advertise a trace
 * id that nothing else uses. The header is echoed back so the caller can verify the two sides
 * agree instead of assuming it. And the trace id goes into the MDC, not into a log line of
 * its own: request logging is somebody else's decision, but the id has to be available to it.
 */
@Component
@Order(Ordered.HIGHEST_PRECEDENCE)
public class TraceFilter extends OncePerRequestFilter {

    public static final String HEADER = "traceparent";
    public static final String MDC_KEY = "traceId";
    private static final Pattern VALID = Pattern.compile(
            "^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$");
    private static final Pattern ZERO = Pattern.compile("^0+$");
    private static final SecureRandom RANDOM = new SecureRandom();

    @Override
    protected void doFilterInternal(HttpServletRequest request, HttpServletResponse response,
                                    FilterChain chain) throws ServletException, IOException {
        String traceId = acceptedTraceId(request.getHeader(HEADER));
        String spanId = hex(8);
        MDC.put(MDC_KEY, traceId);
        // Echoed before the chain runs so an error response carries the id too.
        response.setHeader(HEADER, "00-" + traceId + "-" + spanId + "-01");
        try {
            chain.doFilter(request, response);
        } finally {
            MDC.remove(MDC_KEY);
        }
    }

    /** The caller's trace id when it is well formed, otherwise a fresh one. */
    static String acceptedTraceId(String header) {
        if (header != null) {
            Matcher matcher = VALID.matcher(header.trim().toLowerCase());
            if (matcher.matches() && !ZERO.matcher(matcher.group(1)).matches()
                    && !ZERO.matcher(matcher.group(2)).matches()) {
                return matcher.group(1);
            }
        }
        return hex(16);
    }

    private static String hex(int bytes) {
        byte[] value = new byte[bytes];
        RANDOM.nextBytes(value);
        return HexFormat.of().formatHex(value);
    }
}
