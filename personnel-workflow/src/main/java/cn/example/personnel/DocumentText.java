package cn.example.personnel;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.CodingErrorAction;
import java.nio.charset.StandardCharsets;
import java.util.Locale;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;
import javax.swing.text.MutableAttributeSet;
import javax.swing.text.html.HTMLEditorKit;
import javax.swing.text.html.parser.ParserDelegator;
import javax.xml.XMLConstants;
import javax.xml.parsers.DocumentBuilderFactory;
import org.springframework.http.HttpStatus;
import org.w3c.dom.Node;

/**
 * Turns an uploaded file into the single canonical text stored on a material task.
 *
 * Extraction happens before storage so the database never holds bytes that a later reader
 * would have to interpret. Only formats that can be decoded with the JDK are accepted:
 * a PDF is refused with an explicit reason rather than stored as unreadable noise.
 */
final class DocumentText {
    static final int MAX_BYTES = 2 * 1024 * 1024;
    static final int MAX_CHARS = 10_000;
    private static final int MAX_UNCOMPRESSED = 8 * 1024 * 1024;
    private static final String DOCX_MAIN = "word/document.xml";

    record Parsed(String format, String text) {}

    private DocumentText() {}

    static Parsed parse(String filename, byte[] bytes) {
        if (bytes == null || bytes.length == 0) throw error("DOCUMENT_EMPTY", "文件为空。");
        if (bytes.length > MAX_BYTES) throw error("DOCUMENT_TOO_LARGE", "文件超过 2 MB。");
        // The extension is a hint, not proof: a mislabelled PDF must still get the honest refusal.
        if (bytes.length >= 5 && bytes[0] == '%' && bytes[1] == 'P' && bytes[2] == 'D' && bytes[3] == 'F' && bytes[4] == '-')
            throw error("PDF_UNSUPPORTED", "PDF 需要版面解析，当前不自动提取；请另存为 .docx 或 .txt 后上传。");
        String format = formatOf(filename);
        String text = switch (format) {
            case "txt", "md" -> decode(bytes);
            case "html" -> fromHtml(decode(bytes));
            case "docx" -> fromDocx(bytes);
            default -> throw error("UNSUPPORTED_FORMAT", "暂不支持该格式；可上传 .txt、.md、.html 或 .docx。");
        };
        String normalized = normalize(text);
        if (normalized.isEmpty()) throw error("DOCUMENT_EMPTY", "未能从文件中提取到文本。");
        if (normalized.length() > MAX_CHARS)
            throw error("DOCUMENT_TOO_LONG", "提取出 " + normalized.length() + " 字，超过 10000 字上限，请拆分或精简后再上传。");
        return new Parsed(format, normalized);
    }

    static String formatOf(String filename) {
        String name = filename == null ? "" : filename.trim().toLowerCase(Locale.ROOT);
        int dot = name.lastIndexOf('.');
        String extension = dot < 0 || dot == name.length() - 1 ? "" : name.substring(dot + 1);
        return switch (extension) {
            case "txt", "text" -> "txt";
            case "md", "markdown" -> "md";
            case "html", "htm" -> "html";
            case "docx" -> "docx";
            case "pdf" -> throw error("PDF_UNSUPPORTED", "PDF 需要版面解析，当前不自动提取；请另存为 .docx 或 .txt 后上传。");
            case "doc" -> throw error("UNSUPPORTED_FORMAT", "旧版 .doc 请另存为 .docx 后上传。");
            default -> throw error("UNSUPPORTED_FORMAT", "暂不支持该格式；可上传 .txt、.md、.html 或 .docx。");
        };
    }

    private static String decode(byte[] bytes) {
        try {
            String text = StandardCharsets.UTF_8.newDecoder()
                    .onMalformedInput(CodingErrorAction.REPORT)
                    .onUnmappableCharacter(CodingErrorAction.REPORT)
                    .decode(ByteBuffer.wrap(bytes)).toString();
            return text.startsWith("\uFEFF") ? text.substring(1) : text;
        } catch (CharacterCodingException ex) {
            throw error("INVALID_ENCODING", "文件不是有效的 UTF-8 文本，请转换编码后重试。");
        }
    }

    /** Real HTML parsing instead of tag stripping, so script/style content never becomes material text. */
    private static String fromHtml(String html) {
        StringBuilder out = new StringBuilder();
        var callback = new HTMLEditorKit.ParserCallback() {
            private int suppressed;

            @Override
            public void handleStartTag(javax.swing.text.html.HTML.Tag tag, MutableAttributeSet attributes, int position) {
                if (tag == javax.swing.text.html.HTML.Tag.SCRIPT || tag == javax.swing.text.html.HTML.Tag.STYLE) suppressed++;
                else if (blockTag(tag)) out.append('\n');
            }

            @Override
            public void handleEndTag(javax.swing.text.html.HTML.Tag tag, int position) {
                if (tag == javax.swing.text.html.HTML.Tag.SCRIPT || tag == javax.swing.text.html.HTML.Tag.STYLE) {
                    if (suppressed > 0) suppressed--;
                } else if (blockTag(tag)) out.append('\n');
            }

            @Override
            public void handleSimpleTag(javax.swing.text.html.HTML.Tag tag, MutableAttributeSet attributes, int position) {
                if (tag == javax.swing.text.html.HTML.Tag.BR || tag == javax.swing.text.html.HTML.Tag.HR) out.append('\n');
            }

            @Override
            public void handleText(char[] data, int position) {
                if (suppressed == 0) out.append(data);
            }
        };
        try {
            new ParserDelegator().parse(new java.io.StringReader(html), callback, true);
        } catch (IOException | RuntimeException ex) {
            throw error("DOCUMENT_UNREADABLE", "HTML 解析失败，请确认文件完整。");
        }
        return out.toString();
    }

    private static boolean blockTag(javax.swing.text.html.HTML.Tag tag) {
        return switch (tag.toString()) {
            case "p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre" -> true;
            default -> false;
        };
    }

    private static String fromDocx(byte[] bytes) {
        byte[] document = null;
        int total = 0;
        try (ZipInputStream zip = new ZipInputStream(new ByteArrayInputStream(bytes))) {
            ZipEntry entry;
            while ((entry = zip.getNextEntry()) != null) {
                total += entry.getSize() > 0 ? (int) entry.getSize() : 0;
                if (total > MAX_UNCOMPRESSED) throw error("DOCUMENT_TOO_LARGE", "压缩包解压后过大。");
                if (DOCX_MAIN.equals(entry.getName())) {
                    ByteArrayOutputStream buffer = new ByteArrayOutputStream();
                    byte[] chunk = new byte[8192];
                    int read;
                    while ((read = zip.read(chunk)) > 0) {
                        buffer.write(chunk, 0, read);
                        if (buffer.size() > MAX_UNCOMPRESSED) throw error("DOCUMENT_TOO_LARGE", "文档主体过大。");
                    }
                    document = buffer.toByteArray();
                }
            }
        } catch (IOException ex) {
            throw error("DOCUMENT_UNREADABLE", "不是有效的 .docx 文件。");
        }
        if (document == null) throw error("DOCUMENT_UNREADABLE", "缺少 word/document.xml，可能不是 .docx 文件。");
        try {
            DocumentBuilderFactory factory = DocumentBuilderFactory.newInstance();
            factory.setFeature("http://apache.org/xml/features/disallow-doctype-decl", true);
            factory.setFeature("http://xml.org/sax/features/external-general-entities", false);
            factory.setFeature("http://xml.org/sax/features/external-parameter-entities", false);
            factory.setAttribute(XMLConstants.ACCESS_EXTERNAL_DTD, "");
            factory.setAttribute(XMLConstants.ACCESS_EXTERNAL_SCHEMA, "");
            factory.setExpandEntityReferences(false);
            factory.setNamespaceAware(true);
            var root = factory.newDocumentBuilder().parse(new ByteArrayInputStream(document)).getDocumentElement();
            StringBuilder out = new StringBuilder();
            walk(root, out);
            return out.toString();
        } catch (BusinessException ex) {
            throw ex;
        } catch (Exception ex) {
            throw error("DOCUMENT_UNREADABLE", "无法解析 .docx 内容。");
        }
    }

    private static void walk(Node node, StringBuilder out) {
        for (Node child = node.getFirstChild(); child != null; child = child.getNextSibling()) {
            if (child.getNodeType() == Node.TEXT_NODE) {
                out.append(child.getNodeValue());
                continue;
            }
            String name = child.getLocalName() == null ? child.getNodeName() : child.getLocalName();
            switch (name) {
                case "p" -> {
                    walk(child, out);
                    out.append('\n');
                }
                case "t" -> out.append(child.getTextContent());
                case "tab" -> out.append('\t');
                case "br", "cr" -> out.append('\n');
                case "tbl", "tr", "tc" -> {
                    walk(child, out);
                    out.append('\n');
                }
                default -> walk(child, out);
            }
        }
    }

    private static String normalize(String text) {
        String value = text.replace("\r\n", "\n").replace('\r', '\n');
        StringBuilder out = new StringBuilder(value.length());
        int blank = 0;
        for (String line : value.split("\n", -1)) {
            String trimmed = line.stripTrailing();
            if (trimmed.isBlank()) {
                if (++blank > 1) continue;
                out.append('\n');
            } else {
                blank = 0;
                out.append(trimmed).append('\n');
            }
        }
        return out.toString().strip();
    }

    private static BusinessException error(String code, String message) {
        return new BusinessException(HttpStatus.BAD_REQUEST, code, message);
    }
}
