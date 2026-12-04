{{/*
Expand the name of the chart.
*/}}
{{- define "monitor.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "monitor.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "monitor.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "monitor.labels" -}}
helm.sh/chart: {{ include "monitor.chart" . }}
{{ include "monitor.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "monitor.selectorLabels" -}}
app.kubernetes.io/name: {{ include "monitor.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/* Preserve an existing Grafana password unless the operator overrides it. */}}
{{- define "monitor.grafanaAdminPassword" -}}
{{- if .Values.grafanaServer.env.adminPassword -}}
{{- .Values.grafanaServer.env.adminPassword -}}
{{- else -}}
{{- $secretName := .Values.grafanaServer.env.secretName -}}
{{- $secretKey := .Values.grafanaServer.env.secretKey -}}
{{- $existing := lookup "v1" "Secret" .Release.Namespace $secretName -}}
{{- if and $existing $existing.data (index $existing.data $secretKey) -}}
{{- index $existing.data $secretKey | b64dec -}}
{{- else -}}
{{- randAlphaNum 24 -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/* Old releases may not have the dashboards map when Helm reuses their values. */}}
{{- define "monitor.scalingOperationsDashboardEnabled" -}}
{{- dig "scalingOperations" true (.Values.grafanaServer.dashboards | default dict) -}}
{{- end -}}

{{/* Default to unlabeled data only when both datasource UIDs address bundled services. */}}
{{- define "monitor.scalingOperationsDashboard" -}}
{{- $dashboard := .Files.Get "dashboards/optional/adx-scaling-operations.json" | trimSuffix "\n" -}}
{{- $prometheus := .Values.grafanaServer.prometheus -}}
{{- $loki := .Values.grafanaServer.loki -}}
{{- if and .Values.loki.enabled $loki.enabled
    (eq $prometheus.uid "prometheus") (eq $prometheus.url "http://prometheus:9090")
    (eq .Values.prometheusServer.service.name "prometheus") (eq (int .Values.prometheusServer.service.port) 9090)
    (eq $loki.uid "loki") (eq $loki.url "http://loki:3100")
    (eq .Values.loki.service.name "loki") (eq (int .Values.loki.service.port) 3100) -}}
{{- $model := mustFromJson $dashboard -}}
{{- range $model.templating.list -}}
{{- if eq .name "cluster" -}}
{{- $_ := set . "query" "" -}}
{{- $_ := set .current "text" "" -}}
{{- $_ := set .current "value" "" -}}
{{- else if eq .name "scaling_local_cluster" -}}
{{- $cluster := $.Values.prometheusServer.config.clusterName | default "" | toString -}}
{{- if and (regexMatch "^[A-Za-z0-9._~-]+$" $cluster) (ne $cluster "__select_cluster__") -}}
{{- $_ := set . "query" $cluster -}}
{{- $_ := set .current "text" $cluster -}}
{{- $_ := set .current "value" $cluster -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $dashboard = mustToPrettyJson $model -}}
{{- end -}}
{{- $dashboard -}}
{{- end -}}

{{/*
Create the name of the service account to use
*/}}
{{- define "monitor.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "monitor.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}
