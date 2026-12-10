"""Single mitmproxy addon driven by a serialized mitmagent Profile."""

from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from mitmproxy import ctx, http, tls
from mitmproxy.net import encoding as mitm_encoding

from mitmagent import audit
from mitmagent.alerts import Alert, SessionTracker, atomic_write_json
from mitmagent.capture import publish_run
from mitmagent.config import Profile
from mitmagent.harnesses import agy, codex, protocol


def _decompress(raw: bytes, encoding: str) -> bytes:
    enc = encoding.lower().strip()
    if not enc or enc == "identity":
        return raw
    decoded = mitm_encoding.decode(raw, enc)
    return decoded if isinstance(decoded, bytes) else raw


def _extract_usage_and_completion(raw: bytes, encoding: str, adapter) -> tuple[dict | None, bool]:
    text = _decompress(raw, encoding).decode("utf-8", errors="replace")
    done = False

    def events():
        nonlocal done
        for line in text.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload == "[DONE]":
                    done = True
                elif payload:
                    yield json.loads(payload)

    usage, completed = adapter.usage(events())
    return usage, done or completed


class ProxyAddon:
    """Intercepts model turns, rewrites payloads, and surfaces misses/failures."""

    def __init__(
        self,
        *,
        profile: Profile,
        dump: Path,
        cwd: str,
        tracker: SessionTracker,
        harness: str,
    ) -> None:
        self.harness = harness
        self.adapter = protocol(harness)
        self.publish = False
        self.profile = profile
        self.dump = dump
        self.cwd = cwd
        self.tracker = tracker
        self.session_stats: dict[str, int] = {
            "turns": 0,
            "promptTokenCount": 0,
            "cachedContentTokenCount": 0,
            "candidatesTokenCount": 0,
            "thoughtsTokenCount": 0,
            "totalTokenCount": 0,
        }

    @classmethod
    def from_env(cls) -> ProxyAddon:
        dump = Path(os.environ["MITMAGENT_DUMP"])
        cwd = os.environ.get("MITMAGENT_CWD", str(Path.cwd()))
        harness = os.environ["MITMAGENT_HARNESS"]
        profile = protocol(harness).Profile.from_dict(json.loads(os.environ["MITMAGENT_CONFIG"]))
        status_env = os.environ.get("MITMAGENT_STATUS")
        status_path = Path(status_env) if status_env else None
        tracker = SessionTracker(
            profile=profile.name,
            dump=dump,
            status_path=status_path,
            notify=profile.notify,
        )
        addon = cls(
            profile=profile,
            dump=dump,
            cwd=cwd,
            tracker=tracker,
            harness=harness,
        )
        addon.publish = os.environ.get("MITMAGENT_PUBLISH_RUN") == "1"
        return addon

    def running(self) -> None:
        self.tracker.mark_ready()

    def http_connect(self, flow: http.HTTPFlow) -> None:
        host = flow.request.host or ""
        self.tracker.record_connect(host)
        if (
            self.adapter is agy
            and not re.fullmatch(agy.HOSTS, host, re.I)
            and agy.unexpected_host(host, self.tracker.chat_requests)
        ):
            self.tracker.emit(
                Alert(
                    code="unmatched_model_host",
                    title="Bypassed Google AI host",
                    detail=f"Traffic to {host} bypassed mitmagent's host filter ({agy.HOSTS}).",
                    severity="error",
                ),
                dedup_key=host,
            )

    def tls_failed_client(self, data: tls.TlsData) -> None:
        host = getattr(data.conn, "sni", None) or (
            data.context.server.address[0] if data.context.server.address else "unknown"
        )
        err = getattr(data.conn, "error", None) or "client rejected proxy certificate"
        # mitmproxy reports this when the socket closes before the TLS handshake starts.
        if err == "connection closed early":
            return
        self.tracker.emit(
            Alert(
                code="tls_failed_client",
                title="TLS interception failed (client)",
                detail=f"The client rejected TLS handshake for {host}: {err}",
                severity="error",
            ),
            dedup_key=host,
        )

    def tls_failed_server(self, data: tls.TlsData) -> None:
        host = getattr(data.conn, "sni", None) or (
            data.context.server.address[0] if data.context.server.address else "unknown"
        )
        err = getattr(data.conn, "error", None) or "upstream TLS handshake failed"
        self.tracker.emit(
            Alert(
                code="tls_failed_server",
                title="TLS interception failed (upstream)",
                detail=f"Upstream TLS handshake failed for {host}: {err}",
                severity="error",
            ),
            dedup_key=host,
        )

    def request(self, flow: http.HTTPFlow) -> None:
        if not re.fullmatch(self.adapter.HOSTS, flow.request.host, re.I):
            return
        is_stream_gen = self.adapter.matches(flow.request.path)
        if self.adapter is not agy and (flow.request.method != "POST" or not is_stream_gen):
            return
        if is_stream_gen:
            self.tracker.record_model_request()
        if not flow.request.raw_content:
            return

        try:
            body = json.loads(flow.request.content)
        except ValueError:
            if is_stream_gen:
                self.tracker.emit(
                    Alert(
                        code="unparseable_request",
                        title="Could not parse model request JSON",
                        detail=(
                            f"Request to {flow.request.path} was not valid JSON "
                            f"({len(flow.request.raw_content)} bytes); payload format or compression may have changed."
                        ),
                        severity="error",
                    ),
                    dedup_key=flow.request.path,
                )
            return

        if not isinstance(body, dict):
            if is_stream_gen:
                self.tracker.emit(
                    Alert(
                        code="unparseable_request",
                        title="Unexpected model request JSON type",
                        detail=f"Expected JSON object on {flow.request.path}, got {type(body).__name__}.",
                        severity="error",
                    ),
                    dedup_key=flow.request.path,
                )
            return

        if not self.adapter.select(flow, body, self.profile, self.tracker):
            return

        flow.metadata["mitmagent"] = True
        try:
            rewritten = self.rewrite(body)
        except Exception as exc:
            self.rewrite_error(exc)
            flow.response = http.Response.make(
                400,
                json.dumps({"error": {"message": f"[mitmagent] {exc}"}}),
                {"Content-Type": "application/json"},
            )
            return
        if rewritten != body:
            flow.request.content = json.dumps(rewritten).encode()
            flow.metadata["mitmagent_rewritten"] = True

    def rewrite_error(self, exc: Exception) -> None:
        traceback.print_exc(file=sys.stderr)
        self.tracker.emit(
            Alert("rewrite_error", "Request rewrite failed", f"{type(exc).__name__}: {exc}", "error")
        )

    def rewrite(self, body: dict) -> dict:
        # Incremental requests carry only the new messages. Retain the last full catalog for diff.
        rewritten, warnings = self.adapter.rewrite_request_with_warnings(body, self.profile, cwd=self.cwd)
        for warning in warnings:
            self.tracker.emit(warning)
        found: list[str] = []
        try:
            view = self.adapter.view(rewritten)
            if found := audit.findings(view, self.profile, self.adapter):
                self.tracker.emit(audit.alert(found))
        except Exception as exc:
            view = None
            print(f"[mitmagent] request audit failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        if self.adapter.snapshot(body):
            if view is not None:
                self.log_turn(
                    tools=len(view.tools),
                    overhead_chars=len(view.system) + len(json.dumps(list(view.tools.values()), ensure_ascii=False)),
                    findings=found,
                )
            try:
                atomic_write_json(self.dump / "original_request.json", body)
                atomic_write_json(self.dump / "request.json", rewritten)
                if self.publish:
                    publish_run(self.dump)
                    self.publish = False
            except OSError as exc:
                self.tracker.emit(Alert("capture_write_error", "Failed to save request", str(exc)))
        if body.get("generate") is not False:
            self.tracker.record_chat_request()
        return rewritten

    def websocket_message(self, flow: http.HTTPFlow) -> None:
        # Codex and pi stream Responses requests over WebSocket.
        if (
            self.adapter.HOSTS != codex.HOSTS
            or not re.fullmatch(self.adapter.HOSTS, flow.request.host, re.I)
            or not self.adapter.matches(flow.request.path)
        ):
            return
        message = flow.websocket.messages[-1]
        if not message.is_text:
            return
        try:
            event = json.loads(message.content)
            if not isinstance(event, dict):
                return
            if message.from_client:
                self.tracker.record_model_request()
                if not self.adapter.select(flow, event, self.profile, self.tracker):
                    flow.metadata["mitmagent_generating"] = False
                    return
                flow.metadata["mitmagent_generating"] = event.get("generate") is not False
                flow.metadata["mitmagent_rewritten"] = False
                result = self.rewrite(event)
                if result != event:
                    message.text = json.dumps(result)
                    flow.metadata["mitmagent_rewritten"] = True
            elif not message.from_client and flow.metadata.get("mitmagent_generating"):
                if event.get("type") in ("error", "response.failed") and flow.metadata.get("mitmagent_rewritten"):
                    self.tracker.emit(
                        Alert(
                            "upstream_rejected_rewritten",
                            "Response failed",
                            f"Inspect the CLI error and the capture with mitmagent diff {self.adapter.__name__.rpartition('.')[2]}.",
                        )
                    )
                usage, completed = self.adapter.usage([event])
                self.record_usage(usage, completed)
        except Exception as exc:
            self.rewrite_error(exc)
            if message.from_client:
                message.drop()
                flow.kill()

    def log_turn(self, **record: Any) -> None:
        """Append one line per full request and per response, so a review sees every turn of the run."""
        try:
            with open(self.dump / "turns.jsonl", "a") as log:
                log.write(json.dumps({"time": time.time(), **record}) + "\n")
        except OSError as exc:
            self.tracker.emit(Alert("capture_write_error", "Failed to log turn", str(exc)))

    def record_usage(self, usage: dict | None, completed: bool) -> None:
        if usage:
            self.log_turn(usage=usage)
            atomic_write_json(self.dump / "usage.json", usage)
            self.session_stats["turns"] += 1
            for key in self.session_stats.keys() - {"turns"}:
                self.session_stats[key] += int(usage.get(key, 0))
            atomic_write_json(self.dump / "session.json", self.session_stats)
        elif completed:
            self.tracker.emit(
                Alert(
                    "usage_missing",
                    "Missing usage in response",
                    "A completed response contained no token counts.",
                )
            )

    def responseheaders(self, flow: http.HTTPFlow) -> None:
        # Forward chunks immediately and tap the response for token accounting.
        if not flow.metadata.get("mitmagent") or flow.response is None:
            return
        status_code = flow.response.status_code
        if flow.metadata.get("mitmagent_rewritten") and status_code == 400:
            self.tracker.emit(
                Alert(
                    code="upstream_rejected_rewritten",
                    title="Upstream rejected rewritten request",
                    detail=(
                        f"The provider returned HTTP 400 for a rewritten {self.profile.name} request; "
                        f"inspect with `mitmagent diff {self.harness} {self.profile.name}`."
                    ),
                    severity="error",
                )
            )

        encoding = flow.response.headers.get("content-encoding", "")
        buf = bytearray()

        def tap(chunk: bytes) -> bytes:
            buf.extend(chunk)
            if not chunk:
                try:
                    usage, completed = _extract_usage_and_completion(bytes(buf), encoding, self.adapter)
                    self.record_usage(usage, completed and status_code == 200)
                except Exception as exc:
                    traceback.print_exc(file=sys.stderr)
                    self.tracker.emit(
                        Alert(
                            code="usage_parse_error",
                            title="Failed to parse response usage",
                            detail=f"{type(exc).__name__}: {exc} (content-encoding={encoding!r})",
                        ),
                        dedup_key=type(exc).__name__,
                    )
            return chunk

        flow.response.stream = tap


addons: list[Any] = []
if "MITMAGENT_CONFIG" in os.environ:
    try:
        addons = [ProxyAddon.from_env()]
    except Exception:
        traceback.print_exc(file=sys.stderr)
        master = getattr(ctx, "master", None)
        if master is not None:
            master.shutdown()
        raise
