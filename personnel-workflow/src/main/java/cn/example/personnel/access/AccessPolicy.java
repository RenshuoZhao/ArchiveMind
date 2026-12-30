package cn.example.personnel.access;

import java.util.Objects;
import java.util.Set;

/**
 * Authorisation rules for the fictional demo. The HTTP security layer supplies
 * an independently authenticated actor and the employee ID resolved by the server.
 */
public final class AccessPolicy {
    public enum Role { ADMIN, HR, REVIEWER, EMPLOYEE }
    public enum Action {
        MANAGE_ACCOUNTS, MANAGE_ORGANISATION, CREATE_EMPLOYEE, SEARCH_EMPLOYEES,
        READ_ARCHIVE, READ_EVIDENCE, SUBMIT_TRANSFER, REVIEW_TRANSFER, ADD_EVIDENCE, APPLY_CHANGE
    }
    public record Actor(String accountId, Role role, Long employeeId, Set<Long> assignedEmployeeIds) {
        public Actor {
            if (accountId == null || accountId.isBlank()) throw new IllegalArgumentException("accountId required");
            Objects.requireNonNull(role, "role");
            assignedEmployeeIds = Set.copyOf(Objects.requireNonNull(assignedEmployeeIds, "assignedEmployeeIds"));
            if (employeeId != null && employeeId <= 0) throw new IllegalArgumentException("invalid employeeId");
            if (assignedEmployeeIds.stream().anyMatch(id -> id <= 0)) throw new IllegalArgumentException("invalid assignment");
        }
    }

    /** Missing identity, action, target or assignment is denied by default. */
    public boolean allows(Actor actor, Action action, Long targetEmployeeId) {
        if (actor == null || action == null) return false;
        if (Set.of(Action.READ_ARCHIVE, Action.READ_EVIDENCE, Action.SUBMIT_TRANSFER,
                   Action.REVIEW_TRANSFER, Action.ADD_EVIDENCE, Action.APPLY_CHANGE).contains(action)
                && (targetEmployeeId == null || targetEmployeeId <= 0)) return false;
        if (actor.role() == Role.ADMIN) return true;
        if (action == Action.MANAGE_ACCOUNTS || action == Action.MANAGE_ORGANISATION) return false;
        if (actor.role() == Role.HR) return true;
        if (action == Action.CREATE_EMPLOYEE || action == Action.SEARCH_EMPLOYEES) return false;
        return switch (actor.role()) {
            case REVIEWER -> actor.assignedEmployeeIds().contains(targetEmployeeId)
                    && Set.of(Action.READ_ARCHIVE, Action.READ_EVIDENCE, Action.REVIEW_TRANSFER).contains(action);
            case EMPLOYEE -> targetEmployeeId.equals(actor.employeeId())
                    && Set.of(Action.READ_ARCHIVE, Action.SUBMIT_TRANSFER).contains(action);
            default -> false;
        };
    }
}
