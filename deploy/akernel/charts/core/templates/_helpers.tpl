{{/*
Expand the name of the chart.
*/}}
{{- define "core.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/* Validate the configured path without rewriting a mount or authorization boundary. */}}
{{- define "core.validateHostPath" -}}
{{- $path := .path -}}
{{- if or (not (kindIs "string" $path)) (not (isAbs $path)) (ne (clean $path) $path) (regexMatch "\\p{Cc}" $path) -}}
{{- fail (printf "%s must be a normalized absolute path without control characters" .field) -}}
{{- end -}}
{{- end -}}

{{/* Shared backend identity is identical for capture and reclamation. */}}
{{- define "core.checkpointStorage" -}}
{{- $storage := .Values.adx.checkpointStorage -}}
{{- if eq $storage.kind "s3" -}}
{{- dict "kind" "s3" "alias" $storage.alias "bucket" $storage.s3.bucket "region" $storage.s3.region "endpoint" ($storage.s3.endpoint | default nil) "allow_http" (eq (toString $storage.s3.allowHttp) "true") "prefix" $storage.prefix | toYaml -}}
{{- else -}}
{{- dict "kind" "distributed_fs" "alias" $storage.alias "mount_root" $storage.mountPath "prefix" $storage.prefix | toYaml -}}
{{- end -}}
{{- end -}}

{{- define "core.nodeCheckpointStorage" -}}
{{- $storage := .Values.adx.checkpointStorage -}}
{{- $config := include "core.checkpointStorage" . | fromYaml -}}
{{- if eq $storage.kind "s3" -}}
{{- $_ := set $config "root" $storage.s3.cacheRoot -}}
{{- $_ := set $config "cache_budget_bytes" (int64 $storage.s3.cacheBudgetBytes) -}}
{{- $_ := set $config "cache_max_entries" (int $storage.s3.cacheMaxEntries) -}}
{{- end -}}
{{- $config | toYaml -}}
{{- end -}}

{{- define "core.checkpointCredentialsEnv" -}}
{{- if eq .Values.adx.checkpointStorage.kind "s3" -}}
{{- range $key := list "AWS_ACCESS_KEY_ID" "AWS_SECRET_ACCESS_KEY" "AWS_SESSION_TOKEN" }}
- name: {{ $key }}
  valueFrom:
    secretKeyRef:
      name: {{ $.Values.adx.checkpointStorage.s3.credentialsSecret | quote }}
      key: {{ $key }}
      {{- if eq $key "AWS_SESSION_TOKEN" }}
      optional: true
      {{- end }}
{{- end }}
- name: AWS_EC2_METADATA_DISABLED
  value: "true"
{{- end -}}
{{- end -}}

{{- define "core.checkpointVolume" -}}
name: checkpoint-storage
{{- if .Values.adx.checkpointStorage.existingClaim }}
persistentVolumeClaim:
  claimName: {{ .Values.adx.checkpointStorage.existingClaim | quote }}
{{- else }}
hostPath:
  path: {{ .Values.adx.checkpointStorage.hostPath | quote }}
  type: Directory
{{- end }}
{{- end -}}

{{- define "core.checkpointReadMount" -}}
name: checkpoint-storage-ro
mountPath: {{ printf "%s-ro" .Values.adx.checkpointStorage.mountPath | quote }}
readOnly: true
mountPropagation: HostToContainer
{{- end -}}

{{- define "core.checkpointMount" -}}
name: checkpoint-storage
mountPath: {{ .Values.adx.checkpointStorage.mountPath | quote }}
{{- if .Values.adx.checkpointStorage.hostPath }}
mountPropagation: HostToContainer
{{- end }}
{{- end -}}


{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "core.fullname" -}}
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
{{- define "core.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "core.labels" -}}
helm.sh/chart: {{ include "core.chart" . }}
{{ include "core.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "core.selectorLabels" -}}
app.kubernetes.io/name: {{ include "core.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "core.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "core.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Resolve component image settings. control/node default to the global
all-in-one image, while each component can still override repository/tag/policy.
*/}}
{{- define "core.image.repository" -}}
{{- $root := .root -}}
{{- $image := .image | default dict -}}
{{- default $root.Values.image.repository $image.repository -}}
{{- end }}

{{- define "core.image.tag" -}}
{{- $root := .root -}}
{{- $image := .image | default dict -}}
{{- default $root.Values.image.tag $image.tag -}}
{{- end }}

{{- define "core.image.pullPolicy" -}}
{{- $root := .root -}}
{{- $image := .image | default dict -}}
{{- default $root.Values.image.pullPolicy $image.pullPolicy -}}
{{- end }}

{{- define "core.image" -}}
{{- $digest := .image.digest | default .root.Values.image.digest -}}
{{- if $digest -}}
{{- if not (regexMatch "^sha256:[0-9a-f]{64}$" $digest) -}}
{{- fail "image.digest must be a sha256 digest" -}}
{{- end -}}
{{- printf "%s@%s" (include "core.image.repository" .) $digest -}}
{{- else -}}
{{- printf "%s:%s" (include "core.image.repository" .) (include "core.image.tag" .) -}}
{{- end }}
{{- end }}


{{/* Preserve the existing coordinator override when no dedicated ingress image is set. */}}
{{- define "core.ingressImageSettings" -}}
{{- mergeOverwrite (deepCopy .Values.coordinator.image) (.Values.adx.ingressApi.image | default dict) | toYaml -}}
{{- end -}}

{{/*
Validate and resolve optional container execd HTTP bearer auth settings.
All templates referencing adx.execdAuth must call this helper so invalid types,
blank Secret references, or enabling auth without a filtered Execd runtime fail
closed consistently across every rendered manifest.
*/}}
{{- define "core.execdAuth" -}}
{{- $enabled := false -}}
{{- $filteredExecdQualified := false -}}
{{- $existingSecret := "" -}}
{{- $key := "" -}}
{{- if hasKey .Values.adx "execdAuth" -}}
{{- $execdAuth := index .Values.adx "execdAuth" -}}
{{- if not (kindIs "map" $execdAuth) -}}
{{- fail "adx.execdAuth must be a mapping" -}}
{{- end -}}
{{- $rawEnabled := index $execdAuth "enabled" -}}
{{- if not (kindIs "bool" $rawEnabled) -}}
{{- fail "adx.execdAuth.enabled must be a boolean" -}}
{{- end -}}
{{- $enabled = $rawEnabled -}}
{{- $rawQualified := index $execdAuth "filteredExecdQualified" -}}
{{- if not (kindIs "bool" $rawQualified) -}}
{{- fail "adx.execdAuth.filteredExecdQualified must be a boolean" -}}
{{- end -}}
{{- $filteredExecdQualified = $rawQualified -}}
{{- if $enabled -}}
{{- if not $filteredExecdQualified -}}
{{- fail "adx.execdAuth.enabled requires adx.execdAuth.filteredExecdQualified=true with an adx-execd build that filters EXECD_* from workload environments (agent-dx #700)" -}}
{{- end -}}
{{- $rawSecret := index $execdAuth "existingSecret" -}}
{{- if not (kindIs "string" $rawSecret) -}}
{{- fail "adx.execdAuth.existingSecret must be a non-empty string when adx.execdAuth.enabled is true" -}}
{{- end -}}
{{- if or (empty (trim $rawSecret)) (ne (trim $rawSecret) $rawSecret) (regexMatch "[[:space:]]" $rawSecret) -}}
{{- fail "adx.execdAuth.existingSecret must be a non-empty string without whitespace when adx.execdAuth.enabled is true" -}}
{{- end -}}
{{- $rawKey := index $execdAuth "key" -}}
{{- if not (kindIs "string" $rawKey) -}}
{{- fail "adx.execdAuth.key must be a non-empty string when adx.execdAuth.enabled is true" -}}
{{- end -}}
{{- if or (empty (trim $rawKey)) (ne (trim $rawKey) $rawKey) (regexMatch "[[:space:]]" $rawKey) -}}
{{- fail "adx.execdAuth.key must be a non-empty string without whitespace when adx.execdAuth.enabled is true" -}}
{{- end -}}
{{- $existingSecret = $rawSecret -}}
{{- $key = $rawKey -}}
{{- end -}}
{{- end -}}
{{- dict "enabled" $enabled "existingSecret" $existingSecret "key" $key | toYaml -}}
{{- end -}}

{{/*
Hash only the role's configuration. An explicit migration pin can preserve a
legacy Pod checksum for a control-only upgrade, but only for byte-identical
role YAML. Configuration edits fail until the pin is removed for a planned
rollout. Do not infer active Pod configuration from a live ConfigMap: a failed
Helm upgrade can update that map before updating the controller.
*/}}
{{- define "core.adxRoleChecksum" -}}
{{- $root := .root -}}
{{- $rendered := include (print $root.Template.BasePath "/adx/configmap.yaml") $root | fromYaml -}}
{{- $checksum := index $rendered.data .key | sha256sum -}}
{{- $pins := $root.Values.adx.configChecksumMigration | default dict -}}
{{- $role := .role | default (trimSuffix ".yaml" .key) -}}
{{- $pin := index $pins $role | default dict -}}
{{- if $pin -}}
{{- if or (not (regexMatch "^[a-f0-9]{64}$" ($pin.legacyChecksum | default ""))) (ne ($pin.configSha256 | default "") $checksum) -}}
{{- fail (printf "adx.configChecksumMigration.%s requires matching role configSha256 and legacyChecksum; remove it for a planned role rollout" $role) -}}
{{- end -}}
{{- $pin.legacyChecksum -}}
{{- else -}}
{{- $checksum -}}
{{- end -}}
{{- end -}}

{{/* sandboxd uses the host part of ip_range as its gateway. The init
     container verifies this value against the parsed network section. */}}
{{- define "core.bridgeAddress" -}}
{{- if not (kindIs "bool" .Values.adx.bridgeOnly) -}}
{{- fail "adx.bridgeOnly must be a boolean" -}}
{{- end -}}
{{- if .Values.adx.bridgeOnly -}}
{{- $entry := regexFind `(?m)^[[:blank:]]*ip_range[[:blank:]]*=[[:blank:]]*["'][0-9.]+/` .Values.node.config.sandboxd.config -}}
{{- required "adx.bridgeOnly requires an IPv4 ip_range in plugin.network" (regexFind "[0-9.]+" $entry) -}}
{{- else -}}
0.0.0.0
{{- end -}}
{{- end -}}
