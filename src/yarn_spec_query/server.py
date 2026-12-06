"""Pure Python 3.11 stdlib ThreadingHTTPServer exposing yarn_spec_query diagnostic APIs."""

from __future__ import annotations

import argparse
import json
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from yarn_spec_query.cli import YarnSpecPipelineRuntime, _default_seed_path
from yarn_spec_query.gray_edition_switch import SwitchOutcome


ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness, WAL mode, routing state, and cache telemetry"},
    {"method": "GET", "path": "/routes", "summary": "Machine-readable HTTP API route catalog"},
    {"method": "GET", "path": "/api/editions", "summary": "List dictionary editions, routing state, and switch audit"},
    {"method": "GET", "path": "/api/traces", "summary": "List persisted query traces and ledger summary"},
    {"method": "GET", "path": "/api/traces/<trace_id>", "summary": "Retrieve one trace record and checksum integrity"},
    {"method": "POST", "path": "/api/count/parse", "summary": "M1: Parse mixed Ne/Nm/D/Tex yarn counts with raw offsets"},
    {"method": "POST", "path": "/api/query/rewrite", "summary": "M1..M7: Full query rewrite, azo gate, scoring, and trace"},
    {"method": "POST", "path": "/api/compliance/inspect", "summary": "M4: Inspect dye keywords and UTC rule windows"},
    {"method": "POST", "path": "/api/intent/score", "summary": "M5: Calibrate raw intent logits with LogSumExp/abstention"},
    {"method": "POST", "path": "/api/edition/gray-traffic", "summary": "M6: CAS update of gray traffic percentage"},
    {"method": "POST", "path": "/api/edition/promote", "summary": "M6: CAS promote staged gray edition to stable"},
    {"method": "POST", "path": "/api/edition/rollback", "summary": "M6: CAS rollback stable pointer to target edition"},
    {"method": "POST", "path": "/api/report/export", "summary": "M7: Export atomic JSON ledger report"},
)


class YarnSpecHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying a shared YarnSpecPipelineRuntime instance."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        runtime: YarnSpecPipelineRuntime,
    ) -> None:
        self.runtime = runtime
        super().__init__(server_address, YarnSpecRequestHandler)


class YarnSpecRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP request router backed solely by Python standard library http.server."""

    server: YarnSpecHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if os.environ.get("YARN_SPEC_HTTP_QUIET", "0") == "1":
            return
        super().log_message(format, *args)

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = int(self.headers.get("Content-Length", "0"))
        if raw_len <= 0:
            return {}
        raw_bytes = self.rfile.read(raw_len)
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Request body must be a JSON object")
        return parsed

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query_params = parse_qs(parsed.query)
        rt = self.server.runtime

        try:
            if path == "/healthz":
                self._send_json(HTTPStatus.OK, rt.health_summary())
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": list(ROUTE_CATALOG)})
                return
            if path == "/api/editions":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "editions": rt.vocab_registry.list_editions(),
                        "routing": rt.edition_switch.current_state().to_dict(),
                        "cache": rt.vocab_registry.telemetry().to_dict(),
                        "switch_history": rt.edition_switch.switch_history(limit=15),
                    },
                )
                return
            if path == "/api/traces":
                limit = int((query_params.get("limit") or ["50"])[0])
                edition_id = (query_params.get("edition_id") or [None])[0]
                tenant_id = (query_params.get("tenant_id") or [None])[0]
                traces = rt.trace_store.list_traces(
                    limit=limit,
                    edition_id=edition_id,
                    tenant_id=tenant_id,
                )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "summary": rt.trace_store.summarize(limit=limit, edition_id=edition_id).to_dict(),
                        "traces": [rt.trace_store.to_compact_audit_view(rec) for rec in traces],
                    },
                )
                return
            if path.startswith("/api/traces/"):
                trace_id = path.split("/api/traces/", 1)[1]
                record = rt.trace_store.get_trace(trace_id)
                if record is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Trace not found: {trace_id}"})
                    return
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "integrity_verified": rt.trace_store.verify_trace(trace_id),
                        "trace": record.to_dict(),
                    },
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown GET route: {path}"})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        rt = self.server.runtime

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON payload: {exc}"})
            return

        try:
            if path == "/api/count/parse":
                raw_query = str(body.get("raw_query") or "")
                res = rt.count_parser.parse(raw_query)
                self._send_json(HTTPStatus.OK, res.to_dict())
                return

            if path == "/api/query/rewrite":
                raw_query = str(body.get("raw_query") or "")
                if not raw_query.strip():
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "raw_query is required"})
                    return
                result = rt.process_query(
                    raw_query=raw_query,
                    tenant_id=str(body.get("tenant_id") or "shaoxing-knit-mill"),
                    reported_fastness=body.get("reported_fastness"),
                    reference_utc=body.get("reference_utc"),
                    force_slot=body.get("force_slot"),
                    persist_trace=bool(body.get("persist_trace", True)),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/compliance/inspect":
                raw_query = str(body.get("raw_query") or "")
                edition_id = body.get("edition_id")
                snapshot = (
                    rt.vocab_registry.get_edition_snapshot(str(edition_id))
                    if edition_id
                    else rt.vocab_registry.get_active_stable_snapshot()
                )
                parsed_q = rt.count_parser.parse(raw_query)
                ticket = rt.azo_filter.inspect(
                    normalized_query=parsed_q.normalized_text,
                    snapshot=snapshot,
                    reference_utc_iso=body.get("reference_utc"),
                    reported_fastness=body.get("reported_fastness"),
                )
                self._send_json(HTTPStatus.OK, ticket.to_dict())
                return

            if path == "/api/intent/score":
                raw_logits = body.get("intent_logits")
                if not isinstance(raw_logits, dict) or not raw_logits:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "intent_logits dict is required"})
                    return
                decision = rt.intent_scorer.score_raw_logits(
                    intent_logits={str(k): float(v) for k, v in raw_logits.items()},
                    temperature=body.get("temperature"),
                    edition_id=str(body.get("edition_id") or "api-direct"),
                )
                self._send_json(HTTPStatus.OK, decision.to_dict())
                return

            if path == "/api/edition/gray-traffic":
                receipt = rt.edition_switch.set_gray_traffic(
                    expected_cas_version=int(body["expected_cas_version"]),
                    new_gray_pct=int(body["new_gray_pct"]),
                    operator=str(body.get("operator") or "api-operator"),
                    reason=str(body.get("reason") or "API gray traffic adjustment"),
                    gray_edition_id=body.get("gray_edition_id"),
                )
                status = (
                    HTTPStatus.CONFLICT
                    if receipt.outcome is SwitchOutcome.CONFLICT_STALE_CAS
                    else (HTTPStatus.OK if receipt.applied else HTTPStatus.BAD_REQUEST)
                )
                self._send_json(
                    status,
                    {
                        "receipt": receipt.to_dict(),
                        "routing": rt.edition_switch.current_state().to_dict(),
                    },
                )
                return

            if path == "/api/edition/promote":
                receipt = rt.edition_switch.promote_gray_to_stable(
                    expected_cas_version=int(body["expected_cas_version"]),
                    operator=str(body.get("operator") or "api-operator"),
                    reason=str(body.get("reason") or "API gray promotion"),
                    bypass_canary_check=bool(body.get("bypass_canary_check", False)),
                )
                status = (
                    HTTPStatus.CONFLICT
                    if receipt.outcome is SwitchOutcome.CONFLICT_STALE_CAS
                    else (HTTPStatus.OK if receipt.applied else HTTPStatus.BAD_REQUEST)
                )
                self._send_json(
                    status,
                    {
                        "receipt": receipt.to_dict(),
                        "routing": rt.edition_switch.current_state().to_dict(),
                    },
                )
                return

            if path == "/api/edition/rollback":
                receipt = rt.edition_switch.rollback_to_edition(
                    expected_cas_version=int(body["expected_cas_version"]),
                    target_edition_id=str(body["target_edition_id"]),
                    operator=str(body.get("operator") or "api-operator"),
                    reason=str(body.get("reason") or "API edition rollback"),
                )
                status = (
                    HTTPStatus.CONFLICT
                    if receipt.outcome is SwitchOutcome.CONFLICT_STALE_CAS
                    else (HTTPStatus.OK if receipt.applied else HTTPStatus.BAD_REQUEST)
                )
                self._send_json(
                    status,
                    {
                        "receipt": receipt.to_dict(),
                        "routing": rt.edition_switch.current_state().to_dict(),
                    },
                )
                return

            if path == "/api/report/export":
                output_path = str(body.get("output_path") or "reports/yarn_trace_report.json")
                receipt = rt.trace_store.export_report(
                    output_path=output_path,
                    limit=int(body.get("limit", 100)),
                    edition_id=body.get("edition_id"),
                )
                self._send_json(HTTPStatus.OK, receipt.to_dict())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown POST route: {path}"})
        except KeyError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Missing required field: {exc}"})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})


def create_server(
    host: str,
    port: int,
    db_path: str | Path,
    policy_path: str | Path | None = None,
    seed_path: str | Path | None = None,
) -> YarnSpecHTTPServer:
    """Construct and return a configured YarnSpecHTTPServer (supports port=0 for tests)."""
    runtime = YarnSpecPipelineRuntime(
        db_path=db_path,
        policy_path=policy_path,
        seed_path=seed_path or _default_seed_path(),
    )
    runtime.ensure_seeded(seed_path)
    return YarnSpecHTTPServer((host, port), runtime)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run yarn_spec_query HTTP API server.")
    parser.add_argument("--host", default=os.environ.get("YARN_SPEC_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("YARN_SPEC_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("YARN_SPEC_DB_PATH", "data/yarn_spec_wal.db"))
    parser.add_argument("--policy", default=os.environ.get("YARN_SPEC_POLICY_PATH"))
    parser.add_argument("--seed", default=None)
    args = parser.parse_args(argv)

    server = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db,
        policy_path=args.policy,
        seed_path=args.seed,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
