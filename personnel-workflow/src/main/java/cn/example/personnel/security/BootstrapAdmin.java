package cn.example.personnel.security;

import java.io.Console;
import java.nio.charset.StandardCharsets;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.SQLException;
import java.util.Arrays;
import org.springframework.security.crypto.bcrypt.BCryptPasswordEncoder;

/** Interactive, one-time bootstrap for an explicitly configured dedicated demo DB. */
public final class BootstrapAdmin {
    private static final String LOCK = "personnel-demo-admin-bootstrap";
    private BootstrapAdmin() {}

    public static boolean createFirstAdmin(Connection db, String username, char[] password) throws SQLException {
        if (!db.getAutoCommit()) throw new IllegalArgumentException("Bootstrap requires an autocommit connection.");
        if (username == null || !username.matches("[a-zA-Z0-9._-]{3,64}")) throw new IllegalArgumentException("Username must be 3-64 letters, digits, '.', '_' or '-'.");
        int byteLength = new String(password).getBytes(StandardCharsets.UTF_8).length;
        if (password.length < 12 || byteLength > 72) throw new IllegalArgumentException("Password must be at least 12 characters and at most 72 UTF-8 bytes.");
        try (var lock = db.prepareStatement("SELECT GET_LOCK(?, 10)")) {
            lock.setString(1, LOCK);
            try (var result = lock.executeQuery()) { if (!result.next() || result.getInt(1) != 1) throw new SQLException("Could not acquire bootstrap lock."); }
        }
        try {
            try (var count = db.prepareStatement("SELECT COUNT(*) FROM app_user"); var result = count.executeQuery()) {
                if (!result.next() || result.getLong(1) != 0) return false;
            }
            String hash = new BCryptPasswordEncoder().encode(new String(password));
            try (var insert = db.prepareStatement("INSERT INTO app_user(username,password_hash,role,enabled) VALUES (?,?,'ADMIN',1)")) {
                insert.setString(1, username); insert.setString(2, hash); insert.executeUpdate();
            }
            return true;
        } finally {
            try (var release = db.prepareStatement("SELECT RELEASE_LOCK(?)")) { release.setString(1, LOCK); release.executeQuery().close(); }
        }
    }

    public static void main(String[] args) throws Exception {
        if (args.length != 0) throw new IllegalArgumentException("Do not provide credentials via command arguments.");
        Console console = System.console();
        if (console == null) throw new IllegalStateException("Interactive console required.");
        String url = System.getenv("DB_URL"), dbUser = System.getenv("DB_USERNAME"), dbPassword = System.getenv("DB_PASSWORD");
        if (url == null || dbUser == null || dbPassword == null) throw new IllegalStateException("Set DB_URL, DB_USERNAME and DB_PASSWORD explicitly for the dedicated demo database.");
        String username = console.readLine("New administrator username: ");
        char[] password = console.readPassword("New administrator password (at least 12 characters): ");
        char[] confirm = console.readPassword("Confirm password: ");
        try {
            if (password == null || confirm == null || !Arrays.equals(password, confirm)) throw new IllegalArgumentException("Passwords do not match.");
            try (var db = DriverManager.getConnection(url, dbUser, dbPassword)) {
                if (createFirstAdmin(db, username, password)) console.printf("Administrator created.%n");
                else console.printf("No changes: at least one user already exists.%n");
            }
        } finally {
            if (password != null) Arrays.fill(password, '\0');
            if (confirm != null) Arrays.fill(confirm, '\0');
        }
    }
}
