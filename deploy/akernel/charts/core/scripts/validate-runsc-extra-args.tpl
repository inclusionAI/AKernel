{{- $before := fromToml .before -}}
{{- if hasKey $before "Error" -}}
{{- fail "node.config.sandboxd.config must be valid TOML with no duplicate fields when runscGuestOom is enabled" -}}
{{- end -}}
{{- $beforeTable := $before -}}
{{- range $key := list "plugin" "runtime" "runsc" -}}
{{- range $k, $_ := $beforeTable -}}
{{- if and (ne $k $key) (eq (lower $k) $key) -}}
{{- fail "node.config.sandboxd.runscGuestOom requires lowercase plugin.runtime.runsc keys" -}}
{{- end -}}
{{- end -}}
{{- if not (hasKey $beforeTable $key) -}}
{{- fail "node.config.sandboxd.runscGuestOom requires the [plugin.runtime.runsc] section in node.config.sandboxd.config" -}}
{{- end -}}
{{- $beforeTable = get $beforeTable $key -}}
{{- if not (kindIs "map" $beforeTable) -}}
{{- fail (printf "node.config.sandboxd.runscGuestOom requires %s to be a TOML table" $key) -}}
{{- end -}}
{{- end -}}
{{- range $k, $_ := $beforeTable -}}
{{- if or (eq (lower $k) "extra_args") (eq (lower $k) "extraargs") -}}
{{- fail "node.config.sandboxd.runscGuestOom conflicts with an existing extra_args entry under [plugin.runtime.runsc]" -}}
{{- end -}}
{{- end -}}
{{- $after := fromToml .after -}}
{{- if hasKey $after "Error" -}}
{{- fail "node.config.sandboxd.config must be valid TOML with no duplicate fields when runscGuestOom is enabled" -}}
{{- end -}}
{{- $afterTable := $after -}}
{{- range $key := list "plugin" "runtime" "runsc" -}}
{{- if not (hasKey $afterTable $key) -}}
{{- fail "node.config.sandboxd.runscGuestOom requires the [plugin.runtime.runsc] section in node.config.sandboxd.config" -}}
{{- end -}}
{{- $afterTable = get $afterTable $key -}}
{{- if not (kindIs "map" $afterTable) -}}
{{- fail (printf "node.config.sandboxd.runscGuestOom requires %s to be a TOML table" $key) -}}
{{- end -}}
{{- end -}}
{{- if not (hasKey $afterTable "extra_args") -}}
{{- fail "node.config.sandboxd.runscGuestOom requires the # AKERNEL_RUNSC_EXTRA_ARGS marker under [plugin.runtime.runsc] in node.config.sandboxd.config" -}}
{{- end -}}
{{- $actual := get $afterTable "extra_args" -}}
{{- if or (not (kindIs "slice" $actual)) (ne (toJson $actual) (toJson .expected)) -}}
{{- fail "node.config.sandboxd.runscGuestOom failed to render [plugin.runtime.runsc].extra_args" -}}
{{- end -}}
