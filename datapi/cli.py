"""
Datapi Command Line Interface (CLI).
Enables rapid schema inspection, end-to-end API generation, schema diffing,
consumer patch generation, and multi-cloud deployment bundling.
"""

import argparse
import http.server
import json
import os
import socketserver
import sys
from typing import Optional
import webbrowser
from pathlib import Path

from datapi import __version__
from datapi.infer import (
    SchemaDef,
    FieldDef,
    infer_from_file,
    infer_from_directory,
    introspect_mysql,
    introspect_postgres,
    introspect_sqlite,
    is_mysql_uri,
    is_postgres_uri,
    resolve_db_uri,
)
from datapi.openapi_import import schemas_from_openapi_file
from datapi.plugins import (
    apply_plan_hooks,
    load_plugins,
    plugin_label,
    run_generate_hooks,
)
from datapi.planner import create_api_plan
from datapi.generator import generate_project, generate_openapi_spec, generate_api_docs_html
from datapi.contractcheck import load_records, validate_records, write_contract_artifacts
from datapi.benchmark import format_benchmark_summary, run_benchmark
from datapi.handoff import build_remediation_handoff
from datapi.templates import apply_templates, get_template, list_templates
from datapi.verify import verify_contract, verify_typescript
from datapi.diff import SchemaDiff, diff_files
from datapi.patcher import generate_pr_markdown, patch_consumer_directory
from datapi.deployer import (
    generate_fly_config,
    generate_aws_manifests,
    generate_cloudrun_manifests,
    generate_deployment_bundle,
)
from datapi.serve import TenantAuth, serve
from datapi.subscriptions import SubscriptionStore, schema_from_dict


def _is_sqlite_source(raw_arg: str, resolved: Path) -> bool:
    return raw_arg.lower().startswith("sqlite:") or resolved.suffix.lower() in (
        ".sqlite",
        ".sqlite3",
        ".db",
    )


def _resolve_input(raw_arg: str) -> Path:
    try:
        return resolve_db_uri(raw_arg)
    except ValueError as exc:
        print(f"❌ Error: {exc}")
        sys.exit(1)


def _is_collection_source(raw_arg: str, resolved: Path) -> bool:
    return (
        is_postgres_uri(raw_arg)
        or is_mysql_uri(raw_arg)
        or resolved.is_dir()
        or _is_sqlite_source(raw_arg, resolved)
    )


def _load_collection(raw_arg: str, data_path: Path) -> list:
    try:
        if is_postgres_uri(raw_arg):
            return introspect_postgres(raw_arg)
        if is_mysql_uri(raw_arg):
            return introspect_mysql(raw_arg)
        return (
            infer_from_directory(data_path)
            if data_path.is_dir()
            else introspect_sqlite(data_path)
        )
    except (OSError, ValueError) as exc:
        print(f"❌ Error: {exc}")
        sys.exit(1)


def cmd_inspect(args: argparse.Namespace) -> None:
    data_path = _resolve_input(args.data)
    if _is_collection_source(args.data, data_path):
        schemas = _load_collection(args.data, data_path)
        if not schemas:
            print(f"❌ Error: No valid data files found in directory '{data_path}'.")
            return
        source_kind = (
            "directory"
            if data_path.is_dir()
            else (
                "postgresql"
                if is_postgres_uri(args.data)
                else ("mysql" if is_mysql_uri(args.data) else "database")
            )
        )
        print(f"\n✨ Inferred {len(schemas)} Resources from {source_kind}: '{data_path}'")
        for schema in schemas:
            print(f"\n📦 Resource: {schema.resource_name} (Plural: {schema.plural_name})")
            print(f"Primary Key: {schema.primary_key}\n")
            print(f"{'Field':<20} {'Python Type':<14} {'OpenAPI Type':<14} {'Nullable':<10} {'Filter Candidate'}")
            print("-" * 75)
            for f in schema.fields:
                pk_marker = " (PK)" if f.is_primary_key else ""
                print(
                    f"{f.name + pk_marker:<20} {f.python_type:<14} {f.openapi_type:<14} {str(f.nullable):<10} {str(f.is_filter_candidate)}"
                )
            if schema.foreign_keys:
                fks = [f"{fk.field_name} -> {fk.target_resource}.{fk.target_field}" for fk in schema.foreign_keys]
                print(f"Foreign Keys: {', '.join(fks)}")
            print(f"Sample records ingested: {len(schema.sample_records)}")
        return

    schema = infer_from_file(data_path, resource_name=args.name)
    print(f"\n✨ Inferred Schema for: {schema.resource_name} (Plural: {schema.plural_name})")
    print(f"Primary Key: {schema.primary_key}\n")
    print(f"{'Field':<20} {'Python Type':<14} {'OpenAPI Type':<14} {'Nullable':<10} {'Filter Candidate'}")
    print("-" * 75)
    for f in schema.fields:
        pk_marker = " (PK)" if f.is_primary_key else ""
        print(
            f"{f.name + pk_marker:<20} {f.python_type:<14} {f.openapi_type:<14} {str(f.nullable):<10} {str(f.is_filter_candidate)}"
        )
    print(f"\nSample records ingested: {len(schema.sample_records)}")


def _print_plan_and_generate(plan, out_dir: Path, plugins=None) -> None:
    plugins = plugins or []
    print("   [2/3] API Plan formulated:")
    for s in plan.all_schemas:
        print(f"         - Resource '{s.resource_name}': GET /{s.plural_name}, GET /{s.plural_name}/{{id}}", end="")
        if plan.allow_create:
            print(f", POST /{s.plural_name}", end="")
        if plan.allow_update:
            print(f", PATCH /{s.plural_name}/{{id}}", end="")
        if plan.allow_delete:
            print(f", DELETE /{s.plural_name}/{{id}}", end="")
        print()
    if plan.filter_fields:
        print(f"         - Filters: {', '.join(plan.filter_fields)}")
    if plan.auth_enabled:
        print("         - Security: API Key (X-API-Key) enabled")
    if plan.mock_count > 0:
        print(f"         - Mock Synthesis: {plan.mock_count} records")
    if plan.db_backend == "sqlite":
        print("         - Storage: SQLite (durable, DATABASE_PATH)")
    elif plan.db_backend == "postgres":
        print("         - Storage: PostgreSQL (durable, DATABASE_URL)")
    if plugins:
        print(f"         - Plugins: {', '.join(plugin_label(p) for p in plugins)}")

    print(f"   [3/3] Emitting artifacts to '{out_dir}'...")
    generated = generate_project(plan, out_dir)
    for rel in run_generate_hooks(plan, out_dir, plugins):
        generated[rel] = str(out_dir / rel)
    for rel, abs_path in generated.items():
        print(f"         + {rel}")

    print("\n✅ Success! API generation complete.")
    print("\nTo run locally:")
    print(f"  cd {out_dir}")
    print("  pip install -r requirements-dev.txt")
    print("  pytest tests/")
    print("  uvicorn app.main:app --reload\n")


def cmd_generate(args: argparse.Namespace) -> None:
    try:
        plugins = load_plugins(getattr(args, "plugin", None) or [])
    except ValueError as exc:
        print(f"❌ Error: {exc}")
        sys.exit(1)

    openapi_arg = getattr(args, "openapi", None)
    if openapi_arg:
        spec_path = Path(openapi_arg)
        out_dir = Path(args.out) if args.out else Path(f"./generated_{spec_path.stem}_api")
        print(f"\n🚀 Datapi: Generating API from OpenAPI spec '{spec_path}'...")
        try:
            schemas = schemas_from_openapi_file(spec_path)
        except (OSError, ValueError) as exc:
            print(f"❌ Error: {exc}")
            sys.exit(1)
        if not schemas:
            print("❌ Error: No resources could be derived from the OpenAPI spec.")
            sys.exit(1)
        print(f"   [1/3] Derived {len(schemas)} resources from OpenAPI spec '{spec_path}'.")
        if getattr(args, "template", None):
            try:
                schemas = [apply_templates(s, args.template) for s in schemas]
            except ValueError as exc:
                print(f"❌ Error: {exc}")
                sys.exit(1)
            print(f"   [1/3] Applied contract templates: {', '.join(args.template)}.")
        plan = create_api_plan(
            schemas,
            intent=args.intent,
            auth_enabled=bool(args.auth) if hasattr(args, "auth") else None,
            mock_count=args.mock if hasattr(args, "mock") else 0,
            db_backend=args.db if hasattr(args, "db") else "memory",
        )
        apply_plan_hooks(plan, plugins)
        _print_plan_and_generate(plan, out_dir, plugins)
        return

    if not args.data:
        print("❌ Error: --data or --openapi is required.")
        sys.exit(1)

    data_path = _resolve_input(args.data)
    out_dir = Path(args.out) if args.out else Path(f"./generated_{data_path.stem}_api")

    print(f"\n🚀 Datapi: Generating API from '{data_path}'...")
    if _is_collection_source(args.data, data_path):
        schemas = _load_collection(args.data, data_path)
        if not schemas:
            print(f"❌ Error: No valid data files found in directory '{data_path}'.")
            return
        source_kind = (
            "directory"
            if data_path.is_dir()
            else (
                "postgresql"
                if is_postgres_uri(args.data)
                else ("mysql" if is_mysql_uri(args.data) else "database")
            )
        )
        print(f"   [1/3] Inferred {len(schemas)} resources from {source_kind} '{data_path}'.")
        if getattr(args, "template", None):
            try:
                schemas = [apply_templates(s, args.template) for s in schemas]
            except ValueError as exc:
                print(f"❌ Error: {exc}")
                sys.exit(1)
            print(f"   [1/3] Applied contract templates: {', '.join(args.template)}.")
        plan = create_api_plan(
            schemas,
            intent=args.intent,
            auth_enabled=bool(args.auth) if hasattr(args, "auth") else None,
            mock_count=args.mock if hasattr(args, "mock") else 0,
            db_backend=args.db if hasattr(args, "db") else "memory",
        )
    else:
        schema = infer_from_file(data_path, resource_name=args.name)
        print(f"   [1/3] Inferred {len(schema.fields)} fields for resource '{schema.resource_name}'.")
        if getattr(args, "template", None):
            try:
                schema = apply_templates(schema, args.template)
            except ValueError as exc:
                print(f"❌ Error: {exc}")
                sys.exit(1)
            print(f"   [1/3] Applied contract templates: {', '.join(args.template)}.")
        plan = create_api_plan(
            schema,
            intent=args.intent,
            auth_enabled=bool(args.auth) if hasattr(args, "auth") else None,
            mock_count=args.mock if hasattr(args, "mock") else 0,
            db_backend=args.db if hasattr(args, "db") else "memory",
        )

    apply_plan_hooks(plan, plugins)
    _print_plan_and_generate(plan, out_dir, plugins)


def cmd_docs(args: argparse.Namespace) -> None:
    data_path = _resolve_input(args.data)
    out_dir = Path(args.out) if args.out else Path("./docs")

    print(f"\n📄 Datapi Docs: Building API reference from '{data_path}'...")
    if _is_collection_source(args.data, data_path):
        schemas = _load_collection(args.data, data_path)
        if not schemas:
            print(f"❌ Error: No valid data files found in directory '{data_path}'.")
            return
        plan = create_api_plan(schemas, intent=args.intent)
    else:
        schema = infer_from_file(data_path, resource_name=args.name)
        plan = create_api_plan(schema, intent=args.intent)

    spec = generate_openapi_spec(plan)
    html = generate_api_docs_html(plan, spec)

    out_dir.mkdir(parents=True, exist_ok=True)
    docs_path = out_dir / "api-reference.html"
    docs_path.write_text(html, encoding="utf-8")

    print(f"   + {docs_path}")
    print(f"\n✅ API reference written to '{docs_path}'.")
    if args.open:
        webbrowser.open(docs_path.resolve().as_uri())


def cmd_diff(args: argparse.Namespace) -> None:
    old_path = Path(args.old)
    new_path = Path(args.new)

    print(f"\n🔍 Datapi Diff: Comparing '{old_path}' vs '{new_path}'...")
    diff = diff_files(old_path, new_path, resource_name=args.name)

    if not diff.changes:
        print("✅ No schema changes detected. Data contracts are identical.\n")
        return

    print(f"\nResource: {diff.new_resource}")
    status_icon = "🚨 BREAKING CHANGES DETECTED" if diff.has_breaking_changes else "✅ All changes backward-compatible"
    print(f"Status: {status_icon}")
    print("-" * 80)
    print(f"{'Severity':<16} {'Change Type':<24} {'Field':<18} {'Details'}")
    print("-" * 80)

    for c in diff.changes:
        sev_label = f"[{c.severity.value}]"
        print(f"{sev_label:<16} {c.change_type.value:<24} {c.field_name:<18} {c.description}")

    print("-" * 80)
    print(f"Total: {len(diff.changes)} change(s) | {len(diff.breaking_changes)} breaking | {len(diff.non_breaking_changes)} non-breaking\n")

    if args.pr:
        pr_md = generate_pr_markdown(diff)
        pr_file = Path(args.pr)
        pr_file.write_text(pr_md, encoding="utf-8")
        print(f"📝 Generated Autonomous PR Markdown saved to: '{pr_file}'\n")


def cmd_contract_check(args: argparse.Namespace) -> None:
    """Emit executable contract artifacts (JSON Schema + unittest module)
    for a baseline schema, and optionally validate data records against it."""
    schema_path = Path(args.schema)
    if not schema_path.is_file():
        print(f"❌ Error: schema file not found: {schema_path}")
        sys.exit(1)
    try:
        schema = schema_from_dict(json.loads(schema_path.read_text(encoding="utf-8")))
    except Exception as exc:
        print(f"❌ Error: could not load schema '{schema_path}': {exc}")
        sys.exit(1)

    out_dir = Path(args.out)
    names = write_contract_artifacts(schema, out_dir)
    print(f"📜 Contract artifacts written to '{out_dir}': {', '.join(names)}")
    print("   Run the generated tests: python3 -m unittest discover -s . -p 'test_contract.py' -v")

    if args.data:
        try:
            records = load_records(Path(args.data))
        except (OSError, ValueError) as exc:
            print(f"❌ Error: could not load data '{args.data}': {exc}")
            sys.exit(1)
        violations = validate_records(schema, records)
        if violations:
            print(f"\n🚨 {len(violations)} contract violation(s) in {len(records)} record(s):")
            for v in violations[:20]:
                print(f"  record {v['record']} field {v['field']!r}: {v['rule']} "
                      f"(expected {v['expected']!r}, got {v['actual']!r})")
            if len(violations) > 20:
                print(f"  ... and {len(violations) - 20} more")
            sys.exit(1)
        print(f"✅ {len(records)} record(s) conform to the contract.\n")


def cmd_template(args: argparse.Namespace) -> None:
    """List or inspect reusable contract templates."""
    if args.action == "list":
        print("\n📋 Datapi contract templates:\n")
        for name in list_templates():
            spec = get_template(name)
            fields = ", ".join(f["name"] for f in spec["fields"])
            print(f"  {name:<16} {spec['description']}")
            print(f"  {'':<16} fields: {fields}\n")
        print("Apply with: datapi generate --template <name> [--template <name>...]\n")
        return
    if not args.name:
        print("❌ Error: 'datapi template show' requires a template name.")
        sys.exit(1)
    try:
        spec = get_template(args.name)
    except ValueError as exc:
        print(f"❌ Error: {exc}")
        sys.exit(1)
    print(f"\n📋 Contract template '{args.name}': {spec['description']}\n")
    print(f"{'Field':<20} {'Type':<22} {'Nullable':<9} Description")
    print("-" * 80)
    for f in spec["fields"]:
        otype = f["openapi_type"] + (f":{f['openapi_format']}" if f.get("openapi_format") else "")
        print(f"{f['name']:<20} {otype:<22} {str(f['nullable']):<9} {f.get('description', '')}")
    print(f"\nConventions: {', '.join(spec['conventions'])}\n")


def cmd_verify(args: argparse.Namespace) -> None:
    """Executable SDK validation: mock contract server + generated Python
    SDK CRUD roundtrip, with record-level contract checks."""
    data_path = Path(args.data)
    if not data_path.exists():
        print(f"❌ Error: data source not found: {data_path}")
        sys.exit(1)
    try:
        schema = infer_from_file(data_path, resource_name=args.name)
        if data_path.suffix.lower() in (".csv", ".json"):
            records = load_records(data_path)
        else:
            records = schema.sample_records
    except (OSError, ValueError) as exc:
        print(f"❌ Error: {exc}")
        sys.exit(1)

    print(f"\n✅ Datapi Verify: '{data_path}' ({schema.resource_name}, {len(records)} record(s))...")
    ts = verify_typescript(schema, records)
    if ts.get("skipped"):
        print(f"  ⏭️  TypeScript SDK — skipped ({ts.get('reason', 'unavailable')})")
    result = verify_contract(schema, records)
    for check in ts.get("checks", []) + result["checks"]:
        icon = "✅" if check["ok"] else "❌"
        detail = f" — {check['detail']}" if check["detail"] else ""
        print(f"  {icon} {check['name']}{detail}")

    ok = result["ok"] and (ts.get("skipped") or ts["ok"])
    if ok:
        print("\n🎉 Contract + generated SDK(s) verified end-to-end.\n")
        return
    print("\n🚨 Verification failed — see failed checks above.\n")
    sys.exit(1)


def cmd_benchmark(args: argparse.Namespace) -> None:
    """M4 self-benchmark: synthetic-fixture metrics for the full pipeline."""
    include_ts = not getattr(args, "no_ts", False)
    print(f"\n📊 Datapi self-benchmark: {args.runs} run(s)/scenario"
          + ("" if include_ts else " (typescript disabled)") + "...")
    report = run_benchmark(runs=max(1, args.runs), include_ts=include_ts)
    print()
    print(format_benchmark_summary(report))
    out = getattr(args, "out", None)
    if out:
        Path(out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"\n📄 Full report written to: '{out}'")
    print()


def cmd_heal(args: argparse.Namespace) -> None:
    """SelfHeal reliability check: detect drift, report it, optionally stage
    verified consumer patches. Human-gated by design — nothing is merged or
    applied unless --apply is passed explicitly."""
    old_path = Path(args.old)
    new_path = Path(args.new)

    print(f"\n🩹 Datapi SelfHeal: checking '{old_path}' -> '{new_path}'...")
    diff = diff_files(old_path, new_path, resource_name=args.name)
    patch_count = 0

    def _emit_handoff() -> None:
        handoff_path = getattr(args, "handoff", None)
        if not handoff_path:
            return
        handoff = build_remediation_handoff(
            diff,
            contract_name=getattr(args, "name", None) or getattr(diff, "new_resource", None),
            affected_files=None,
            patch_count=patch_count,
        )
        Path(handoff_path).write_text(
            json.dumps(handoff, indent=2) + "\n", encoding="utf-8"
        )
        print(f"🧭 Remediation handoff spec saved to: '{handoff_path}'")

    if args.report:
        report_path = Path(args.report)
        report_path.write_text(diff.to_json(), encoding="utf-8")
        print(f"📝 Drift report saved to: '{report_path}'")

    if not diff.changes:
        _emit_handoff()
        print("✅ Healthy: no schema drift detected. Contracts are identical.\n")
        return

    n_break = len(diff.breaking_changes)
    status = "🚨 BREAKING DRIFT" if diff.has_breaking_changes else "✅ Compatible drift"
    print(f"Status: {status} | {len(diff.changes)} change(s), {n_break} breaking")
    print("-" * 80)
    for c in diff.changes:
        print(f"[{c.severity.value}]\t{c.change_type.value}\t{c.field_name}\t{c.description}")
    print("-" * 80)

    consumer_dir = getattr(args, "consumer_dir", None)
    if consumer_dir:
        target_dir = Path(consumer_dir)
        if not target_dir.exists():
            print(f"❌ Error: Consumer directory '{target_dir}' does not exist.")
            sys.exit(1)
        apply = getattr(args, "apply", False)
        patches = patch_consumer_directory(target_dir, diff, apply=apply)
        patch_count = len(patches)
        if patches:
            for file_path, diff_content in patches.items():
                print(f"--- {file_path} ---")
                print(diff_content)
            mode = "applied" if apply else "staged (dry-run; pass --apply to write)"
            print(f"⚡ {len(patches)} consumer patch(es) {mode}.")
        else:
            print("✨ No consumer patches needed.")

    if diff.has_breaking_changes:
        _emit_handoff()
        print("\n⚠️ Human review required: patch, regenerate, and redeploy before shipping.\n")
        sys.exit(2)
    _emit_handoff()
    print()


def cmd_patch(args: argparse.Namespace) -> None:
    target_dir = Path(getattr(args, "consumer_dir", None) or getattr(args, "target_dir", None) or ".")
    if not target_dir.exists():
        print(f"❌ Error: Target directory '{target_dir}' does not exist.")
        return

    diff: Optional[SchemaDiff] = None
    diff_arg = getattr(args, "diff", None)
    old_arg = getattr(args, "old", None)
    new_arg = getattr(args, "new", None)

    if diff_arg:
        diff_path = Path(diff_arg)
        if not diff_path.exists():
            print(f"❌ Error: Diff file '{diff_path}' does not exist.")
            return
        try:
            diff = SchemaDiff.from_json(diff_path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"❌ Error loading diff from '{diff_path}': {e}")
            return
    elif old_arg and new_arg:
        name = getattr(args, "name", None)
        diff = diff_files(old_arg, new_arg, resource_name=name)
    else:
        print("❌ Error: Must provide either --diff <diff.json> or both --old <orig_file> and --new <updated_file>.")
        return

    apply = getattr(args, "apply", False)
    print(f"\n🔍 Datapi Autonomous Code Patcher: Scanning '{target_dir}' for consumers...")
    patches = patch_consumer_directory(target_dir, diff, apply=apply)

    if not patches:
        print("✨ No changes needed. Consumer files match updated schema.\n")
        return

    print(f"\n⚡ Generated patches for {len(patches)} file(s):\n")
    for file_path, diff_content in patches.items():
        print(f"--- File: {file_path} ---")
        print(diff_content)

    if apply:
        print(f"✅ Successfully applied patches to {len(patches)} file(s) in '{target_dir}'.\n")
    else:
        print(f"ℹ️ Dry-run mode: {len(patches)} file(s) would be modified. Use '--apply' to write changes to disk.\n")


def cmd_studio(args: argparse.Namespace) -> None:
    port = args.port or 3000
    host = args.host
    studio_dir = Path(__file__).resolve().parent / "studio"
    if not studio_dir.exists():
        print(f"❌ Studio directory not found at: {studio_dir}")
        return

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(studio_dir), **kw)

        def log_message(self, format, *a):
            # Clean silent logger
            pass

    print("\n⚡ Launching Datapi Studio (Interactive Web UI)...")
    print(f"   URL: http://{host}:{port}")
    print(f"   Directory: {studio_dir}")
    print("   Press Ctrl+C to stop.\n")

    if not args.no_open:
        webbrowser.open(f"http://{host}:{port}")

    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer((host, port), Handler) as httpd:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down Datapi Studio.")


def cmd_serve(args: argparse.Namespace) -> None:
    auth = None
    tenants_path = getattr(args, "tenants", None)
    if tenants_path:
        try:
            auth = TenantAuth.load(Path(tenants_path))
        except (OSError, ValueError) as exc:
            print(f"❌ Error: cannot load tenants config '{tenants_path}': {exc}")
            sys.exit(1)
    subscriptions = None
    subscriptions_path = getattr(args, "subscriptions", None)
    if subscriptions_path:
        try:
            subscriptions = SubscriptionStore.load(Path(subscriptions_path))
        except (OSError, ValueError) as exc:
            print(f"❌ Error: cannot load subscriptions file '{subscriptions_path}': {exc}")
            sys.exit(1)
    webhook_secret = getattr(args, "webhook_secret", None)
    if webhook_secret and subscriptions is None:
        print("⚠️  --webhook-secret set but no --subscriptions file; /v1/hooks/github stays disabled")
    if bool(args.github_app_id) != bool(args.github_app_key):
        print("⚠️  --github-app-id and --github-app-key must be set together; auto-PR stays disabled")
    if bool(args.tls_cert) != bool(args.tls_key):
        print("⚠️  --tls-cert and --tls-key must be set together; TLS stays disabled")
    serve(
        host=args.host,
        port=args.port,
        jobs_dir=Path(args.jobs_dir),
        auth=auth,
        max_global=args.max_jobs,
        max_per_tenant=args.max_jobs_per_tenant,
        max_queue=args.queue_size,
        timeout_seconds=args.job_timeout,
        max_upload_bytes=args.max_upload_mb * 1024 * 1024,
        job_runner=args.job_runner,
        admin_key=args.admin_key,
        subscriptions=subscriptions,
        webhook_secret=webhook_secret,
        retain_seconds=(args.retain_days * 86400) if args.retain_days else None,
        gc_interval_seconds=args.gc_interval_hours * 3600,
        shutdown_grace_seconds=args.shutdown_grace,
        github_app_id=args.github_app_id,
        github_app_key=args.github_app_key,
        tls_cert=args.tls_cert,
        tls_key=args.tls_key,
    )


def cmd_deploy(args: argparse.Namespace) -> None:
    target = getattr(args, "target", "all") or "all"
    name = getattr(args, "name", None)
    data = getattr(args, "data", None)
    auth = bool(getattr(args, "auth", None))
    dry_run = getattr(args, "dry_run", False)
    out_dir = Path(args.out) if getattr(args, "out", None) else Path("./deploy")

    if data:
        schema = infer_from_file(data, resource_name=name)
        plan = create_api_plan(schema, auth_enabled=auth)
        service_name = name or f"{schema.resource_name.lower()}-api"
    else:
        resource_name = name or "datapi-service"
        schema = SchemaDef(
            resource_name=resource_name,
            plural_name=f"{resource_name}s",
            primary_key="id",
            fields=[FieldDef(name="id", python_type="int", openapi_type="integer", is_primary_key=True)],
            sample_records=[],
        )
        plan = create_api_plan(schema, auth_enabled=auth)
        service_name = resource_name

    if dry_run:
        if target == "fly":
            print(generate_fly_config(plan, app_name=service_name))
        elif target == "aws":
            print(generate_aws_manifests(plan, service_name=service_name))
        elif target == "cloudrun":
            print(generate_cloudrun_manifests(plan, service_name=service_name))
        elif target == "all":
            print("# --- fly.toml ---")
            print(generate_fly_config(plan, app_name=service_name))
            print("\n# --- terraform/aws_apprunner.tf ---")
            print(generate_aws_manifests(plan, service_name=service_name))
            print("\n# --- terraform/main.tf (Cloud Run) ---")
            print(generate_cloudrun_manifests(plan, service_name=service_name))
        return

    print(f"\n🚀 Datapi Deploy: Generating deployment manifests for target '{target}'...")
    generated = generate_deployment_bundle(plan, target=target, out_dir=out_dir, service_name=service_name)
    for p in generated:
        print(f"   + {p}")
    print(f"✅ Success! Deployment files written to '{out_dir}'.\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="datapi",
        description="Datapi: Build APIs. Keep them reliable. Schema-to-API engine generating OpenAPI 3.1, FastAPI, and multi-cloud Terraform.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Inspect
    inspect_parser = subparsers.add_parser("inspect", help="Inspect and display inferred schema from a data source")
    inspect_parser.add_argument("--data", "-d", required=True, help="Path to input file (.csv, .json, .sqlite)")
    inspect_parser.add_argument("--name", "-n", help="Override resource name")
    inspect_parser.set_defaults(func=cmd_inspect)

    # Generate
    gen_parser = subparsers.add_parser("generate", help="Generate full OpenAPI spec, FastAPI app, and Terraform")
    gen_parser.add_argument("--data", "-d", help="Path to input file (.csv, .json, .sqlite, .db, directory, or DB URI)")
    gen_parser.add_argument(
        "--openapi",
        help="Path to an OpenAPI 3.x spec (.json/.yaml/.yml) — derives resources and generates a CRUD service mirroring it",
    )
    gen_parser.add_argument("--name", "-n", help="Override resource name")
    gen_parser.add_argument("--intent", "-i", help="Natural language intent (e.g. 'read-only', 'allow search and filtering')")
    gen_parser.add_argument(
        "--auth",
        nargs="?",
        const="api-key",
        choices=["api-key"],
        default=None,
        help="Enable API authentication: --auth or --auth api-key (X-API-Key header)",
    )
    gen_parser.add_argument("--mock", type=int, default=0, help="Synthesize N mock records for the schema")
    gen_parser.add_argument(
        "--db",
        choices=["memory", "sqlite", "postgres"],
        default="memory",
        help="Storage backend for the generated app: in-memory dict (default), durable SQLite file, or PostgreSQL via DATABASE_URL",
    )
    gen_parser.add_argument("--out", "-o", help="Output directory path")
    gen_parser.add_argument(
        "--template",
        action="append",
        default=[],
        metavar="NAME",
        help="Apply a contract template's conventional fields (audit, soft-delete, money, optimistic-lock, external-ref, idempotent-create); repeatable. See 'datapi template list'.",
    )
    gen_parser.add_argument(
        "--plugin",
        action="append",
        default=[],
        metavar="PATH_OR_MODULE",
        help="Load a datapi plugin (.py file or dotted module) exposing plan_hook/generate_hook; repeatable. Installed packages can also register via the 'datapi.plugins' entry-point group.",
    )
    gen_parser.set_defaults(func=cmd_generate)

    # Docs (standalone API reference, no full project generation)
    docs_parser = subparsers.add_parser(
        "docs", help="Generate a standalone static API reference (docs/api-reference.html) from a dataset"
    )
    docs_parser.add_argument("--data", "-d", required=True, help="Path to input file or directory (.csv, .json, .sqlite)")
    docs_parser.add_argument("--name", "-n", help="Override resource name")
    docs_parser.add_argument("--intent", "-i", help="Natural language intent (e.g. 'read-only')")
    docs_parser.add_argument("--out", "-o", default="./docs", help="Output directory (default: ./docs)")
    docs_parser.add_argument("--open", action="store_true", help="Open the reference in the default browser")
    docs_parser.set_defaults(func=cmd_docs)

    # Diff (schema drift detection)
    diff_parser = subparsers.add_parser("diff", help="Diff two schemas/datasets to detect breaking drift & generate PRs")
    diff_parser.add_argument("--old", "-a", required=True, help="Path to original data source (.csv, .json, .sqlite)")
    diff_parser.add_argument("--new", "-b", required=True, help="Path to updated data source (.csv, .json, .sqlite)")
    diff_parser.add_argument("--name", "-n", help="Override resource name")
    diff_parser.add_argument("--pr", "-p", help="Output file path to save automated GitHub PR markdown body")
    diff_parser.set_defaults(func=cmd_diff)

    # Contract check (executable contract artifacts + record validation)
    cc_parser = subparsers.add_parser(
        "contract-check",
        help="Emit JSON Schema + executable unittest contract artifacts; optionally validate data records",
    )
    cc_parser.add_argument(
        "--schema", "-s", required=True,
        help="Path to a SchemaDef JSON file (as produced by datapi inspect/serve baselines)",
    )
    cc_parser.add_argument(
        "--data", "-d",
        help="Optional .csv/.json data file whose records are validated against the contract",
    )
    cc_parser.add_argument(
        "--out", "-o", default=".",
        help="Output directory for contract.schema.json and test_contract.py (default: .)",
    )
    cc_parser.set_defaults(func=cmd_contract_check)

    # Verify (executable SDK validation against a contract mock)
    verify_parser = subparsers.add_parser(
        "verify",
        help="Validate a dataset contract end-to-end: record conformance + generated Python SDK CRUD roundtrip against a local mock",
    )
    verify_parser.add_argument(
        "--data", "-d", required=True,
        help="Data source to verify (.csv, .json, .sqlite, .db)",
    )
    verify_parser.add_argument(
        "--name", "-n", help="Override resource name",
    )
    verify_parser.set_defaults(func=cmd_verify)

    # Benchmark (M4 self-benchmark harness)
    bench_parser = subparsers.add_parser(
        "benchmark",
        help="Run the datapi self-benchmark: generation time, contract accuracy, SDK reliability, drift detection, consumer patching",
    )
    bench_parser.add_argument(
        "--runs", type=int, default=3,
        help="Timing repetitions per scenario (default: 3)",
    )
    bench_parser.add_argument(
        "--out", "-o", help="Write the full JSON report to this path",
    )
    bench_parser.add_argument(
        "--no-ts", action="store_true",
        help="Skip TypeScript SDK validation (implied when node is absent)",
    )
    bench_parser.set_defaults(func=cmd_benchmark)

    # Template (contract template catalog)
    tpl_parser = subparsers.add_parser(
        "template",
        help="List or inspect reusable contract templates (audit, soft-delete, money, ...)",
    )
    tpl_parser.add_argument(
        "action", choices=["list", "show"], help="list the catalog or show one template",
    )
    tpl_parser.add_argument("name", nargs="?", help="Template name (required for 'show')")
    tpl_parser.set_defaults(func=cmd_template)

    # Patch (consumer code migration)
    patch_parser = subparsers.add_parser("patch", help="Auto-patch consumer codebases (.ts, .py) when schemas drift")
    patch_parser.add_argument(
        "--consumer-dir",
        "--target-dir",
        dest="consumer_dir",
        default=".",
        help="Directory containing consumer codebase (.ts, .tsx, .py; default: .)",
    )
    patch_parser.add_argument(
        "--diff",
        "-f",
        help="Path to schema diff JSON file",
    )
    patch_parser.add_argument(
        "--old",
        "-a",
        help="Path to original data file (alternative to --diff)",
    )
    patch_parser.add_argument(
        "--new",
        "-b",
        help="Path to updated data file (alternative to --diff)",
    )
    patch_parser.add_argument(
        "--name",
        "-n",
        help="Override resource name",
    )
    patch_parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply patches in-place to consumer files",
    )
    patch_parser.set_defaults(func=cmd_patch)

    # Heal (SelfHeal: drift detection + staged consumer repair, human-gated)
    heal_parser = subparsers.add_parser(
        "heal",
        help="SelfHeal: detect schema drift and stage verified consumer patches (CI-gated)",
    )
    heal_parser.add_argument("--old", "-a", required=True, help="Path to original data source (.csv, .json, .sqlite)")
    heal_parser.add_argument("--new", "-b", required=True, help="Path to updated data source (.csv, .json, .sqlite)")
    heal_parser.add_argument("--name", "-n", help="Override resource name")
    heal_parser.add_argument("--report", "-r", help="Write drift report JSON to this path")
    heal_parser.add_argument(
        "--consumer-dir",
        "--target-dir",
        dest="consumer_dir",
        help="Directory of consumer code to patch (.ts, .tsx, .py)",
    )
    heal_parser.add_argument(
        "--apply",
        action="store_true",
        help="Write staged consumer patches to disk (default: dry-run)",
    )
    heal_parser.add_argument(
        "--handoff",
        help="Write a machine-readable remediation handoff spec (SelfHeal boundary) to this path",
    )
    heal_parser.set_defaults(func=cmd_heal)

    # Studio (Interactive Web UI)
    studio_parser = subparsers.add_parser("studio", help="Launch the interactive in-browser Datapi Studio UI")
    studio_parser.add_argument("--port", "-p", type=int, default=3000, help="Port to bind server (default: 3000)")
    studio_parser.add_argument("--host", default="127.0.0.1", help="Interface to bind (default: 127.0.0.1; use 0.0.0.0 to expose)")
    studio_parser.add_argument("--no-open", action="store_true", help="Do not automatically open the browser")
    studio_parser.set_defaults(func=cmd_studio)

    # Serve (local hosted-platform scaffold — see docs/designs/2026-11-30-approach-b-hosted-platform.md)
    serve_parser = subparsers.add_parser("serve", help="Run the local HTTP control-plane scaffold (Approach B hosted path)")
    serve_parser.add_argument("--port", "-p", type=int, default=8080, help="Port to bind server (default: 8080)")
    serve_parser.add_argument("--host", default="127.0.0.1", help="Interface to bind (default: 127.0.0.1)")
    serve_parser.add_argument("--jobs-dir", default="./datapi_jobs", help="Directory for generated job artifacts")
    serve_parser.add_argument(
        "--tenants",
        metavar="TENANTS_JSON",
        help="Path to a tenants config enabling API-key auth, per-tenant job isolation, "
        "and plan limits "
        "({'tenants': {'<id>': {'keys': ['dapi_...'], 'limits': {'jobs_per_day': 100, 'concurrent': 2}}}}). "
        "Without it the scaffold stays unauthenticated.",
    )
    serve_parser.add_argument(
        "--retain-days",
        type=float,
        default=None,
        metavar="DAYS",
        help="Delete job artifacts (output dirs, _uploads staging, _results) "
        "older than this many days, swept at startup and periodically. "
        "Unset = keep everything.",
    )
    serve_parser.add_argument(
        "--gc-interval-hours",
        type=float,
        default=6,
        metavar="HOURS",
        help="Hours between artifact retention sweeps (default: 6)",
    )
    serve_parser.add_argument(
        "--subscriptions",
        metavar="SUBSCRIPTIONS_JSON",
        help="Path to a drift-watch subscriptions file enabling POST /v1/hooks/github "
        "({'subscriptions': [{'id', 'repo': 'owner/name', 'baseline': 'schema.json', "
        "'data': 'updated.csv', 'tenant_id'?, 'consumer_dir'?, 'update_baseline'?}]}). "
        "Verified push events enqueue drift-detection jobs.",
    )
    serve_parser.add_argument(
        "--webhook-secret",
        default=os.environ.get("DATAPI_WEBHOOK_SECRET"),
        metavar="SECRET",
        help="GitHub webhook secret for X-Hub-Signature-256 verification on "
        "/v1/hooks/github (or set DATAPI_WEBHOOK_SECRET). Requires --subscriptions.",
    )
    serve_parser.add_argument("--max-jobs", type=int, default=4, help="Global concurrent generation jobs (default: 4)")
    serve_parser.add_argument("--max-jobs-per-tenant", type=int, default=2, help="Concurrent generation jobs per tenant (default: 2)")
    serve_parser.add_argument("--queue-size", type=int, default=100, help="Max queued jobs before 429 responses (default: 100)")
    serve_parser.add_argument("--job-timeout", type=float, default=300, help="Cooperative per-job timeout in seconds (default: 300)")
    serve_parser.add_argument("--shutdown-grace", type=float, default=10, help="Seconds to wait for in-flight jobs on SIGINT/SIGTERM before killing workers (default: 10; 0 kills immediately)")
    serve_parser.add_argument("--max-upload-mb", type=int, default=50, help="Max multipart upload size in MiB for POST /v1/generate (default: 50)")
    serve_parser.add_argument("--job-runner", choices=["process", "thread"], default="process", help="Job execution isolation: 'process' runs each job in a python -m datapi.jobworker subprocess with a hard timeout kill; 'thread' runs in-process with cooperative timeouts (default: process)")
    serve_parser.add_argument(
        "--github-app-id",
        default=os.environ.get("DATAPI_GITHUB_APP_ID"),
        metavar="APP_ID",
        help="GitHub App ID for auto-PR creation on drift jobs "
        "(or set DATAPI_GITHUB_APP_ID). Requires --github-app-key.",
    )
    serve_parser.add_argument(
        "--github-app-key",
        default=os.environ.get("DATAPI_GITHUB_APP_KEY"),
        metavar="PEM_PATH",
        help="Path to the GitHub App RSA private key (PEM) used to sign "
        "installation JWTs (or set DATAPI_GITHUB_APP_KEY). Requires --github-app-id.",
    )
    serve_parser.add_argument(
        "--tls-cert",
        default=None,
        metavar="CERT_PEM",
        help="TLS certificate (PEM) for HTTPS; requires --tls-key. "
        "For real exposure prefer a reverse proxy, but this covers simple deployments.",
    )
    serve_parser.add_argument(
        "--tls-key",
        default=None,
        metavar="KEY_PEM",
        help="TLS private key (PEM) matching --tls-cert.",
    )
    serve_parser.add_argument(
        "--admin-key",
        default=os.environ.get("DATAPI_ADMIN_KEY"),
        metavar="KEY",
        help="Admin bearer token(s) enabling /v1/admin/* tenant and API-key management "
        "(or set DATAPI_ADMIN_KEY). Comma-separate multiple keys for zero-downtime "
        "rotation. Requires --tenants so issued keys persist.",
    )
    serve_parser.set_defaults(func=cmd_serve)

    # Deploy
    deploy_parser = subparsers.add_parser("deploy", help="Generate deployment bundles for Cloud Run, Fly.io, AWS App Runner, or all targets")
    deploy_parser.add_argument(
        "--target",
        "-t",
        choices=["cloudrun", "fly", "aws", "all"],
        default="all",
        help="Target deployment platform (cloudrun, fly, aws, all; default: all)",
    )
    deploy_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print generated configuration to stdout without writing files",
    )
    deploy_parser.add_argument(
        "--out",
        "-o",
        help="Output directory path (default: ./deploy)",
    )
    deploy_parser.add_argument(
        "--data",
        "-d",
        help="Optional path to input file (.csv, .json, .sqlite)",
    )
    deploy_parser.add_argument(
        "--name",
        "-n",
        help="Override resource or service name",
    )
    deploy_parser.add_argument(
        "--auth",
        nargs="?",
        const="api-key",
        choices=["api-key"],
        default=None,
        help="Enable API Key authentication in deployment configs (--auth or --auth api-key)",
    )
    deploy_parser.set_defaults(func=cmd_deploy)

    return parser


def main(argv=None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
