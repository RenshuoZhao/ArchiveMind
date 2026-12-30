package cn.example.personnel;

import java.util.*;

/**
 * Deterministic lexical search inside one employee's already-authorized evidence.
 *
 * The caller decides scope; this class never looks at another employee's rows and never
 * re-ranks by anything the client supplies. Scoring mirrors the BM25 variant used by the
 * policy retriever so a snippet means the same thing in both places, and the returned
 * offsets always point back into the stored text.
 */
final class EvidenceSearch {
    private static final int K1_NUMERATOR = 22;
    private static final int K1_DENOMINATOR = 10;
    private static final int SNIPPET_BEFORE = 40;
    private static final int SNIPPET_AFTER = 120;
    private static final int MAX_QUERY_CHARS = 300;

    private EvidenceSearch() {}

    /** Latin words and CJK bigrams; identical to the Python retriever so both sides agree. */
    static List<String> tokens(String text) {
        List<String> result = new ArrayList<>();
        if (text == null) return result;
        String lower = text.toLowerCase(Locale.ROOT);
        int i = 0;
        while (i < lower.length()) {
            char c = lower.charAt(i);
            if (Character.isLetterOrDigit(c) || c == '_') {
                int start = i;
                boolean cjk = isCjk(c);
                while (i < lower.length() && (Character.isLetterOrDigit(lower.charAt(i)) || lower.charAt(i) == '_')
                        && isCjk(lower.charAt(i)) == cjk) i++;
                String word = lower.substring(start, i);
                if (cjk) {
                    if (word.length() == 1) result.add(word);
                    else for (int k = 0; k + 1 < word.length(); k++) result.add(word.substring(k, k + 2));
                } else {
                    result.add(word);
                }
            } else {
                i++;
            }
        }
        return result;
    }

    private static boolean isCjk(char c) {
        return c >= '\u3400' && c <= '\u9fff';
    }

    static List<ApiModels.EvidenceHit> search(List<ApiModels.EmploymentEvidence> evidence, String query, int limit) {
        if (query == null || query.isBlank() || query.length() > MAX_QUERY_CHARS) return List.of();
        if (limit < 1 || limit > 20) throw new IllegalArgumentException("limit out of range");
        Set<String> terms = new LinkedHashSet<>(tokens(query));
        if (terms.isEmpty() || evidence.isEmpty()) return List.of();

        List<List<String>> documents = new ArrayList<>();
        for (var row : evidence) documents.add(tokens(row.title() + " " + row.content()));
        double average = documents.stream().mapToInt(List::size).sum() / (double) documents.size();

        List<ApiModels.EvidenceHit> hits = new ArrayList<>();
        for (int index = 0; index < evidence.size(); index++) {
            var row = evidence.get(index);
            List<String> document = documents.get(index);
            Map<String, Integer> frequency = new HashMap<>();
            for (String token : document) frequency.merge(token, 1, Integer::sum);
            double score = 0;
            for (String term : terms) {
                int occurrences = frequency.getOrDefault(term, 0);
                if (occurrences == 0) continue;
                int containing = 0;
                for (List<String> other : documents) if (other.contains(term)) containing++;
                double idf = Math.log(1 + (documents.size() - containing + 0.5) / (containing + 0.5));
                double norm = 1.2 * (0.25 + 0.75 * document.size() / Math.max(1, average));
                score += idf * occurrences * (K1_NUMERATOR / (double) K1_DENOMINATOR) / (occurrences + norm);
            }
            if (score <= 0) continue;
            int[] window = window(row.content(), terms);
            hits.add(new ApiModels.EvidenceHit(row.id(), row.employmentId(), row.title(),
                    row.content().substring(window[0], window[1]), window[0], window[1], Math.round(score * 1e6) / 1e6));
        }
        hits.sort(Comparator.comparingDouble(ApiModels.EvidenceHit::score).reversed()
                .thenComparingLong(ApiModels.EvidenceHit::evidenceId));
        return hits.size() > limit ? new ArrayList<>(hits.subList(0, limit)) : hits;
    }

    /** Offsets of the first matched term, widened to a readable window and clipped to the text. */
    private static int[] window(String content, Set<String> terms) {
        String lower = content.toLowerCase(Locale.ROOT);
        int found = -1, width = 0;
        for (String term : terms) {
            int at = lower.indexOf(term);
            if (at >= 0 && (found < 0 || at < found || (at == found && term.length() > width))) {
                found = at;
                width = term.length();
            }
        }
        int start = found < 0 ? 0 : Math.max(0, found - SNIPPET_BEFORE);
        int end = Math.min(content.length(), (found < 0 ? 0 : found + width) + SNIPPET_AFTER);
        if (end <= start) end = Math.min(content.length(), start + 1);
        return new int[]{start, end};
    }
}
