package cn.example.personnel.access;

import java.util.Set;
import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;
import static cn.example.personnel.access.AccessPolicy.*;

class AccessPolicyTest {
    private final AccessPolicy policy = new AccessPolicy();
    private final Actor employee = new Actor("employee", Role.EMPLOYEE, 11L, Set.of());
    private final Actor reviewer = new Actor("reviewer", Role.REVIEWER, null, Set.of(11L));

    @Test void employeeCanReadOnlyOwnArchiveAndCannotApprove() {
        assertTrue(policy.allows(employee, Action.READ_ARCHIVE, 11L));
        assertFalse(policy.allows(employee, Action.READ_ARCHIVE, 12L));
        assertFalse(policy.allows(employee, Action.REVIEW_TRANSFER, 11L));
        assertFalse(policy.allows(employee, Action.SEARCH_EMPLOYEES, null));
    }

    @Test void reviewerMustBeExplicitlyAssignedToTarget() {
        assertTrue(policy.allows(reviewer, Action.REVIEW_TRANSFER, 11L));
        assertFalse(policy.allows(reviewer, Action.REVIEW_TRANSFER, 12L));
        assertFalse(policy.allows(reviewer, Action.REVIEW_TRANSFER, null));
        assertFalse(policy.allows(reviewer, Action.MANAGE_ACCOUNTS, 11L));
    }

    @Test void hrCannotManageAccountsAndAnonymousIsDenied() {
        Actor hr = new Actor("hr", Role.HR, null, Set.of());
        assertTrue(policy.allows(hr, Action.SEARCH_EMPLOYEES, null));
        assertFalse(policy.allows(hr, Action.MANAGE_ACCOUNTS, null));
        assertFalse(policy.allows(null, Action.READ_ARCHIVE, 11L));
        assertFalse(policy.allows(employee, null, 11L));
    }

    @Test void onlyHrAndAdminCanApplyReviewedChange() {
        Actor hr = new Actor("hr", Role.HR, null, Set.of());
        Actor admin = new Actor("admin", Role.ADMIN, null, Set.of());
        assertTrue(policy.allows(hr, Action.APPLY_CHANGE, 11L));
        assertTrue(policy.allows(admin, Action.APPLY_CHANGE, 11L));
        // Reviewers decide; they must not change the fact itself.
        assertFalse(policy.allows(reviewer, Action.APPLY_CHANGE, 11L));
        assertFalse(policy.allows(employee, Action.APPLY_CHANGE, 11L));
        // A missing target is denied even for HR and admin.
        assertFalse(policy.allows(hr, Action.APPLY_CHANGE, null));
        assertFalse(policy.allows(admin, Action.APPLY_CHANGE, null));
    }

    @Test void grantsAreDefensivelyCopied() {
        var mutable = new java.util.HashSet<Long>();
        Actor actor = new Actor("reviewer", Role.REVIEWER, null, mutable);
        mutable.add(11L);
        assertFalse(policy.allows(actor, Action.REVIEW_TRANSFER, 11L));
    }
}
