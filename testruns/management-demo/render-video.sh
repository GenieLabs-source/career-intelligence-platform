#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
RENDER_DIR="$(mktemp -d "${TMPDIR:-/tmp}/job-genie-demo.XXXXXX")"
FONT="/System/Library/Fonts/Supplemental/Arial.ttf"
OUTPUT="$SCRIPT_DIR/job-genie-management-demo.mp4"
TEMP_OUTPUT="$SCRIPT_DIR/job-genie-management-demo.tmp.mp4"

trap 'rm -rf "$RENDER_DIR" "$TEMP_OUTPUT"' EXIT

slides=(
  "$ROOT_DIR/testruns/08-resume-upload-page.png"
  "$SCRIPT_DIR/01-seeker-career-dna-matches.png"
  "$SCRIPT_DIR/02-seeker-career-dna-detail.png"
  "$ROOT_DIR/testruns/23-tracker-application-added.png"
  "$ROOT_DIR/testruns/39-coach-booking-confirmed.png"
  "$ROOT_DIR/testruns/42-ai-brain-coach-response.png"
  "$SCRIPT_DIR/03-recruiter-dashboard.png"
  "$SCRIPT_DIR/04-recruiter-job-description.png"
  "$SCRIPT_DIR/05-coach-dashboard.png"
  "$ROOT_DIR/testruns/81-coach-availability-slot-toggled.png"
  "$SCRIPT_DIR/06-coach-packages.png"
  "$ROOT_DIR/testruns/88-coach-settings-page.png"
)

eyebrows=(
  "CAREER DNA INPUT"
  "JOB SEEKER"
  "CAREER DNA"
  "APPLICATION TRACKER"
  "COACH MARKETPLACE"
  "AI GUARDRAILS"
  "RECRUITER"
  "RECRUITER INTELLIGENCE"
  "CAREER COACH"
  "COACH AVAILABILITY"
  "COACH BUSINESS"
  "ACCOUNT CONTROLS"
)

captions=(
  "Build Career DNA from a resume with guarded extraction"
  "Discover roles with explainable Career DNA matches"
  "Inspect role skill and experience evidence behind each score"
  "Track applications through every hiring stage"
  "Move from job discovery to a confirmed coach booking"
  "AI services fail clearly and safely without provider credentials"
  "Keep the complete hiring workflow visible"
  "Create review approve and publish structured job descriptions"
  "Manage bookings sessions preparation and client delivery"
  "Persist exact weekly availability and public scheduling"
  "Configure coaching packages pricing and delivery"
  "Persist notification privacy and account preferences"
)

durations=(4 5 5 4 4 4 4 4 4 4 4 4)
segments=()

ffmpeg -hide_banner -loglevel error -y \
  -f lavfi -i "color=c=0x08131f:s=1280x720:r=30:d=3.5" \
  -vf "setsar=1,drawtext=fontfile=$FONT:text='JOB GENIE':fontcolor=0x65d6c4:fontsize=25:x=(w-text_w)/2:y=228,drawtext=fontfile=$FONT:text='Career Intelligence Platform':fontcolor=white:fontsize=52:x=(w-text_w)/2:y=278,drawtext=fontfile=$FONT:text='End to end management demo':fontcolor=0xb7c8d6:fontsize=27:x=(w-text_w)/2:y=357,drawtext=fontfile=$FONT:text='Job Seeker  |  Recruiter  |  Career Coach':fontcolor=0x8aa1b3:fontsize=20:x=(w-text_w)/2:y=409,fade=t=in:st=0:d=0.3,fade=t=out:st=3.2:d=0.3" \
  -an -c:v libx264 -preset medium -crf 20 -pix_fmt yuv420p -r 30 \
  "$RENDER_DIR/00.mp4"
segments+=("$RENDER_DIR/00.mp4")

for i in "${!slides[@]}"; do
  index=$(printf "%02d" "$((i + 1))")
  duration="${durations[$i]}"
  fade_start=$(awk -v duration="$duration" 'BEGIN { printf "%.2f", duration - 0.3 }')

  ffmpeg -hide_banner -loglevel error -y \
    -loop 1 -framerate 30 -t "$duration" -i "${slides[$i]}" \
    -vf "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,setsar=1,drawbox=x=0:y=h-92:w=iw:h=92:color=0x07111ee6:t=fill,drawtext=fontfile=$FONT:text='${eyebrows[$i]}':fontcolor=0x65d6c4:fontsize=17:x=44:y=h-76,drawtext=fontfile=$FONT:text='${captions[$i]}':fontcolor=white:fontsize=29:x=44:y=h-53,fade=t=in:st=0:d=0.3,fade=t=out:st=$fade_start:d=0.3" \
    -an -c:v libx264 -preset medium -crf 20 -pix_fmt yuv420p -r 30 \
    "$RENDER_DIR/$index.mp4"
  segments+=("$RENDER_DIR/$index.mp4")
done

ffmpeg -hide_banner -loglevel error -y \
  -f lavfi -i "color=c=0x08131f:s=1280x720:r=30:d=5" \
  -vf "setsar=1,drawtext=fontfile=$FONT:text='END TO END VERIFIED':fontcolor=0x65d6c4:fontsize=24:x=(w-text_w)/2:y=181,drawtext=fontfile=$FONT:text='Job seeker  |  Recruiter  |  Career coach':fontcolor=white:fontsize=39:x=(w-text_w)/2:y=237,drawtext=fontfile=$FONT:text='38 core  |  8 browser  |  Live Neo4j  |  API smoke':fontcolor=0xb7c8d6:fontsize=24:x=(w-text_w)/2:y=317,drawtext=fontfile=$FONT:text='Deterministic demo data shown  |  Live AI requires provider credentials':fontcolor=0x8aa1b3:fontsize=19:x=(w-text_w)/2:y=380,drawtext=fontfile=$FONT:text='Validated locally on Docker':fontcolor=0x65d6c4:fontsize=19:x=(w-text_w)/2:y=432,fade=t=in:st=0:d=0.3,fade=t=out:st=4.7:d=0.3" \
  -an -c:v libx264 -preset medium -crf 20 -pix_fmt yuv420p -r 30 \
  "$RENDER_DIR/13.mp4"
segments+=("$RENDER_DIR/13.mp4")

manifest="$RENDER_DIR/segments.ffconcat"
printf 'ffconcat version 1.0\n' > "$manifest"
for segment in "${segments[@]}"; do
  printf "file '%s'\n" "$segment" >> "$manifest"
done

ffmpeg -hide_banner -loglevel error -y -f concat -safe 0 -i "$manifest" \
  -an -c:v copy -movflags +faststart "$TEMP_OUTPUT"
mv "$TEMP_OUTPUT" "$OUTPUT"

printf 'Created %s\n' "$OUTPUT"
