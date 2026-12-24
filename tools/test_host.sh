#!/usr/bin/env bash
set -euo pipefail
root="$(dirname "$(dirname "$(realpath "$0")")")"
build="$(mktemp -d)"
trap 'rm -rf "$build"' EXIT
cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined \
  -I"$root/components/meshproto/tests/stubs" -I"$root/components/meshproto/include" \
  "$root/components/meshproto/tests/meshproto_test.c" \
  "$root/components/meshproto/src/meshproto.c" -o "$build/meshproto_test"
"$build/meshproto_test"
cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined \
  -I"$root/gateway/main" "$root/gateway/tests/tts_resample_test.c" \
  "$root/gateway/main/voice/tts_resample.c" -o "$build/tts_resample_test"
"$build/tts_resample_test"
cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined \
  -I"$root/gateway/main" "$root/gateway/tests/voice_vad_test.c" \
  "$root/gateway/main/voice/voice_vad.c" -o "$build/voice_vad_test"
"$build/voice_vad_test"
cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined \
  -I"$root/gateway/main" "$root/gateway/tests/voice_session_test.c" \
  "$root/gateway/main/voice/voice_session.c" -o "$build/voice_session_test"
"$build/voice_session_test"
cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined \
  -I"$root/gateway/main" "$root/gateway/tests/barge_handoff_test.c" \
  "$root/gateway/main/voice/barge_handoff.c" -o "$build/barge_handoff_test"
"$build/barge_handoff_test"
cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined \
  -I"$root/gateway/main" "$root/gateway/tests/gw_set_policy_test.c" \
  "$root/gateway/main/services/gw_set_policy.c" -o "$build/gw_set_policy_test"
"$build/gw_set_policy_test"
cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined \
  -I"$root/gateway/main" "$root/gateway/tests/gw_wol_packet_test.c" \
  "$root/gateway/main/services/gw_wol_packet.c" -o "$build/gw_wol_packet_test"
"$build/gw_wol_packet_test"
cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined \
  -I"$root/gateway/main" "$root/gateway/tests/gw_sched_logic_test.c" \
  "$root/gateway/main/services/gw_sched_logic.c" -o "$build/gw_sched_logic_test"
"$build/gw_sched_logic_test"
cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined \
  -I"$root/node/main" "$root/node/tests/node_ota_policy_test.c" \
  "$root/node/main/ota/node_ota_policy.c" -o "$build/node_ota_policy_test"
"$build/node_ota_policy_test"
cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined \
  -I"$root/node_s3/main" "$root/node_s3/tests/node_ota_policy_test.c" \
  "$root/node_s3/main/ota/node_ota_policy.c" -o "$build/node_s3_ota_policy_test"
"$build/node_s3_ota_policy_test"
cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined \
  -I"$root/gateway/main" "$root/gateway/tests/gw_ota_policy_test.c" \
  "$root/gateway/main/ota/gw_ota_policy.c" -o "$build/gw_ota_policy_test"
"$build/gw_ota_policy_test"
bash "$root/components/voice_core/tests/test_host.sh"
bash "$root/listen_clouds/tests/test_host.sh"
bash "$root/gateway_s31/tests/test_host.sh"
bash "$root/gateway_s31/tests/ui_test_host.sh"
