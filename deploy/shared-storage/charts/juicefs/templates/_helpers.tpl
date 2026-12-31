{{- define "juicefs.name" -}}
{{- .Release.Name | trunc 40 | trimSuffix "-" -}}
{{- end -}}

{{- define "juicefs.auth" -}}
{{- default (printf "%s-postgres" (include "juicefs.name" .)) .Values.postgres.existingSecret -}}
{{- end -}}

{{- define "juicefs.placement" -}}
{{- if . }}
nodeAffinity:
  requiredDuringSchedulingIgnoredDuringExecution:
    nodeSelectorTerms:
      - matchExpressions:
          {{- range $key, $value := . }}
          - key: {{ $key | quote }}
            operator: In
            values: [{{ $value | quote }}]
          {{- end }}
{{- else }}
{}
{{- end }}
{{- end -}}

{{- define "juicefs.env" -}}
{{- $writer := .writer -}}
{{- $reader := .reader -}}
{{- with .root -}}
{{- $pool := "" -}}
{{- with .Values.juicefs.connectionPool -}}
  {{- if gt (int .maxIdleConns) (int .maxOpenConns) -}}
    {{- fail "juicefs.connectionPool.maxIdleConns cannot exceed maxOpenConns" -}}
  {{- end -}}
  {{- $idle := .maxIdleConns -}}
  {{- if and $writer (hasKey . "writerMaxIdleConns") -}}
    {{- $idle = .writerMaxIdleConns -}}
    {{- if gt (int $idle) (int .maxOpenConns) -}}
      {{- fail "juicefs.connectionPool.writerMaxIdleConns cannot exceed maxOpenConns" -}}
    {{- end -}}
  {{- end -}}
  {{- /* CE v1.4.1 writers may open another session inside a quota check. */ -}}
  {{- if $reader -}}
    {{- $pool = printf "&max_open_conns=%d" (int .maxOpenConns) -}}
  {{- end -}}
  {{- $pool = printf "%s&max_idle_conns=%d&max_idle_time=%d" $pool (int $idle) (int .maxIdleTimeSeconds) -}}
{{- end -}}
- name: META_URL
  {{- if eq .Values.postgres.mode "external" }}
  {{- $pg := .Values.postgres.external }}
  value: {{ printf "postgres://%s@%s:%d/%s?sslmode=%s&sslrootcert=/etc/juicefs/postgres/ca.crt%s" $pg.user $pg.host (int $pg.port) $pg.database $pg.sslMode $pool | quote }}
  {{- else }}
  {{- /* Leave existing OnDelete mounts unchanged until the pool is configured. */}}
  {{- $dot := ternary "." "" (ne $pool "") }}
  value: {{ printf "postgres://juicefs@%s-postgres.%s.svc.cluster.local%s:5432/juicefs?sslmode=disable%s" (include "juicefs.name" .) .Release.Namespace $dot $pool | quote }}
  {{- end }}
- name: META_PASSWORD
  valueFrom:
    secretKeyRef: {name: {{ include "juicefs.auth" . | quote }}, key: password}
- name: ACCESS_KEY
  valueFrom:
    secretKeyRef: {name: {{ printf "%s-bucket" (include "juicefs.name" .) | quote }}, key: AWS_ACCESS_KEY_ID}
- name: SECRET_KEY
  valueFrom:
    secretKeyRef: {name: {{ printf "%s-bucket" (include "juicefs.name" .) | quote }}, key: AWS_SECRET_ACCESS_KEY}
{{- end -}}
{{- end -}}

{{- define "juicefs.pgMounts" -}}
{{- if and (eq .Values.postgres.mode "external") .Values.postgres.external.caSecret }}
- {name: postgres-ca, mountPath: /etc/juicefs/postgres, readOnly: true}
{{- end }}
{{- end -}}

{{- define "juicefs.pgVolumes" -}}
{{- if and (eq .Values.postgres.mode "external") .Values.postgres.external.caSecret }}
- name: postgres-ca
  secret:
    secretName: {{ .Values.postgres.external.caSecret | quote }}
    items: [{key: ca.crt, path: ca.crt}]
{{- end }}
{{- end -}}

{{- define "juicefs.cephPlacement" -}}
{{ include "juicefs.placement" .Values.ceph.nodeSelector }}
{{- with .Values.ceph.tolerations }}
tolerations: {{ toYaml . | nindent 2 }}
{{- end }}
{{- end -}}
