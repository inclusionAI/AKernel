"""Synthetic metric source and Tempo proxy for real Grafana interpolation checks."""
import json
import os
import time
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen


PROCESS_METRICS = (
    "process_cpu_time_seconds_total", "process_memory_usage_bytes", "process_open_file_descriptors",
    "process_threads", "process_uptime_seconds", "process_memory_virtual_bytes",
)
LARGE_CLUSTER_SELECTION = tuple(f"region-prod-cluster.{index:02d}-aks" for index in range(20))
PROCESS_SCOPES = (
    ("cluster.a", "shared"), ("clusterxa", "shared"), (".+", "shared"), (".+", ".+"), (".+", "unselected"),
    ("akernel", "shared"), ("monitoring.west", "shared"), ("monitoringXwest", "shared"),
    *((name, "shared") for name in LARGE_CLUSTER_SELECTION),
)
SCRAPED_PROCESS_SCOPES = (*PROCESS_SCOPES, ("", "shared"))
REQUEST_LINE_LIMIT = 8192
SPECIAL_SCALING_POOL = 'pool `"&var-pool=current-pool, []+ \\'


def process_samples(cluster, env, count, cpu, timestamp="", *, pod="pod"):
    scope = f'cluster="{cluster}",adx_env="{env}"'
    yield f"adx_coordinator_node_capacity_cpu_millis{{{scope}}} 1000{timestamp}\n"
    labels = (scope + ',k8s_namespace_name="akernel",k8s_node_name="node",'
              f'k8s_pod_name="{pod}",component_name="worker",process_pid="42"')
    yield f'{PROCESS_METRICS[0]}{{{labels},state="user"}} {cpu}{timestamp}\n'
    yield from (f"{metric}{{{labels}}} {count}{timestamp}\n" for metric in PROCESS_METRICS[1:])


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        if self.path.startswith("/prometheus/"):
            self.proxy_prometheus()
            return
        if self.path == "/metrics":
            cpu = time.monotonic() / 2
            payload = "".join(sample for index, (cluster, env) in enumerate(SCRAPED_PROCESS_SCOPES)
                              for sample in process_samples(cluster, env, 100 + index, cpu))
            for cluster, env in SCRAPED_PROCESS_SCOPES:
                running = 1 if cluster else 7
                payload += (f'adx_coordinator_environments{{cluster="{cluster}",adx_env="{env}",'
                            f'state="Running",node_id="node"}} {running}\n')
            other_pod = process_samples("cluster.a", "shared", 99, cpu, pod="other-pod")
            next(other_pod)  # The node capacity series is already in the scrape.
            payload += "".join(other_pod)
            for pool in ("current-pool", SPECIAL_SCALING_POOL):
                payload += ('akernel_scaling_operations_settled_total{direction="up",outcome="success",'
                            f'pool={json.dumps(pool)}}} 0\n')
            self.reply(200, payload.encode(), "text/plain; version=0.0.4")
            return
        if self.path.startswith("/tempo/"):
            url = os.environ["TEMPO_URL"] + self.path.removeprefix("/tempo")
            try:
                with urlopen(Request(url), timeout=10) as reply:
                    data, status = reply.read(), reply.status
                    content_type = reply.headers.get("Content-Type", "application/json")
            except HTTPError as error:
                data, status = error.read(), error.code
                content_type = error.headers.get("Content-Type", "text/plain")
            query = parse_qs(urlparse(self.path).query).get("q", [""])[0]
            if query:
                try:
                    ids = [row["traceID"].zfill(32) for row in json.loads(data).get("traces", [])]
                except (ValueError, KeyError):
                    ids = []
                with Path("/state/requests.jsonl").open("a") as stream:
                    stream.write(json.dumps({"query": query, "status": status, "ids": ids}) + "\n")
            self.reply(status, data, content_type)
            return
        self.reply(404, b"{}", "application/json")

    def do_POST(self):
        if self.path.startswith("/prometheus/"):
            self.proxy_prometheus()
            return
        self.reply(404, b"{}", "application/json")

    def proxy_prometheus(self):
        path = self.path.removeprefix("/prometheus")
        body = self.rfile.read(int(self.headers.get("Content-Length", "0"))) or None
        headers = {"Content-Type": self.headers.get("Content-Type", "application/x-www-form-urlencoded")}
        req = Request(os.environ["PROMETHEUS_URL"] + path, data=body, headers=headers, method=self.command)
        try:
            with urlopen(req, timeout=10) as reply:
                data, status = reply.read(), reply.status
                content_type = reply.headers.get("Content-Type", "application/json")
        except HTTPError as error:
            data, status = error.read(), error.status
            content_type = error.headers.get("Content-Type", "text/plain")
        params = parse_qs(body.decode() if body else urlparse(path).query)
        query = params.get("query", [""])[0]
        if "timestamp(process_open_file_descriptors{" in query:
            result = json.loads(data).get("data", {}).get("result", []) if status == 200 else []
            record = {"query": query, "status": status, "path": urlparse(path).path,
                      "scopes": [[row["metric"].get("cluster"), row["metric"].get("adx_env")] for row in result]}
            if record["path"] == "/api/v1/query":
                record["pods"] = [row["metric"].get("k8s_pod_name") for row in result]
            elif record["path"] == "/api/v1/query_range":
                record["range"] = {key: params[key][0] for key in ("start", "end", "step")}
                record["series"] = result
            with Path("/state/process-requests.jsonl").open("a") as stream:
                stream.write(json.dumps(record) + "\n")
        if (urlparse(path).path == "/api/v1/query" and query.startswith("sum(adx_coordinator_environments{")
                and query.endswith(',state="Running"})')):
            result = json.loads(data).get("data", {}).get("result", []) if status == 200 else []
            with Path("/state/schedule-requests.jsonl").open("a") as stream:
                stream.write(json.dumps({"query": query, "status": status,
                                         "values": [row["value"][1] for row in result]}) + "\n")
        self.reply(status, data, content_type)

    def reply(self, status, data, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class GrafanaProxy(BaseHTTPRequestHandler):
    """Approximate an 8 KiB request-line limit at the Grafana ingress."""

    def log_message(self, *_args):
        pass

    def do_GET(self):
        if len(self.raw_requestline) > REQUEST_LINE_LIMIT:
            self.send_error(414)
            return
        self.forward()

    def do_POST(self):
        self.do_GET()

    def forward(self):
        upstream = HTTPConnection(os.environ["GRAFANA_PROXY_HOST"], timeout=20)
        try:
            body = self.rfile.read(int(self.headers.get("Content-Length", "0"))) or None
            upstream.request(self.command, self.path, body=body, headers=dict(self.headers))
            response = upstream.getresponse()
            content = response.read()
            self.send_response(response.status)
            for name, value in response.getheaders():
                if name.lower() not in {"connection", "content-length", "date", "server", "transfer-encoding"}:
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        finally:
            upstream.close()


class GrafanaProxyServer(ThreadingHTTPServer):
    request_queue_size = 64


if __name__ == "__main__":
    if os.environ.get("GRAFANA_PROXY_HOST"):
        GrafanaProxyServer(("0.0.0.0", 8001), GrafanaProxy).serve_forever()
    else:
        ThreadingHTTPServer(("0.0.0.0", 8001), Handler).serve_forever()
