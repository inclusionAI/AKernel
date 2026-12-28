{{- /* Merge after expanding the markers so custom TOML stays authoritative. */ -}}
{{- $config := fromToml .config -}}
{{- if hasKey $config "Error" -}}
{{- fail "Incremental sandboxd.config must be valid TOML with no duplicate fields" -}}
{{- end -}}
{{- $runsc := $config.plugin.runtime.runsc -}}
{{- $flags := list "--net-raw=true" -}}
{{- if hasKey $runsc "extra_args" -}}
{{- $flags = $runsc.extra_args -}}
{{- end -}}
{{- $required := "--restore-parent-pages=immutable" -}}
{{- range $flag := $flags -}}
{{- if and (hasPrefix "--restore-parent-pages=" $flag) (ne $flag $required) -}}
{{- fail "incremental runsc requires --restore-parent-pages=immutable" -}}
{{- end -}}
{{- end -}}
{{- $_ := set $runsc "extra_args" (append (without $flags $required) $required) -}}
{{- toToml $config -}}
