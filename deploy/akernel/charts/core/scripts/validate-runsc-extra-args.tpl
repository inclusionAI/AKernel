{{- $config := fromToml .config -}}
{{- if hasKey $config "Error" -}}
{{- fail "node.config.sandboxd.config must be valid TOML with no duplicate fields when runscGuestOom is enabled" -}}
{{- end -}}
{{- $table := $config -}}
{{- range $key := list "plugin" "runtime" "runsc" -}}
{{- range $k, $_ := $table -}}
{{- if and (ne $k $key) (eq (lower $k) $key) -}}
{{- fail "node.config.sandboxd.runscGuestOom requires lowercase plugin.runtime.runsc keys" -}}
{{- end -}}
{{- end -}}
{{- if not (hasKey $table $key) -}}
{{- fail "node.config.sandboxd.runscGuestOom requires the [plugin.runtime.runsc] section in node.config.sandboxd.config" -}}
{{- end -}}
{{- $table = get $table $key -}}
{{- if not (kindIs "map" $table) -}}
{{- fail (printf "node.config.sandboxd.runscGuestOom requires %s to be a TOML table" $key) -}}
{{- end -}}
{{- end -}}
{{- range $k, $_ := $table -}}
{{- if and (ne $k "extra_args") (or (eq (lower $k) "extra_args") (eq (lower $k) "extraargs")) -}}
{{- fail "node.config.sandboxd.runscGuestOom conflicts with an existing extra_args entry under [plugin.runtime.runsc]" -}}
{{- end -}}
{{- end -}}
{{- $actual := get $table "extra_args" -}}
{{- if or (not (kindIs "slice" $actual)) (ne (toJson $actual) (toJson .expected)) -}}
{{- fail "node.config.sandboxd.runscGuestOom failed to render [plugin.runtime.runsc].extra_args" -}}
{{- end -}}
