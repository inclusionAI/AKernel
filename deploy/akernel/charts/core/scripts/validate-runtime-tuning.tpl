{{- /* A marker inside a multiline string can look like a comment to a line scan. */ -}}
{{- $config := fromToml .config -}}
{{- if hasKey $config "Error" -}}
{{- fail "runtime tuning requires valid sandboxd TOML with no duplicate fields" -}}
{{- end -}}
{{- range $section, $fields := .fields -}}
{{- if $fields -}}
{{- $table := $config -}}
{{- range $name := splitList "." $section -}}
{{- $table = get $table $name -}}
{{- if not (kindIs "map" $table) -}}
{{- fail (printf "runtime tuning requires the [%s] table" $section) -}}
{{- end -}}
{{- end -}}
{{- range $key, $_ := $fields -}}
{{- if not (hasKey $table $key) -}}
{{- fail (printf "runtime tuning did not set %s under [%s]" $key $section) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
