#!/usr/bin/env bash
# Run the existing receiving workflow body; never change release or host state.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
umask 022
logs="$(mktemp -d "${TMPDIR:-/tmp}/xiio-cube-gate.XXXXXX")"
rc=0
run(){
  local name="$1" e=0
  shift
  "$@" >"$logs/$name.log" 2>&1 || e=$?
  cat -- "$logs/$name.log"
  printf 'GATE %s exit=%s\n' "$name" "$e"
  if (( e != 0 )); then rc=1; fi
}
tampered(){
  cp -a native/hex "$logs/tampered"
  printf '\n' >>"$logs/tampered/cli-source/src/xiio.mjs"
  local e=0
  python3 -B scripts/verify-payload-closure.py --hex-root "$logs/tampered" >"$logs/tampered.raw" 2>&1 || e=$?
  cat -- "$logs/tampered.raw"
  printf 'TAMPER_VERIFIER_RAW_EXIT=%s\n' "$e"
  [[ "$e" == 1 ]] && grep -Fxq 'PAYLOAD_CLOSURE=FAIL PAYLOAD_BYTES_MISMATCH:src/xiio.mjs' "$logs/tampered.raw"
}
printf 'RUN_LOGS=%s\n' "$logs"
printf 'LINT=NOT_RUN_UNCHANGED_SIBLING\nREAL_OLLAMA=NOT_RUN_LOCAL\nHOSTED=NOT_RUN_LOCAL\n'
run payload-intact python3 -B scripts/verify-payload-closure.py
run payload-tamper tampered
run receiving-denominator node --test tests/cli-payload-qualification.test.mjs
run extract-receiving python3 - "$logs/receiving.sh" <<'PY'
from pathlib import Path
import sys
workflow = Path(".github/workflows/cli-payload-current.yml").read_text()
marker = "      - name: Qualify receiving CLI package\n"
assert workflow.count(marker) == 1, "RECEIVING_STEP_UNRESOLVED"
step = workflow.split(marker, 1)[1].split("\n      - name: ", 1)[0]
header, body = step.split("        run: |\n", 1)
assert header.strip() == "shell: bash", "RECEIVING_STEP_EXECUTION_CONTRACT_CHANGED"
lines = body.rstrip().splitlines()
assert all(not line.strip() or line.startswith("          ") for line in lines), "RECEIVING_BODY_INVALID"
body = "\n".join(line[10:] for line in lines) + "\n"
assert body.splitlines()[0] == "set -euo pipefail", "RECEIVING_STEP_NOT_FAIL_CLOSED"
Path(sys.argv[1]).write_text(body)
PY
if [[ -s "$logs/receiving.sh" ]]; then
  run receiving bash "$logs/receiving.sh"
else
  printf 'GATE receiving NOT_RUN\n'
fi
run source-adoption npm run test:source-adoption
printf 'GATE_TOTAL_EXIT=%s\n' "$rc"
exit "$rc"
