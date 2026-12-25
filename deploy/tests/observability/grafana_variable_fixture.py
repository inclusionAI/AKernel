"""Prometheus samples with colliding sandbox, node and deployment identities."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def samples():
    for cluster, zone, running, size in (("cluster.a", "west", 137, 64), ("clusterxa", "east", 999, 512)):
        scope = f'cluster="{cluster}",adx_env="shared"'
        yield f'adx_coordinator_node_capacity_cpu_millis{{{scope},node_id="same-node"}} 1000'
        yield f'adx_coordinator_environments{{{scope},state="Running",node_id="same-node"}} {running}'
        env = scope + ',environment_id="same-env"'
        yield (f'adx_environment_info{{{env},state="Running",node_id="node-{zone}",'
               'label_job_id="demo",job="adx-coordinator-environments"} 1')
        runtime = env + ',runtime_id="runtime",job="adx-node-environments"'
        yield f'adx_environment_memory_usage_bytes{{{runtime}}} {size * 1024**2}'
        yield f'adx_environment_stats_age_seconds{{{runtime}}} 0'
        process = (scope + ',k8s_node_name="node",k8s_namespace_name="akernel",'
                   f'k8s_pod_name="coordinator-{zone}",component_name="adx-coordinator",process_pid="42"')
        yield f'process_cpu_time_seconds_total{{{process},state="user"}} 1'
        yield f'process_threads{{{process}}} 8'
        yield f'process_uptime_seconds{{{process}}} 100'
        yield f'process_open_file_descriptors{{{process}}} 12'
        yield f'process_memory_usage_bytes{{{process}}} {size * 2 * 1024**2}'


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(("\n".join(samples()) + "\n").encode())


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8001), Handler).serve_forever()
