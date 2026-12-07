#!/usr/bin/env bash
# Tool qualification has one online/offline topology; shared owners supply
# capture, execution, retention and retirement for each fixed product phase.
set -euo pipefail
umask 077
[[ $# == 4 ]] || { printf '%s\n' 'Usage: maintain.sh ROOT ENDPOINT ACTION ROUTE' >&2; exit 2; }
checkout=$1 endpoint=$2 action=$3 route=$4
case $action in package|tests/repo-checks|tests/unit|tests/integration|proof|publish/release) ;; *) printf 'Unknown Tool qualification action: %s\n' "$action" >&2; exit 2 ;; esac
tools=${HUB_RELEASE_ROOT:?Run through make}/tools
export NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
source "$tools/container_operation.sh"
operation_begin "$checkout" qualification tool tests.json
run=$operation_record_run
operation_call --controller 'capture Tool qualification source' untimed stdio \
    bash -c 'trap "" HUP INT TERM; exec "$@"' bash \
    python3 -I -S -B "${HUB_RELEASE_ROOT:?Run through make}/hub/image_build.py" test-source "$checkout" "$run"
operation_call 'render Tool target' 30 stdio "${engine[@]}" compose --env-file /dev/null \
    --project-directory "$run/inputs/repository" -f "$run/inputs/repository/compose/images.yaml" \
    config --no-path-resolution --format json > "$run/inputs/test-profiles.json"
# This issued image supplies the interpreter/resolvers. The candidate artifact
# below is built separately from this operation's captured source.
operation_call 'select issued Tool test environment' 30 stdio python3 -I -S -B \
    "${HUB_RELEASE_ROOT:?Run through make}/hub/image_build.py" selected-image "$checkout" tool "$endpoint" \
    > "$run/inputs/test-image.id"
read -r image < "$run/inputs/test-image.id"
operation_metadata "$run/inputs/test-image.json" image inspect --format \
    '{"id":{{json .Id}}}' "$image"
operation_call 'record qualified Tool image' 30 stdio python3 -I -S -B "${HUB_RELEASE_ROOT:?Run through make}/hub/image_build.py" test-image "$run"
source_tree=$run/inputs/repository
operation_host_identity "$run/inputs/hub" "$image" /usr/local/bin/python "$(id -u)" "$(id -g)"
mkdir "$run/outputs" "$run/outputs/trial"
# Offline proof installs and imports verified native wheels in a temporary venv.
# Its private scratch therefore needs executable library mappings.
common=(--read-only --cap-drop ALL --security-opt no-new-privileges
    --pids-limit 64 --memory 4g --cpus 2 --tmpfs /tmp:rw,nosuid,nodev,exec,size=3g
    --mount "type=bind,src=$source_tree,dst=/source,readonly"
    --mount "type=bind,src=$run/inputs/test_suite.py,dst=/shared-test-suite.py,readonly"
    --env PYTHONDONTWRITEBYTECODE=1 --env PYTHONPATH=/bundle/wheelhouse.pyz:/source
    --workdir /source/tests --entrypoint python)
offline=(--pull never --network none --user "$operation_host_uid:$operation_host_gid")
operation_run untimed "${common[@]}" "${offline[@]}" \
    --mount "type=bind,src=$run/outputs,dst=/output" "$image" -B /source/tools/build_bundle.py /output/wheelhouse.pyz /source
# Subsequent phases consume this exact candidate artifact; the image supplies
# only the already checked interpreter and installed dependency environment.
common+=(--mount "type=bind,src=$run/outputs/wheelhouse.pyz,dst=/bundle/wheelhouse.pyz,readonly")
(cd "$run/outputs" && sha256sum wheelhouse.pyz > SHA256SUMS)
repo_checks() {
    operation_run untimed "${common[@]}" "${offline[@]}" "$image" -B /shared-test-suite.py \
        /source/tests/repo-checks --top-level /source/tests/repo-checks --workers "$REPRO_TEST_WORKERS"
}
unit_tests() {
    local resolver_path
    for resolver_path in /usr/local/bin /opt/uv-current/bin; do
        printf 'Tool artifact suite: uv from %s\n' "$resolver_path"
        operation_run untimed "${common[@]}" "${offline[@]}" \
            --env "PATH=$resolver_path:/usr/local/bin:/usr/bin:/bin" "$image" -S -B /shared-test-suite.py \
            /source/tests/unit --top-level /source/tests --pattern "$REPRO_TEST_PATTERN" --workers "$REPRO_TEST_WORKERS"
    done
}
integration_tests() {
    operation_call --controller --acquisition-receipt "$run/logs/online.retired" \
        'Tool online acquisition proof' untimed stdio bash "$tools/acquire.sh" "$endpoint" "$image" "$route" \
        --retired-receipt "$run/logs/online.retired" "${common[@]}" \
        --mount "type=bind,src=$run/outputs/trial,dst=/trial" -- \
        -S -B -m unittest -v integration.test_wheelhouse.Online > "$run/logs/integration-online.log" 2>&1
    operation_run untimed "${common[@]}" "${offline[@]}" \
        --mount "type=bind,src=$run/outputs/trial,dst=/trial,readonly" "$image" \
        -S -B -m unittest -v integration.test_wheelhouse.Offline
}
case $action in
    package) ;;
    tests/repo-checks) repo_checks ;;
    tests/unit) unit_tests ;;
    tests/integration) integration_tests ;;
    proof|publish/release) repo_checks; unit_tests; integration_tests ;;
    *) printf 'Unknown Tool qualification action: %s\n' "$action" >&2; exit 2 ;;
esac
if [[ $action == publish/release ]]; then
    operation_call --effect 'publish immutable Tool release' untimed stdio \
        bash "$source_tree/tools/publish.sh" "$checkout" "$source_tree" "$run/outputs" "$operation_source_revision" > "$run/logs/publication.log" 2>&1
    operation_effect_pending=false
fi
