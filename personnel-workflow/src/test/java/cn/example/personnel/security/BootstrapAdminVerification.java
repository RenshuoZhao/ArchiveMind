package cn.example.personnel.security;

import java.sql.DriverManager;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import org.springframework.security.crypto.bcrypt.BCryptPasswordEncoder;

/** Integration helper: only for the test runner's newly created disposable database. */
public final class BootstrapAdminVerification {
    public static void main(String[] args) throws Exception {
        String url=System.getenv("DB_URL"), user=System.getenv("DB_USERNAME"), password=System.getenv("DB_PASSWORD");
        if (url == null || !url.contains("/bootstrap_test_")) throw new IllegalStateException("Refusing non-isolated DB.");
        CountDownLatch ready = new CountDownLatch(2), go = new CountDownLatch(1);
        try (var pool = Executors.newFixedThreadPool(2)) {
            var a = pool.submit(() -> {
                try (var db = DriverManager.getConnection(url, user, password)) {
                    ready.countDown(); go.await();
                    return BootstrapAdmin.createFirstAdmin(db, "fixture_a", "fictional-test-password".toCharArray());
                }
            });
            var b = pool.submit(() -> {
                try (var db = DriverManager.getConnection(url, user, password)) {
                    ready.countDown(); go.await();
                    return BootstrapAdmin.createFirstAdmin(db, "fixture_b", "fictional-test-password".toCharArray());
                }
            });
            if (!ready.await(15, TimeUnit.SECONDS)) throw new AssertionError("connections not ready");
            go.countDown();
            if (a.get() == b.get()) throw new AssertionError("Exactly one bootstrap should succeed.");
        }
        try (var db = DriverManager.getConnection(url, user, password);
             var query = db.prepareStatement("SELECT role,password_hash FROM app_user"); var rs = query.executeQuery()) {
            if (!rs.next() || !"ADMIN".equals(rs.getString(1)) ||
                    !new BCryptPasswordEncoder().matches("fictional-test-password", rs.getString(2)) || rs.next()) {
                throw new AssertionError("Unexpected bootstrap account state.");
            }
            if (BootstrapAdmin.createFirstAdmin(db, "fixture_c", "fictional-test-password".toCharArray()))
                throw new AssertionError("Existing users must block bootstrap.");
        }
        System.out.println("PASS: concurrent first-admin bootstrap creates one BCrypt account and refuses reinitialisation");
    }
}
