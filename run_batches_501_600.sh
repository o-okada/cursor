#!/usr/bin/env bash
# Download GSI tiles for IDs 501-600 in batches of 10.
# No retries; 60s sleep after each row; 60s pause between batches.
set -euo pipefail
cd /agent/repos/cursor

LOG=/opt/cursor/artifacts/download_501_600.log
: > "$LOG"

commit_ready_rows() {
  local from_id="$1"
  local to_id="$2"
  local out_dir="$3"
  python3 - "$from_id" "$to_id" "$out_dir" <<'PY'
import csv, subprocess, sys
from pathlib import Path

from_id, to_id = int(sys.argv[1]), int(sys.argv[2])
out = Path(sys.argv[3])
with open("values.csv", newline="", encoding="cp932") as f:
    rows = list(csv.reader(f))
for r in rows[1:]:
    if not (r and r[0].isdigit() and from_id <= int(r[0]) <= to_id):
        continue
    rid, png, pgw = r[0], r[1], r[2]
    if not ((out / png).exists() and (out / pgw).exists() and len(r) > 7 and r[7] == "done"):
        print(f"not ready {rid}", flush=True)
        continue
    tracked = subprocess.check_output(["git", "ls-files", str(out / png)], text=True).strip()
    if tracked:
        print(f"already tracked {rid}", flush=True)
        continue
    files = [str(out / png), str(out / pgw), "values.csv"]
    st = subprocess.check_output(["git", "status", "--porcelain", ".gitattributes"], text=True)
    if st.strip():
        files.append(".gitattributes")
    subprocess.check_call(["git", "add", *files])
    subprocess.check_call(
        [
            "git",
            "commit",
            "-m",
            f"Add GSI map image and world file for row {rid}.\n\nMark values.csv ID {rid} as done.",
        ]
    )
    print(f"committed {rid}", flush=True)
PY
}

push_branch() {
  local i
  for i in 1 2 3 4; do
    if git push -u origin cursor/gsi-map-images-529b; then
      echo "PUSH_OK" | tee -a "$LOG"
      return 0
    fi
    echo "push fail try $i" | tee -a "$LOG"
    sleep $((4 * i))
  done
  return 1
}

batches=(
  "501 510 00501_00510"
  "511 520 00511_00520"
  "521 530 00521_00530"
  "531 540 00531_00540"
  "541 550 00541_00550"
  "551 560 00551_00560"
  "561 570 00561_00570"
  "571 580 00571_00580"
  "581 590 00581_00590"
  "591 600 00591_00600"
)

batch_count=${#batches[@]}
idx=0
for batch in "${batches[@]}"; do
  idx=$((idx + 1))
  read -r from_id to_id out_name <<<"$batch"
  out_dir="/agent/repos/cursor/${out_name}"
  mkdir -p "$out_dir"
  echo "===== BATCH ${from_id}-${to_id} -> ${out_name} =====" | tee -a "$LOG"
  set +e
  python3 -u download.py \
    --from-id "$from_id" \
    --to-id "$to_id" \
    --out-dir "$out_dir" \
    --row-sleep-seconds 60 \
    --continue-on-error \
    2>&1 | tee -a "$LOG"
  dl_rc=${PIPESTATUS[0]}
  set -e
  echo "download_exit=${dl_rc}" | tee -a "$LOG"
  commit_ready_rows "$from_id" "$to_id" "$out_dir" | tee -a "$LOG"
  push_branch || true
  if [[ "$idx" -lt "$batch_count" ]]; then
    echo "Sleeping 60s before next batch..." | tee -a "$LOG"
    sleep 60
  fi
done

echo "ALL_BATCHES_DONE" | tee -a "$LOG"
