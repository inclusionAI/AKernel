#!/bin/bash
# Select Engine tar transport for simple builds sent to this managed socket.
# Docker itself resolves the global flags, context, environment and config.
docker=/usr/local/libexec/akernel/docker
marker=/run/akernel-managed-engine.ready
if [[ -r $marker ]]; then
    args=("$@")
    i=0
    while ((i < ${#args[@]})); do
        case ${args[i]} in
            --config|--context|-c|--host|-H|--log-level|-l|--tlscacert|--tlscert|--tlskey)
                ((i+=2)) ;;
            --config=*|--context=*|--host=*|--log-level=*|--tlscacert=*|--tlscert=*|--tlskey=*|-c?*|-H?*|-l?*|-D|--debug|--debug=*|--tls|--tls=*|--tlsverify|--tlsverify=*)
                ((i+=1)) ;;
            --) ((i+=1)); break ;;
            *) break ;;
        esac
    done
    case ${args[i]}:${args[i+1]} in
        build:*|image:build|builder:build)
            if IFS= read -r socket < "$marker" &&
                endpoint=$("$docker" "${args[@]:0:i}" context inspect --format '{{.Endpoints.docker.Host}}' 2>/dev/null) &&
                [[ $endpoint == unix://* && -S $socket && ${endpoint#unix://} -ef $socket ]]; then
                export DOCKER_BUILDKIT=0
            fi ;;
    esac
fi
exec "$docker" "$@"
