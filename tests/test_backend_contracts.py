import ast
import re
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
SERVICE_ROOT = ROOT / "services"
EXPECTED_SERVICES = {
    "accounts_service",
    "academics_service",
    "activities_service",
    "attendance_service",
    "auth_service",
    "barter_service",
    "billing_service",
    "communication_service",
    "leave_service",
    "marks_service",
    "media_service",
    "notifications_service",
    "people_service",
    "reports_service",
    "schools_service",
    "support_service",
    "timetable_service",
    "transport_service",
    "website_service",
}


class BackendContractTests(unittest.TestCase):
    def test_entire_backend_python_source_compiles(self):
        actual_services = {
            path.name for path in SERVICE_ROOT.iterdir() if path.is_dir()
        }
        self.assertEqual(EXPECTED_SERVICES, actual_services)

        python_files = [
            *ROOT.glob("gateway/*.py"),
            *ROOT.glob("common/*.py"),
            *SERVICE_ROOT.glob("*/*.py"),
        ]
        self.assertGreater(len(python_files), 50)
        for source_file in python_files:
            with self.subTest(file=source_file.relative_to(ROOT)):
                source = source_file.read_text(encoding="utf-8")
                compile(source, str(source_file), "exec")

        for service_name in sorted(EXPECTED_SERVICES):
            service_dir = SERVICE_ROOT / service_name
            main_source = (service_dir / "main.py").read_text(encoding="utf-8")
            self.assertIn("FastAPI(", main_source)
            self.assertIn('def health(', main_source)

    def test_every_service_has_runtime_and_router_contracts(self):
        for service_name in sorted(EXPECTED_SERVICES):
            service_dir = SERVICE_ROOT / service_name
            with self.subTest(service=service_name):
                self.assertTrue((service_dir / "Dockerfile").is_file())
                self.assertTrue((service_dir / "requirements.txt").is_file())

                router_path = service_dir / "router.py"
                router_source = router_path.read_text(encoding="utf-8")
                router_tree = ast.parse(router_source)
                self.assertIn("APIRouter", router_source)
                route_count = sum(
                    1
                    for node in ast.walk(router_tree)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "router"
                    and node.func.attr in {
                        "get",
                        "post",
                        "put",
                        "patch",
                        "delete",
                        "api_route",
                    }
                )
                self.assertGreater(
                    route_count,
                    0,
                    f"{service_name} router has no HTTP endpoints",
                )

    def test_every_service_enables_gzip_compression(self):
        for service_name in sorted(EXPECTED_SERVICES):
            main_source = (
                SERVICE_ROOT / service_name / "main.py"
            ).read_text(encoding="utf-8")
            tree = ast.parse(main_source)
            gzip_middleware_imported = any(
                isinstance(node, ast.ImportFrom)
                and node.module == "fastapi.middleware.gzip"
                and any(alias.name == "GZipMiddleware" for alias in node.names)
                for node in ast.walk(tree)
            )
            gzip_middleware_configured = any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "app"
                and node.func.attr == "add_middleware"
                and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == "GZipMiddleware"
                and any(
                    keyword.arg == "minimum_size"
                    and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value == 500
                    for keyword in node.keywords
                )
                for node in ast.walk(tree)
            )

            with self.subTest(service=service_name):
                self.assertTrue(
                    gzip_middleware_imported,
                    "main.py must import FastAPI's GZipMiddleware",
                )
                self.assertTrue(
                    gzip_middleware_configured,
                    "app must enable GZipMiddleware with minimum_size=500",
                )

    def test_shared_models_define_database_tables(self):
        source = (ROOT / "common" / "models.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        table_names = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for statement in node.body:
                if (
                    isinstance(statement, ast.Assign)
                    and any(
                        isinstance(target, ast.Name)
                        and target.id == "__tablename__"
                        for target in statement.targets
                    )
                    and isinstance(statement.value, ast.Constant)
                ):
                    table_names.append(statement.value.value)
        self.assertGreaterEqual(len(table_names), 25)
        self.assertEqual(len(table_names), len(set(table_names)))
        for table_name in table_names:
            with self.subTest(table=table_name):
                self.assertRegex(table_name, r"^[a-z][a-z0-9_]+$")

    def test_gateway_routes_cover_all_services(self):
        source = (ROOT / "gateway" / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        route_map = None
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "ROUTE_MAP":
                        route_map = ast.literal_eval(node.value)
        self.assertIsNotNone(route_map)
        expected_keys = {
            "auth",
            "schools",
            "classes",
            "subjects",
            "periods",
            "holidays",
            "academic-years",
            "academic-periods",
            "academic-events",
            "examination-types",
            "grade-scales",
            "grade-levels",
            "examinations",
            "sessions",
            "promotions",
            "results",
            "teachers",
            "teacher-responsibilities",
            "teacher-permissions",
            "staff",
            "students",
            "timetable",
            "routes",
            "broadcasts",
            "media",
            "website",
            "public",
            "support",
        }
        self.assertTrue(expected_keys.issubset(route_map))

    def test_public_builder_lookup_only_exposes_published_sites(self):
        router = (
            ROOT / "services" / "website_service" / "router.py"
        ).read_text(encoding="utf-8")
        repository = (
            ROOT / "services" / "website_service" / "repository.py"
        ).read_text(encoding="utf-8")
        self.assertIn('"/by-name/{school_name}"', router)
        self.assertIn("find_published_site_by_slug", router)
        self.assertIn("def find_published_site_by_slug", repository)
        self.assertIn("WebsiteBuilderSite.published.is_not(None)", repository)

    def test_builder_saves_a_draft_and_publishes_a_snapshot(self):
        model = (ROOT / "common" / "models.py").read_text(encoding="utf-8")
        self.assertIn("class WebsiteBuilderSite", model)
        self.assertIn("__tablename__ = \"website_builder_sites\"", model)
        self.assertIn("published_at = Column(DateTime)", model)
        schema = (
            ROOT / "services" / "website_service" / "schemas.py"
        ).read_text(encoding="utf-8")
        router = (
            ROOT / "services" / "website_service" / "router.py"
        ).read_text(encoding="utf-8")
        repository = (
            ROOT / "services" / "website_service" / "repository.py"
        ).read_text(encoding="utf-8")
        migration = (ROOT / "db-migrations.sql").read_text(encoding="utf-8")
        self.assertIn("class WebsiteBuilderContent", schema)
        self.assertIn('@router.put("/builder/draft", response_model=WebsiteBuilderState)', router)
        self.assertIn('@router.post("/builder/publish", response_model=PublishedWebsite)', router)
        self.assertIn('@router.get("/{school_id}"', router)
        self.assertIn('scoped_school_id: int = Depends(require_feature("website_enabled"))', router)
        self.assertIn("published: dict[str, Any] | None = None", schema)
        self.assertIn('@router.get("/queries", response_model=list[WebsiteQueryRead])', router)
        self.assertIn('@public_router.post("/{school_id}/queries"', router)
        self.assertIn("class WebsiteQuery(AuditColumnsMixin, Base)", model)
        self.assertIn("__tablename__ = \"website_queries\"", model)
        self.assertIn("CREATE TABLE IF NOT EXISTS schoolers.website_queries", migration)
        self.assertIn("site.published = deepcopy(site.draft)", repository)
        self.assertIn("DROP TABLE IF EXISTS schoolers.website_settings CASCADE", migration)
        self.assertIn("CREATE TABLE IF NOT EXISTS schoolers.website_builder_sites", migration)

    def test_forgot_password_reset_requires_emailed_token_and_never_returns_it(self):
        schema = (
            ROOT / "services" / "auth_service" / "schemas.py"
        ).read_text(encoding="utf-8")
        router = (
            ROOT / "services" / "auth_service" / "router.py"
        ).read_text(encoding="utf-8")
        service = (
            ROOT / "services" / "auth_service" / "service.py"
        ).read_text(encoding="utf-8")
        self.assertIn("otp: str = Field(min_length=6, max_length=6)", schema)
        self.assertIn('"/forgot-password/verify"', router)
        self.assertIn('"/forgot-password/reset"', router)
        self.assertIn(
            "forgot_password_reset(db, payload.identifier, payload.otp, payload.new_password)",
            router,
        )
        self.assertIn("_issue_reset_token", service)
        self.assertIn("_deliver_reset_token", service)
        self.assertIn("send_email", service)
        self.assertIn("password_reset_token", service)
        self.assertIn('"reset_token": None', router)

    def test_timetable_entry_contract_contains_school_and_audit_fields(self):
        model = (ROOT / "common" / "models.py").read_text(encoding="utf-8")
        schema = (
            ROOT / "services" / "timetable_service" / "schemas.py"
        ).read_text(encoding="utf-8")
        router = (
            ROOT / "services" / "timetable_service" / "router.py"
        ).read_text(encoding="utf-8")
        for field in (
            "school_id",
            "period_start_time",
            "period_end_time",
            "created_on",
            "created_by",
        ):
            self.assertIn(field, model)
            self.assertIn(field, schema)
        self.assertIn('"/entry/{entry_id}"', router)
        self.assertRegex(router, r'methods=\["POST", "PUT", "PATCH"\]')

    def test_broadcast_contract_contains_sender_role_and_timestamp(self):
        schema = (
            ROOT / "services" / "communication_service" / "schemas.py"
        ).read_text(encoding="utf-8")
        for field in ("role_name", "sender_name", "created_at"):
            self.assertIn(field, schema)
        self.assertIn("class BroadcastUpdate", schema)

    def test_broadcast_contract_supports_route_scope(self):
        model = (ROOT / "common" / "models.py").read_text(encoding="utf-8")
        enums = (ROOT / "common" / "enums.py").read_text(encoding="utf-8")
        schema = (
            ROOT / "services" / "communication_service" / "schemas.py"
        ).read_text(encoding="utf-8")
        repository = (
            ROOT / "services" / "communication_service" / "repository.py"
        ).read_text(encoding="utf-8")
        migrations = (ROOT / "db-migrations.sql").read_text(encoding="utf-8")
        for source in (model, schema, repository):
            self.assertIn("route_id", source)
        for source in (enums, schema, repository):
            self.assertIn('"route"', source)
        self.assertIn("broadcasts_route_id_fkey", migrations)
        self.assertIn("route_id INTEGER", migrations)
        self.assertIn("'route'", migrations)

    def test_route_student_contract_supports_stop_point(self):
        """Assigning a student to a route can record their stop point."""
        model = (ROOT / "common" / "models.py").read_text(encoding="utf-8")
        schema = (
            ROOT / "services" / "transport_service" / "schemas.py"
        ).read_text(encoding="utf-8")
        router = (
            ROOT / "services" / "transport_service" / "router.py"
        ).read_text(encoding="utf-8")
        repository = (
            ROOT / "services" / "transport_service" / "repository.py"
        ).read_text(encoding="utf-8")
        migrations = (ROOT / "db-migrations.sql").read_text(encoding="utf-8")
        for field in ("pickup_stop_id", "drop_stop_id"):
            self.assertIn(field, model)
            self.assertIn(field, schema)
            self.assertIn(field, repository)
        self.assertIn('ForeignKey("route_stops.stop_id", ondelete="SET NULL")', model)
        self.assertIn("class RouteStudentAssign", schema)
        self.assertIn("pickup_stop_name", schema)
        self.assertIn("drop_stop_name", schema)
        self.assertIn("photo_url", schema)
        self.assertIn("parent_name", schema)
        self.assertIn("class_name", schema)
        self.assertIn("RouteStudentAssign | None = None", router)
        self.assertIn("_validate_route_stop", repository)
        self.assertIn("Stop point is not on this route", repository)
        self.assertIn("ADD COLUMN IF NOT EXISTS pickup_stop_id", migrations)
        self.assertIn("ADD COLUMN IF NOT EXISTS drop_stop_id", migrations)

    def test_marks_service_contract_supports_class_grade_and_teacher_scope(self):
        router_path = ROOT / "services" / "marks_service" / "router.py"
        repository_path = ROOT / "services" / "marks_service" / "repository.py"
        schema_path = ROOT / "services" / "marks_service" / "schemas.py"
        model_path = ROOT / "common" / "models.py"
        router = router_path.read_text(encoding="utf-8")
        repository = repository_path.read_text(encoding="utf-8")
        schema = schema_path.read_text(encoding="utf-8")
        model = model_path.read_text(encoding="utf-8")

        # Reading surface: teacher-scoped class marks plus per-student marks.
        self.assertIn('"/class/{class_id}"', router)
        self.assertIn('"/student/{student_id}"', router)
        self.assertIn("get_subject_ids_for_class", repository)
        self.assertIn("get_for_class", repository)
        self.assertIn('require_role("teacher", "admin")', router)

        # Writing surface: upsert that only a teacher of the subject may use.
        self.assertIn('"/{student_id}/{subject_id}"', router)
        self.assertIn("@router.put(", router)
        self.assertIn("teacher_can_grade", repository)
        self.assertIn("upsert_mark", repository)

        # Legacy PUT has no examination context: the caller must name the term
        # explicitly. Phase 4 splits identity into two partial uniques (legacy
        # vs session rows) plus a payload-coherence check.
        self.assertIn("class MarkUpsert(BaseModel):\n    # Legacy PUT has no examination context", schema)
        self.assertIn("    term: str\n", schema)
        self.assertNotIn('term: str = "Term 1"', schema)
        self.assertIn("ge=0, le=100", schema)
        self.assertIn('"marks_legacy_unique"', model)
        self.assertIn('"marks_session_unique"', model)
        self.assertIn("marks_payload_coherence", model)
        self.assertIn("examination_session_id IS NULL", model)

    def test_parent_reads_are_scoped_to_own_children(self):
        """Parents must not read other families' marks/attendance/children."""
        marks_router = (ROOT / "services" / "marks_service" / "router.py").read_text(encoding="utf-8")
        attendance_router = (ROOT / "services" / "attendance_service" / "router.py").read_text(encoding="utf-8")
        people_router = (ROOT / "services" / "people_service" / "router.py").read_text(encoding="utf-8")

        for name, router in (("marks", marks_router), ("attendance", attendance_router)):
            self.assertIn("is_parent_of", router, f"{name} router lacks parent scoping")
            self.assertIn('current_user.role == "parent"', router, f"{name} router lacks parent branch")

        # Parent-facing children listing must bind the id to the caller.
        self.assertIn("parent_id = current_user.linked_person_id", people_router)

    def test_marks_audit_columns_and_scope_helpers_contract(self):
        """Admin edits must be auditable and reads scoped per role."""
        model = (ROOT / "common" / "models.py").read_text(encoding="utf-8")
        schema = (ROOT / "services" / "marks_service" / "schemas.py").read_text(encoding="utf-8")
        router = (ROOT / "services" / "marks_service" / "router.py").read_text(encoding="utf-8")
        repository = (ROOT / "services" / "marks_service" / "repository.py").read_text(encoding="utf-8")

        # Admins have no teacher row, so the acting user id is stored separately.
        for source in (model, schema, repository, router):
            self.assertIn("updated_by_user", source)
        self.assertIn("updated_by_user=current_user.user_id", router)

        # Existence + per-role scope helpers used by the read/write guards.
        for helper in ("subject_exists", "student_in_school", "teacher_teaches_student"):
            self.assertIn(helper, repository)
            self.assertIn(helper, router)
        self.assertIn("NotFoundError", router)
        self.assertIn('current_user.role == "teacher"', router)

        # Phase 0 existence-oracle fix: the marks router must not run an
        # unscoped existence probe before the school/role checks, or unknown
        # ids (404) become distinguishable from out-of-school ids (403).
        # The helper stays in the repository (other callers use it); the
        # router reaches it through scoped checks only.
        self.assertIn("student_exists", repository)
        self.assertNotIn("repo.student_exists", router)

        # Phase 0 master read-only access: reads name the school explicitly,
        # writes stay teacher/admin-only.
        self.assertIn('"master"', router)
        self.assertIn("Master access requires an explicit school_id", router)
        put_decorator = router.split("def upsert_mark")[0].rsplit("@router.put(", 1)[1]
        self.assertNotIn("master", put_decorator)

    def test_attendance_status_and_teacher_scope_contract(self):
        schema = (ROOT / "services" / "attendance_service" / "schemas.py").read_text(encoding="utf-8")
        router = (ROOT / "services" / "attendance_service" / "router.py").read_text(encoding="utf-8")
        repository = (ROOT / "services" / "attendance_service" / "repository.py").read_text(encoding="utf-8")

        # Only the two canonical statuses may be persisted.
        self.assertIn('Literal["Present", "Absent"]', schema)

        for helper in ("student_exists", "student_in_school", "teacher_teaches_student"):
            self.assertIn(helper, repository)
            self.assertIn(helper, router)
        self.assertIn("NotFoundError", router)
        self.assertIn('current_user.role == "teacher"', router)

    def test_parent_children_endpoints_contract(self):
        router = (ROOT / "services" / "people_service" / "router.py").read_text(encoding="utf-8")
        repository = (ROOT / "services" / "people_service" / "repository.py").read_text(encoding="utf-8")

        # Self-service route for the logged-in parent...
        self.assertIn('"/parents/me/children"', router)
        self.assertIn('require_role("parent")', router)
        # ...plus the school-scoped lookup used by admins.
        self.assertIn("get_parent", repository)
        self.assertIn("children_of_parent", repository)
        self.assertIn("get_parent(db, school_id, parent_id)", router)

    def test_timetable_writes_are_admin_only(self):
        router_path = ROOT / "services" / "timetable_service" / "router.py"
        router = router_path.read_text(encoding="utf-8")
        writes = (
            'router.post("/class/{class_id}/period"',
            'router.api_route(',
            'router.patch("/entry/{entry_id}/clear-override"',
            'router.delete("/entry/{entry_id}"',
            'router.delete("/class/{class_id}/schedule"',
            'router.post("/class/{class_id}/copy-from/{source_class_id}"',
        )
        for marker in writes:
            self.assertIn(marker, router)
        # Every write endpoint must be admin-only — no teacher-grade writes.
        self.assertEqual(router.count('require_role("admin")'), len(writes))
        self.assertNotIn('require_role("teacher", "admin")', router)
        # Reads stay open to parents, teachers, and admins: the class list, the
        # class week view, the effective single-date schedule, and the
        # single-entry lookup.
        reads = (
            'router.get("/class/{class_id}"',
            'router.get("/class/{class_id}/week"',
            'router.get("/class/{class_id}/day"',
            'router.get("/entry/{entry_id}"',
        )
        for marker in reads:
            self.assertIn(marker, router)
        self.assertEqual(router.count('require_role("parent", "teacher", "admin")'), len(reads))

    def test_migrations_cover_current_schema_changes(self):
        migrations = (ROOT / "db-migrations.sql").read_text(encoding="utf-8")
        required_fragments = (
            "timetable_entries",
            "school_id INTEGER",
            "period_start_time TIME",
            "period_end_time TIME",
            "created_on TIMESTAMP",
            "created_by INTEGER",
            "broadcasts_set_created_at_ist",
            "period_time TYPE VARCHAR(31)",
            "updated_by_user",
            "support_tickets",
            "support_ticket_messages",
            "schoolers.users",
            "email VARCHAR(255)",
            "trip_type TO direction",
            "vehicle_number TO vehicle",
            "cancelled_reason TO cancellation_reason",
            "schoolers.trip_students",
            "schoolers.trip_stop_progress",
            "CONSTRAINT trip_stop_progress_trip_stop_unique UNIQUE (trip_id, stop_id)",
            "scheduled_start VARCHAR(15)",
            "scheduled_end VARCHAR(15)",
            "is_rider BOOLEAN NOT NULL DEFAULT true",
            "scheduled_stop_id INTEGER",
            "scheduled_time VARCHAR(15)",
        )
        for fragment in required_fragments:
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, migrations)

    def test_parent_communication_tables_are_in_both_migration_files(self):
        """Fresh DB setup must not skip the parent communication tables.

        Databases provisioned before these statements were added returned 500s
        (undefined broadcasts.title, missing parent_notifications). Keep the
        consolidated migration and the standalone repair file in sync.
        """
        consolidated = (ROOT / "db-migrations.sql").read_text(encoding="utf-8")
        standalone = (ROOT / "db-migration-parent-communication.sql").read_text(
            encoding="utf-8"
        )
        required_fragments = (
            "CREATE TABLE IF NOT EXISTS schoolers.academic_years",
            "CREATE TABLE IF NOT EXISTS schoolers.grade_scales",
            "CREATE TABLE IF NOT EXISTS schoolers.grade_levels",
            "ADD COLUMN IF NOT EXISTS student_id INTEGER",
            "ADD COLUMN IF NOT EXISTS title VARCHAR(200)",
            "CREATE TABLE IF NOT EXISTS schoolers.parent_notifications",
            "CREATE TABLE IF NOT EXISTS schoolers.parent_notification_deliveries",
            "CREATE TABLE IF NOT EXISTS schoolers.parent_notification_preferences",
            "CREATE TABLE IF NOT EXISTS schoolers.announcement_acknowledgements",
            "CREATE TABLE IF NOT EXISTS schoolers.broadcast_attachments",
        )
        for fragment in required_fragments:
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, consolidated)
                self.assertIn(fragment, standalone)

    def test_barter_marketplace_tables_are_in_both_migration_files(self):
        """The parent barter marketplace must exist in fresh and repaired DBs."""
        consolidated = (ROOT / "db-migrations.sql").read_text(encoding="utf-8")
        standalone = (ROOT / "db-migration-parent-barter.sql").read_text(encoding="utf-8")
        required_fragments = (
            "ADD COLUMN IF NOT EXISTS seller_user_id INTEGER",
            "ADD COLUMN IF NOT EXISTS status VARCHAR(12) NOT NULL DEFAULT 'active'",
            "ALTER TABLE schoolers.barter_listings ADD PRIMARY KEY (listing_id)",
            "CREATE TABLE IF NOT EXISTS schoolers.barter_requests",
            "CREATE TABLE IF NOT EXISTS schoolers.barter_transactions",
            "CREATE TABLE IF NOT EXISTS schoolers.barter_favourites",
            "CREATE TABLE IF NOT EXISTS schoolers.barter_images",
            "CREATE TABLE IF NOT EXISTS schoolers.barter_inquiries",
            "CREATE TABLE IF NOT EXISTS schoolers.barter_reports",
            "barter_favourites_user_listing_unique UNIQUE (user_id, listing_id)",
            "idx_barter_requests_one_accepted",
            "idx_barter_requests_one_accepted_offer",
            "'/api/v1/barter/images/' || image_id::text",
        )
        for fragment in required_fragments:
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, consolidated)
                self.assertIn(fragment, standalone)
        for migration in (consolidated, standalone):
            # INTEGER SERIAL is invalid Postgres and silently broke fresh runs.
            self.assertNotIn("INTEGER SERIAL", migration)

        router = (ROOT / "services" / "barter_service" / "router.py").read_text(encoding="utf-8")
        self.assertIn('require_role("parent")', router)
        self.assertIn("require_school_scope", router)
        for route in (
            '"/listings"', '"/my-listings"', '"/summary"', '"/requests"',
            '"/transactions"', '"/favourites"', '"/images"', '"/inquiries"',
            '"/reports"',
        ):
            self.assertIn(route, router)

        # Uploaded photos must survive a container rebuild: the barter service
        # owns a named volume mounted at the same path it stores files under.
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("barter_media:/srv/barter-media", compose)
        self.assertIn("UPLOAD_LOCAL_PATH: /srv/barter-media", compose)
        compose_config = yaml.safe_load(compose)
        self.assertIn("barter_media", compose_config.get("volumes", {}))

    def test_barter_review_hardening_contract(self):
        """Second review round: schema, migration, router and scope guards.

        These are cheap source-level checks for defects that unit tests against
        SQLite cannot see (Postgres constraints, HTTP response headers, and
        FastAPI response-model fields).
        """
        models = (ROOT / "common" / "models.py").read_text(encoding="utf-8")
        tree = ast.parse(models)
        set_null_columns = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
                continue
            if getattr(node.value.func, "id", None) != "Column":
                continue
            segment = ast.get_source_segment(models, node.value) or ""
            if "SET NULL" in segment:
                set_null_columns.append(segment)
        self.assertTrue(set_null_columns)
        for segment in set_null_columns:
            self.assertNotIn("nullable=False", segment)
        self.assertIn("idx_barter_requests_one_active", models)

        for path in ("db-migration-parent-barter.sql", "db-migrations.sql"):
            migration = (ROOT / path).read_text(encoding="utf-8")
            for fragment in (
                "WITH cleaned_prices AS (",
                "amount_text ~ '^[0-9]+(\\.[0-9]{1,2})?$'",
                "THEN amount_text::numeric",
                "valid_prices.amount <= 9999999999.99",
                "ALTER COLUMN requester_user_id DROP NOT NULL",
                "ALTER COLUMN buyer_id DROP NOT NULL",
                "ALTER COLUMN reporter_user_id DROP NOT NULL",
                "idx_barter_requests_one_active",
                "status IN ('pending', 'countered', 'accepted')",
                "keeper.status = 'accepted'",
                "OR keeper.request_id > duplicate.request_id",
            ):
                with self.subTest(migration=path, fragment=fragment):
                    self.assertIn(fragment, migration)

        schemas = (ROOT / "services" / "barter_service" / "schemas.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("def _parse_price_amount", schemas)
        self.assertIn("_PRICE_PREFIX_RE", schemas)
        self.assertIn("_reject_explicit_nulls", schemas)
        favourite = schemas.split("class FavouriteRead", 1)[1]
        for field in ("seller_name:", "is_own:", "images:"):
            self.assertIn(field, favourite)

        router = (ROOT / "services" / "barter_service" / "router.py").read_text(
            encoding="utf-8"
        )
        for route in ("/categories", "/conditions", "/listing-types", "/request-types"):
            handler = router.split(f'@router.get("{route}")', 1)[1].split("@router", 1)[0]
            self.assertIn("= PARENT", handler, f"{route} must require a parent token")
        for header in ('"Cache-Control": "no-store"', '"X-Content-Type-Options": "nosniff"'):
            self.assertIn(header, router)
        self.assertIn("sandbox", router)

        communication = (ROOT / "db-migration-parent-communication.sql").read_text(
            encoding="utf-8"
        )
        migrations = (ROOT / "db-migrations.sql").read_text(encoding="utf-8")
        for sql in (communication, migrations):
            self.assertIn("'announcement', 'events')", sql)
            self.assertIn("DROP CONSTRAINT parent_notifications_category_check", sql)
        self.assertIn("'announcement', 'events')", models)

        repository = (ROOT / "services" / "communication_service" / "repository.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("if student_id is not None", repository)
        self.assertNotIn(") if student_id else None", repository)

    def test_barter_third_round_review_contract(self):
        """Price range, counteroffer acceptance and verified-seller guards."""
        schemas = (ROOT / "services" / "barter_service" / "schemas.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('MAX_PRICE_AMOUNT = Decimal("9999999999.99")', schemas)
        self.assertIn("def _price_in_range", schemas)

        repository = (ROOT / "services" / "barter_service" / "repository.py").read_text(
            encoding="utf-8"
        )
        owner_fn = repository.split("def _owner_user_id(", 1)[1].split("\ndef ", 1)[0]
        self.assertNotIn("Parent.name == listing.listed_by", owner_fn)
        self.assertIn("Listing owner is not verified", owner_fn)

        accept = repository.split('if action == "accept":', 1)[1].split("elif action in", 1)[0]
        self.assertIn('row.status == "countered"', accept)
        self.assertIn("Only the requester can accept a counteroffer", accept)
        self.assertIn("Only the listing owner can accept a pending request", accept)

        rate = repository.split("def _check_inquiry_rate(", 1)[1].split("\ndef ", 1)[0]
        self.assertNotIn("_lock(", rate)
        self.assertIn("Callers lock the sender", rate)
        reply = repository.split("def reply_inquiry(", 1)[1].split("\ndef ", 1)[0]
        self.assertLess(
            reply.index("_lock_inquiry_sender"), reply.index("_inquiry_row(")
        )
        images = repository.split("def save_images(", 1)[1].split("\ndef ", 1)[0]
        self.assertEqual(images.count("db.commit()"), 1)
        self.assertEqual(images.count("db.flush()"), 1)

    def test_academic_calendar_endpoints_and_migration_contract(self):
        """Phase 1: years/periods/events are school-scoped with admin writes."""
        router = (ROOT / "services" / "academics_service" / "router.py").read_text(encoding="utf-8")
        for route in ("/academic-years", "/academic-periods", "/academic-events"):
            self.assertIn(f'"{route}"', router)
        # Writes are admin-only; reads include parent/teacher/admin.
        self.assertIn('require_role("admin")', router)
        self.assertIn('require_role("parent", "teacher", "admin")', router)
        self.assertIn("require_school_scope", router)
        # Years/periods deactivate instead of deleting; only events delete.
        deletes = re.findall(r'@router\.delete\("([^"]+)"', router)
        self.assertIn("/academic-events/{event_id}", deletes)
        for path in deletes:
            self.assertFalse(
                path.startswith("/academic-years/") or path.startswith("/academic-periods/"),
                f"unexpected delete route {path}: years/periods deactivate, never delete",
            )
        # The migration is a separate idempotent file (repo convention).
        migration = (ROOT / "db-migration-academic-calendar.sql").read_text(encoding="utf-8")
        for fragment in (
            "academic_years",
            "academic_periods",
            "academic_events",
            "IF NOT EXISTS",
            "event_type IN ('exam_period', 'revision', 'result_date', 'other')",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, migration)

    def test_examination_setup_endpoints_and_migration_contract(self):
        """Phase 2: marking setting, types, and versioned scales are scoped."""
        academics_router = (ROOT / "services" / "academics_service" / "router.py").read_text(
            encoding="utf-8"
        )
        schools_router = (ROOT / "services" / "schools_service" / "router.py").read_text(
            encoding="utf-8"
        )
        for route in (
            "/examination-types",
            "/grade-scales",
            "/grade-scales/{scale_id}/new-version",
            "/grade-levels/{level_id}",
        ):
            self.assertIn(f'"{route}"', academics_router)
        self.assertIn('"/{school_id}/marking-system"', schools_router)
        self.assertIn('require_role("master", "admin")', schools_router)
        # The generic school update cannot smuggle the setting: only the
        # dedicated marking-system endpoint carries it.
        schemas_src = (ROOT / "services" / "schools_service" / "schemas.py").read_text(
            encoding="utf-8"
        )
        update_body = schemas_src.split("class SchoolUpdate", 1)[1].split("\n\nclass ", 1)[0]
        self.assertNotIn("marking_system", update_body)
        migration = (ROOT / "db-migration-examination-setup.sql").read_text(encoding="utf-8")
        for fragment in (
            "marking_system",
            "examination_types",
            "grade_scales",
            "grade_levels",
            "IF NOT EXISTS",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, migration)

    def test_examination_scheduling_endpoints_and_migration_contract(self):
        """Phase 3: sessions are the scheduling source of truth with versions."""
        router = (ROOT / "services" / "academics_service" / "router.py").read_text(
            encoding="utf-8"
        )
        for route in (
            '"/examinations"',
            '"/examinations/timetable"',
            '"/examinations/{exam_id}/publish"',
            '"/examinations/{exam_id}/cancel"',
            '"/examinations/{exam_id}/sessions"',
            '"/sessions/{session_id}"',
            '"/sessions/{session_id}/complete"',
            '"/sessions/{session_id}/versions"',
        ):
            self.assertIn(route, router)
        # Timetable is defined before the {exam_id} capture route.
        self.assertLess(
            router.index('"/examinations/timetable"'),
            router.index('"/examinations/{exam_id}"'),
        )
        # Published-schedule writes are admin-only; reads include all roles.
        self.assertIn('require_role("parent", "teacher", "admin")', router)
        migration = (ROOT / "db-migration-examinations.sql").read_text(encoding="utf-8")
        for fragment in (
            "examinations",
            "examination_sessions",
            "examination_session_versions",
            "IF NOT EXISTS",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, migration)

    def test_marks_lifecycle_endpoints_and_migration_contract(self):
        """Phase 4: session lifecycle, corrections, and bulk pipeline exist."""
        router = (ROOT / "services" / "marks_service" / "router.py").read_text(
            encoding="utf-8"
        )
        for route in (
            '"/session-marks"',
            '"/sessions/{session_id}/submit"',
            '"/sessions/{session_id}/publish"',
            '"/withhold"',
            '"/unwithhold"',
            '"/{mark_id}/correct"',
            '"/import/template"',
            '"/import"',
            '"/import/{batch_id}/commit"',
            '"/export"',
        ):
            self.assertIn(route, router)
        migration = (ROOT / "db-migration-marks-lifecycle.sql").read_text(encoding="utf-8")
        for fragment in (
            "marks_legacy_unique",
            "marks_session_unique",
            "marks_payload_coherence",
            "mark_corrections",
            "mark_import_batches",
            "mark_import_rows",
            "WHERE examination_session_id IS NULL",
            "IF NOT EXISTS",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, migration)

    def test_promotion_enrollment_endpoints_and_migration_contract(self):
        """Phase 5: preview/commit promotion, offerings, enrollment reads."""
        people_router = (ROOT / "services" / "people_service" / "router.py").read_text(
            encoding="utf-8"
        )
        academics_router = (ROOT / "services" / "academics_service" / "router.py").read_text(
            encoding="utf-8"
        )
        for route in (
            '"/promotions/preview"',
            '"/promotions/commit"',
            '"/promotions/batches"',
            '"/students/{student_id}/subjects"',
        ):
            self.assertIn(route, people_router)
        for route in ('"/classes/{class_id}/subjects"',):
            self.assertIn(route, academics_router)
        migration = (ROOT / "db-migration-enrollment-promotion.sql").read_text(encoding="utf-8")
        for fragment in (
            "promotion_batches",
            "class_enrollments",
            "class_enrollments_active_unique",
            "class_subjects",
            "student_subjects",
            "IF NOT EXISTS",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, migration)

    def test_results_endpoints_contract(self):
        """Phase 6: published-only aggregated reads with uniform scoping."""
        router = (ROOT / "services" / "marks_service" / "router.py").read_text(
            encoding="utf-8"
        )
        for route in (
            '"/results/student/{student_id}"',
            '"/results/examination/{exam_id}"',
        ):
            self.assertIn(route, router)
        self.assertIn("published_only=True", router)

    def test_rollout_flag_contract(self):
        """B1: new examination endpoints honor the flag; legacy marks do not."""
        for service in ("academics_service", "marks_service", "people_service",
                        "schools_service"):
            router = (ROOT / "services" / service / "router.py").read_text(encoding="utf-8")
            self.assertIn("require_examinations_enabled", router,
                          f"{service} never enforces the rollout flag")
        schools_router = (ROOT / "services" / "schools_service" / "router.py").read_text(
            encoding="utf-8")
        self.assertIn('"/{school_id}/marking-system"', schools_router)
        # Flipping flags and switching marking systems are privileged:
        # master-only features endpoint, master/admin-only marking switch.
        features_start = schools_router.rindex("@router.patch(", 0,
                                                 schools_router.index("def update_features"))
        self.assertIn('require_role("master")', schools_router[features_start:features_start + 400])
        # Legacy marks reads/writes predate the examination framework and must
        # keep working when the rollout flag is off. Their existing authority
        # checks are unchanged; only the new examination endpoints read it.
        marks_router = (ROOT / "services" / "marks_service" / "router.py").read_text(
            encoding="utf-8"
        )
        legacy_section = marks_router.split("# ---- Session marks lifecycle")[0]
        for func in ("def get_student_marks", "def get_class_marks", "def upsert_mark"):
            body = legacy_section.split(func, 1)[1].split("\n\n\n", 1)[0]
            with self.subTest(func=func):
                self.assertIn('if current_user.role == "teacher":', body)
                self.assertNotIn("require_examinations_enabled(", body)
        teacher_exams = legacy_section.split("def get_teacher_examinations", 1)[1]
        teacher_exams = teacher_exams.split("\n\n\n", 1)[0]
        self.assertIn("require_examinations_enabled(", teacher_exams)
        schemas_src = (ROOT / "services" / "schools_service" / "schemas.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("examinations_enabled", schemas_src)
        # The flag must be visible on reads, not just accepted on writes:
        # pilot debugging once showed a flip persisting while GET responses
        # omitted the field.
        read_block = schemas_src.split("class SchoolRead", 1)[1].split("\n\nclass ", 1)[0]
        self.assertIn("examinations_enabled", read_block)
        migration = (ROOT / "db-migration-examinations-flag.sql").read_text(encoding="utf-8")
        for fragment in ("examinations_enabled", "DEFAULT FALSE", "IF NOT EXISTS"):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, migration)

    def test_media_read_schema_exposes_created_at(self):
        """MediaRead must carry created_at so gallery albums display timestamps."""
        schema = (ROOT / "services" / "media_service" / "schemas.py").read_text(encoding="utf-8")
        self.assertIn("created_at", schema)
        self.assertIn("MediaRead", schema)

    def test_support_ticket_contract(self):
        """Admin-raised support tickets: master-only status, school-scoped reads."""
        enums = (ROOT / "common" / "enums.py").read_text(encoding="utf-8")
        models = (ROOT / "common" / "models.py").read_text(encoding="utf-8")
        router = (
            ROOT / "services" / "support_service" / "router.py"
        ).read_text(encoding="utf-8")
        gateway = (ROOT / "gateway" / "main.py").read_text(encoding="utf-8")
        config = (ROOT / "common" / "config.py").read_text(encoding="utf-8")

        # The five states the master can move a ticket through.
        self.assertIn("class TicketStatus", enums)
        for status in ("Open", "In progress", "Assigned", "Completed", "Cancelled"):
            self.assertIn(f'"{status}"', enums)

        for table in ("support_tickets", "support_ticket_messages"):
            self.assertIn(f'"{table}"', models)

        # Raising a ticket is an admin action; moving its status is the master's.
        self.assertIn('prefix="/support"', router)
        self.assertIn('require_role("admin")', router)
        self.assertIn('require_role("master")', router)
        self.assertIn('"/tickets/{ticket_id}/status"', router)
        self.assertIn('"/tickets/{ticket_id}/messages"', router)

        # The gateway must route /support traffic to the new service.
        self.assertIn('"support": "support"', gateway)
        self.assertIn('"support": "http://127.0.0.1:8018"', config)

    def test_database_init_and_migration_files_are_present(self):
        for filename in ("db-init-schema.sql", "db-migrations.sql"):
            path = ROOT / filename
            self.assertTrue(path.is_file())
            content = path.read_text(encoding="utf-8")
            self.assertGreater(len(content), 20)
            self.assertRegex(content, r"\b(CREATE|ALTER|DO)\b")
            self.assertNotIn("\x00", content)

    def test_gateway_and_shared_package_compile(self):
        for source_file in (
            ROOT / "gateway" / "main.py",
            *ROOT.glob("common/*.py"),
        ):
            with self.subTest(file=source_file.relative_to(ROOT)):
                compile(
                    source_file.read_text(encoding="utf-8"),
                    str(source_file),
                    "exec",
                )

    def test_no_python_source_contains_obvious_merge_markers(self):
        for source_file in [ROOT / "gateway" / "main.py", *ROOT.glob("common/*.py"), *SERVICE_ROOT.glob("*/*.py")]:
            source = source_file.read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"^(<<<<<<<|=======|>>>>>>>).*$", source, re.MULTILINE),
                str(source_file),
            )


if __name__ == "__main__":
    unittest.main()
