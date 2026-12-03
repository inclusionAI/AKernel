"use strict";

const allValues = new Set(["All", "$__all", "..*", ".*", ".+"]);
const processLabels = "cluster, adx_env, k8s_namespace_name, k8s_node_name, k8s_pod_name, component_name, process_pid";
const datasource = {type: "prometheus", uid: "prometheus"};

function labelRegex(values, allRegex) {
  const selected = [...new Set(values.filter(Boolean))];
  if (selected.length === 0 || selected.some((value) => allValues.has(value))) {
    return JSON.stringify(allRegex);
  }
  const alternatives = selected.map((value) => value.replace(/[.*+?^\${}()|[\]\\]/g, "\\$&"));
  const regex = alternatives.length === 1 ? alternatives[0] : "(" + alternatives.join("|") + ")";
  return JSON.stringify(regex);
}

function buildExploreUrl(pageUrl) {
  const current = new URL(pageUrl);
  const params = current.searchParams;
  const cluster = labelRegex(params.getAll("var-cluster"), ".+");
  const environment = labelRegex(params.getAll("var-adx_env"), ".*");
  const selector = "cluster=~" + cluster + ",adx_env=~" + environment;
  const fresh = "(time() - timestamp(process_open_file_descriptors{" + selector + "}) < 45)";

  const cpu = "sum by (" + processLabels + ") (rate(process_cpu_time_seconds_total{" +
    selector + ',state=~"user|system"}[1m]))';
  const values = [
    cpu,
    "process_memory_usage_bytes{" + selector + "}",
    "process_open_file_descriptors{" + selector + "}",
    "process_threads{" + selector + "}",
    "process_uptime_seconds{" + selector + "}",
    "process_memory_virtual_bytes{" + selector + "}",
  ];
  const queries = values.map((value, index) => ({
    refId: "ABCDEF"[index],
    datasource,
    editorMode: "code",
    expr: "sum by (" + processLabels + ") (" + value + " and on (" + processLabels + ") " + fresh + ")",
    legendFormat: "__auto",
    instant: true,
    range: false,
    format: "table",
  }));

  const explore = new URL("../../../explore", current);
  const panes = {
    process: {
      datasource: datasource.uid,
      queries,
      range: {from: params.get("from") || "now-30m", to: params.get("to") || "now"},
    },
  };
  explore.searchParams.set("schemaVersion", "1");
  explore.searchParams.set("panes", JSON.stringify(panes));
  const orgId = params.get("orgId");
  if (orgId) {
    explore.searchParams.set("orgId", orgId);
  }
  return explore;
}

const exploreUrl = buildExploreUrl(window.location.href);
document.getElementById("explore-link").href = exploreUrl.href;
window.location.replace(exploreUrl.href);
