{{/* Normalize simple TOML key paths for comparison with Go field aliases. */}}
{{- define "akernel.runtimeTuningKey" -}}
{{- $path := regexReplaceAll "[\"']([a-zA-Z0-9_]+)[\"']" . "${1}" -}}
{{- regexReplaceAll "[ \t]*\\.[ \t]*" (trim $path) "." | lower | replace "_" "" -}}
{{- end -}}

{{- define "akernel.runtimeTuningInject" -}}
{{- $config := .config -}}
{{- if .fields -}}
{{- $target := .section -}}
{{- $marker := .marker -}}
{{- $section := "" -}}
{{- $count := 0 -}}
{{- $lines := list -}}
{{- range $line := splitList "\n" $config -}}
{{- $trimmed := trim $line -}}
{{- if hasPrefix "[[" $trimmed -}}
{{- $section = "<array>" -}}
{{- else if hasPrefix "[" $trimmed -}}
{{- $header := regexFind "^\\[[^\\[\\]]+\\]" $trimmed -}}
{{- $section = include "akernel.runtimeTuningKey" (trimAll "[]" $header) -}}
{{- end -}}
{{- if eq $trimmed $marker -}}
{{- $count = add1 $count -}}
{{- if ne $section $target -}}
{{- fail (printf "%s must be under [%s]" $marker $target) -}}
{{- end -}}
{{- $indent := regexFind "^[ \t]*" $line -}}
{{- range $key, $value := $.fields -}}
{{- $lines = append $lines (printf "%s%s=%s" $indent $key $value) -}}
{{- end -}}
{{- else -}}
{{- if and (contains "=" $trimmed) (not (hasPrefix "#" $trimmed)) -}}
{{- $key := include "akernel.runtimeTuningKey" (first (splitList "=" $trimmed)) -}}
{{- $path := trimPrefix "." (printf "%s.%s" $section $key) -}}
{{- range $field, $_ := $.fields -}}
{{- if eq $path (printf "%s.%s" $target (replace "_" "" $field)) -}}
{{- fail (printf "%s is already set under [%s]" $field $target) -}}
{{- end -}}
{{- end -}}
{{- if and (eq $path "plugin.runtime.runsc.restoremapunit") $.hasMapUnit (not (regexMatch "=\\s*0\\s*(#.*)?$" $trimmed)) -}}
{{- fail "--restore-map-unit conflicts with restore_map_unit" -}}
{{- end -}}
{{- end -}}
{{- $lines = append $lines $line -}}
{{- end -}}
{{- end -}}
{{- if ne (int $count) 1 -}}
{{- fail (printf "runtime tuning requires exactly one %s under [%s]" $marker $target) -}}
{{- end -}}
{{- $config = join "\n" $lines -}}
{{- end -}}
{{- $config -}}
{{- end -}}

{{- define "akernel.sandboxdRuntimeTuning" -}}
{{- if and (not (kindIs "invalid" .tuning)) (not (kindIs "map" .tuning)) -}}
{{- fail "node.config.sandboxd.runtimeTuning must be an object" -}}
{{- end -}}
{{- $tuning := .tuning | default dict -}}
{{- $config := .config -}}
{{- $resource := dict -}}
{{- $runsc := dict -}}
{{- $hasMapUnit := false -}}
{{- $names := dict
    "firecrackerCheckpointConcurrency" "firecracker_checkpoint_concurrency"
    "firecrackerRestoreConcurrency" "firecracker_restore_concurrency"
    "firecrackerCheckpointMemoryMaxBytes" "firecracker_checkpoint_memory_max_bytes"
    "runscCliGomaxprocs" "cli_gomaxprocs" -}}
{{- range $name, $value := $tuning -}}
{{- if not (or (hasKey $names $name) (eq $name "runscExtraArgs")) -}}
{{- fail (printf "unknown node.config.sandboxd.runtimeTuning option: %s" $name) -}}
{{- end -}}
{{- if not (kindIs "invalid" $value) -}}
{{- if eq $name "runscExtraArgs" -}}
{{- if not (kindIs "slice" $value) -}}
{{- fail "node.config.sandboxd.runtimeTuning.runscExtraArgs must be an array of strings" -}}
{{- end -}}
{{- /* Keep in sync with sandboxd's runsc.validateExtraArgs. */ -}}
{{- $managed := list "--root" "--platform" "--network" "--overlay2" "--ignore-cgroups"
    "--debug-log" "--bundle" "--filestore-adopt-dir" "--filestore-clone-on-adopt"
    "--filestore-parent-mountns" "--allow-rootfs-tar-annotation" "--restore-spec-validation"
    "--memory-dirty-tracking" "--filestore-lazy-restore" -}}
{{- range $arg := $value -}}
{{- if not (kindIs "string" $arg) -}}
{{- fail "node.config.sandboxd.runtimeTuning.runscExtraArgs must be an array of strings" -}}
{{- end -}}
{{- if not (regexMatch "^--[^=\\x00-\\x1f\\x7f]+=[^\\x00\\r\\n\\x7f]*$" $arg) -}}
{{- fail "runscExtraArgs requires --name=value without NUL, CR, LF or DEL" -}}
{{- end -}}
{{- $flag := first (splitList "=" $arg) -}}
{{- if eq $flag "--restore-map-unit" -}}
{{- $hasMapUnit = true -}}
{{- end -}}
{{- if has $flag $managed -}}
{{- fail (printf "runscExtraArgs cannot override sandboxd-managed flag %s" $flag) -}}
{{- end -}}
{{- end -}}
{{- $_ := set $runsc "extra_args" (toJson $value) -}}
{{- else -}}
{{- $raw := toString $value -}}
{{- $numeric := or (kindIs "float64" $value) (kindIs "int64" $value) (kindIs "int" $value) -}}
{{- if eq $name "firecrackerCheckpointMemoryMaxBytes" -}}
{{- if not (kindIs "string" $value) -}}
{{- if not $numeric -}}
{{- fail "firecrackerCheckpointMemoryMaxBytes must be integer bytes or a decimal byte string" -}}
{{- end -}}
{{- $number := float64 $value -}}
{{- if or (lt $number 0.0) (gt $number 9007199254740991.0) (ne $number (floor $number)) -}}
{{- fail "firecrackerCheckpointMemoryMaxBytes must be exact nonnegative integer bytes; use a decimal string above 2^53-1" -}}
{{- end -}}
{{- $raw = printf "%.0f" $number -}}
{{- end -}}
{{- /* 10^12 is divisible by 4096. Strip leading zeros to avoid octal conversion. */ -}}
{{- $tail := regexReplaceAll "^0+" (regexFind "[0-9]{1,12}$" $raw) "" | default "0" -}}
{{- if or (not (regexMatch "^(0|[1-9][0-9]{0,18})$" $raw))
          (and (eq (len $raw) 19) (gt $raw "9223372036854771712"))
          (ne (mod (int64 $tail) 4096) 0) -}}
{{- fail "firecrackerCheckpointMemoryMaxBytes must be 0 or a multiple of 4096 up to 9223372036854771712 bytes (align to the host page size on 16K/64K ARM64 hosts)" -}}
{{- end -}}
{{- else -}}
{{- $restore := eq $name "firecrackerRestoreConcurrency" -}}
{{- $auto := and $restore (eq $raw "-1") -}}
{{- $bounded := and (regexMatch "^(0|[1-9][0-9]{0,3})$" $raw) (le (int $raw) 1024) -}}
{{- if not (and $numeric (or $auto $bounded)) -}}
{{- fail (printf "node.config.sandboxd.runtimeTuning.%s must be an integer between 0 and 1024%s" $name (ternary " or -1 for automatic restores" "" $restore)) -}}
{{- end -}}
{{- end -}}
{{- $key := get $names $name -}}
{{- if eq $name "runscCliGomaxprocs" -}}
{{- $_ := set $runsc $key $raw -}}
{{- else -}}
{{- $_ := set $resource $key $raw -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $config = include "akernel.runtimeTuningInject" (dict "config" $config "section" "plugin.resource"
    "marker" "# AKERNEL_RUNTIME_RESOURCE_TUNING" "fields" $resource) -}}
{{- $config = include "akernel.runtimeTuningInject" (dict "config" $config "section" "plugin.runtime.runsc"
    "marker" "# AKERNEL_RUNTIME_RUNSC_TUNING" "fields" $runsc "hasMapUnit" $hasMapUnit) -}}
{{- /* Bind fromToml only where available, without reserializing operator TOML. */ -}}
{{- if and (or $resource $runsc) (semverCompare ">=3.17.0" .root.Capabilities.HelmVersion.Version) -}}
{{- tpl (.root.Files.Get "scripts/validate-runtime-tuning.tpl") (dict "Template" .root.Template "config" $config
    "fields" (dict "plugin.resource" $resource "plugin.runtime.runsc" $runsc)) -}}
{{- end -}}
{{- $config -}}
{{- end -}}
