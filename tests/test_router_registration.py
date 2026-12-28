# tests/test_router_registration.py — startup check that every expected router
# actually registered (F-2: a failed register_router() logs loudly then SKIPS,
# so the module's endpoints become honest 404s that look like wrong URLs).
#
# Importing main registers all routers; this test boots that same startup path
# (credential-free: clients degrade to warnings without env) and fails if any
# expected router is missing or None. Runs in the normal backend CI suite.
import pytest

# Routers allowed to be absent. None today: every registration in main.py is
# expected to load. A future genuinely-optional router must be named here with
# its reason, so its absence stays a decision rather than an accident.
OPTIONAL_ROUTERS: set[str] = set()

# loaded_routers keys from main.py's three registration loops at the time of
# writing (noticeboard is the dict key for the notices module). Keep in step
# when routers are added/removed — test_expected_keys_match_module_map pins
# this set to app/module_access.ROUTER_MODULES as a second lock.
EXPECTED_ROUTER_KEYS = {
    # first loop (no explicit prefix)
    "standby", "sheq_inspections", "near_miss", "work_stoppage", "pto", "vfl",
    "pachedu", "safety_complaints", "services", "documents", "document_folders",
    "sops", "photos",
    # second loop (explicit prefix/tags)
    "spares", "daily_reports", "breakdowns", "noticeboard", "availability",
    "employees", "search", "admin", "timesheets", "nec_timesheet_import",
    "artisan_timesheets", "requisitions", "completion_works", "visitor_passes", "holiday_coverage", "staff_requisitions",
    "schedules", "equipment",
    "maintenance", "cmms", "issues", "tools_workspace",
    "tools_workspace_set_types", "drivers", "vehicles", "checklists",
    "leave_plans", "notifications", "emaint_import", "lookup_lists",
    "ppe_order_list", "ppe_budget", "saved_quotations", "employee_import",
    "duty_roster", "standby_rotations", "duty_rotations", "rotation_covers",
    "push", "settings",
    # manager-gated single registration
    "tasks_events",
    # third loop (full prefix declared by the router itself)
    "signatures", "usage", "inventory", "overtime", "ppe", "training",
    "leaves", "compressors", "job_cards", "handover", "compliance",
    "lubrication", "condition_monitoring", "contractors", "production",
    "failure_modes", "competency", "audit", "recently_deleted",
}


def assert_all_expected_routers_loaded(loaded: dict) -> None:
    required = EXPECTED_ROUTER_KEYS - OPTIONAL_ROUTERS
    missing = sorted(required - set(loaded))
    assert not missing, f"routers never registered (skipped in main.py?): {missing}"
    failed = sorted(k for k in required if loaded.get(k) is None)
    assert not failed, f"routers failed to register (see 'Failed to register router' logs): {failed}"
    unexpected = sorted(set(loaded) - EXPECTED_ROUTER_KEYS)
    assert not unexpected, (
        f"loaded_routers has keys not in EXPECTED_ROUTER_KEYS {unexpected} — "
        "add the new router here and to app/module_access.ROUTER_MODULES"
    )


def test_every_expected_router_loaded_at_startup():
    from main import loaded_routers

    assert_all_expected_routers_loaded(loaded_routers)


def test_expected_keys_match_module_map():
    from app.module_access import ROUTER_MODULES

    assert set(ROUTER_MODULES) == EXPECTED_ROUTER_KEYS


def test_check_catches_a_skipped_registration():
    from main import loaded_routers

    skipped = dict(loaded_routers)
    skipped["timesheets"] = None  # register_router failed and was skipped
    with pytest.raises(AssertionError, match="timesheets"):
        assert_all_expected_routers_loaded(skipped)

    dropped = dict(loaded_routers)
    del dropped["leaves"]  # registration line removed/typo'd in main.py
    with pytest.raises(AssertionError, match="leaves"):
        assert_all_expected_routers_loaded(dropped)
