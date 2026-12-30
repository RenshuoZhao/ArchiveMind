package cn.example.personnel;

import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.*;

class DocumentTextTest {
    private static BusinessException failure(String filename, byte[] bytes) {
        return assertThrows(BusinessException.class, () -> DocumentText.parse(filename, bytes));
    }

    private static byte[] bytes(String text) {
        return text.getBytes(StandardCharsets.UTF_8);
    }

    private static byte[] docx(String documentXml) throws Exception {
        ByteArrayOutputStream buffer = new ByteArrayOutputStream();
        try (ZipOutputStream zip = new ZipOutputStream(buffer)) {
            zip.putNextEntry(new ZipEntry("word/document.xml"));
            zip.write(documentXml.getBytes(StandardCharsets.UTF_8));
            zip.closeEntry();
        }
        return buffer.toByteArray();
    }

    private static final String WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main";

    @Test
    void plainTextIsNormalised() {
        var parsed = DocumentText.parse("note.txt", bytes("\uFEFF第一行  \r\n\r\n\r\n第二行\r\n"));
        assertEquals("txt", parsed.format());
        assertEquals("第一行\n\n第二行", parsed.text());
    }

    @Test
    void markdownIsTreatedAsText() {
        var parsed = DocumentText.parse("readme.md", bytes("# 标题\n\n正文"));
        assertEquals("md", parsed.format());
        assertEquals("# 标题\n\n正文", parsed.text());
    }

    @Test
    void htmlKeepsVisibleTextAndDropsScriptAndStyle() {
        String html = "<html><head><style>p{color:red}</style><script>alert('x')</script></head>"
                + "<body><h1>调岗通知</h1><p>自 2024-03-01 起&nbsp;调至<b>产品部</b>。</p></body></html>";
        var parsed = DocumentText.parse("notice.html", bytes(html));
        assertEquals("html", parsed.format());
        assertTrue(parsed.text().contains("调岗通知"));
        assertTrue(parsed.text().contains("产品部"));
        assertTrue(parsed.text().contains("2024-03-01"));
        assertFalse(parsed.text().contains("alert"), parsed.text());
        assertFalse(parsed.text().contains("color:red"), parsed.text());
        assertTrue(parsed.text().indexOf("调岗通知") < parsed.text().indexOf("产品部"));
    }

    @Test
    void docxParagraphsBecomeLines() throws Exception {
        String xml = "<w:document xmlns:w=\"" + WORD_NS + "\"><w:body>"
                + "<w:p><w:r><w:t>第一段</w:t></w:r></w:p>"
                + "<w:p><w:r><w:t>调岗</w:t></w:r><w:r><w:tab/><w:t>产品部</w:t></w:r></w:p>"
                + "</w:body></w:document>";
        var parsed = DocumentText.parse("通知.docx", docx(xml));
        assertEquals("docx", parsed.format());
        assertTrue(parsed.text().contains("第一段"));
        assertTrue(parsed.text().contains("调岗\t产品部"), parsed.text());
        assertTrue(parsed.text().split("\n").length >= 2);
    }

    @Test
    void aDocxWithoutTheMainPartIsRejected() throws Exception {
        ByteArrayOutputStream buffer = new ByteArrayOutputStream();
        try (ZipOutputStream zip = new ZipOutputStream(buffer)) {
            zip.putNextEntry(new ZipEntry("docProps/app.xml"));
            zip.write(bytes("<x/>"));
            zip.closeEntry();
        }
        assertEquals("DOCUMENT_UNREADABLE", failure("empty.docx", buffer.toByteArray()).code());
    }

    @Test
    void aPdfIsRefusedWithItsOwnReason() {
        var error = failure("scan.pdf", bytes("%PDF-1.7"));
        assertEquals("PDF_UNSUPPORTED", error.code());
        assertTrue(error.getMessage().contains("docx"));
    }

    @Test
    void aMislabelledPdfIsStillRefusedAsPdf() {
        var error = failure("scan.txt", bytes("%PDF-1.7\n..."));
        assertEquals("PDF_UNSUPPORTED", error.code());
    }

    @Test
    void legacyAndUnknownFormatsAreRefused() {
        assertEquals("UNSUPPORTED_FORMAT", failure("old.doc", bytes("x")).code());
        assertEquals("UNSUPPORTED_FORMAT", failure("archive.zip", bytes("x")).code());
        assertEquals("UNSUPPORTED_FORMAT", failure("noextension", bytes("x")).code());
    }

    @Test
    void emptyOrBlankContentIsRejected() {
        assertEquals("DOCUMENT_EMPTY", failure("a.txt", new byte[0]).code());
        assertEquals("DOCUMENT_EMPTY", failure("b.txt", bytes("   \n\n  ")).code());
        assertEquals("DOCUMENT_EMPTY", failure("c.html", bytes("<html><script>x</script></html>")).code());
    }

    @Test
    void oversizedFilesAreRejectedBeforeDecoding() {
        byte[] big = new byte[DocumentText.MAX_BYTES + 1];
        assertEquals("DOCUMENT_TOO_LARGE", failure("big.txt", big).code());
    }

    @Test
    void nonUtf8BytesAreRejectedRatherThanReplaced() {
        assertEquals("INVALID_ENCODING", failure("gbk.txt", new byte[]{(byte) 0xD6, (byte) 0xD0, (byte) 0xCE}).code());
    }

    @Test
    void extractedTextOverTheLimitReportsTheActualLength() {
        var error = failure("long.txt", bytes("字".repeat(DocumentText.MAX_CHARS + 1)));
        assertEquals("DOCUMENT_TOO_LONG", error.code());
        assertTrue(error.getMessage().contains(String.valueOf(DocumentText.MAX_CHARS + 1)));
    }

    @Test
    void formatDetectionIsCaseInsensitive() {
        assertEquals("docx", DocumentText.formatOf("Notice.DOCX"));
        assertEquals("html", DocumentText.formatOf("a.htm"));
        assertEquals("txt", DocumentText.formatOf("a.text"));
    }
}
