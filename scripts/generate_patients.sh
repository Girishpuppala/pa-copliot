#!/usr/bin/env bash
# Generate 100 living synthetic patients. Needs Java 17 or newer.
# Seeds and dates are fixed, so the same Synthea build gives the same patients.
set -euo pipefail
cd "$(dirname "$0")/.."

JAR=data/synthea-with-dependencies.jar
URL=https://github.com/synthetichealth/synthea/releases/download/master-branch-latest/synthea-with-dependencies.jar
# The build this project was developed against. "master-branch-latest" changes over time.
TESTED_SHA=c8892b3aaf27ef82827065fc1cd4375d531bd0bb439186a7852b1c72e16f1a05

mkdir -p data
[ -f "$JAR" ] || { curl -fL -o "$JAR.part" "$URL" && mv "$JAR.part" "$JAR"; }

actual=$( (sha256sum "$JAR" 2>/dev/null || shasum -a 256 "$JAR") | cut -d' ' -f1)
if [ "$actual" != "$TESTED_SHA" ]; then
  echo "Note: newer Synthea build than the tested one; patients may differ from the README." >&2
fi

# Without a UTF-8 locale, Java silently drops patients with accented names.
export LC_ALL=C.UTF-8
rm -rf data/synthea
java -jar "$JAR" -s 42 -cs 42 -r 20261201 -e 20261201 -p 100 -a 30-85 \
  --generate.only_alive_patients true \
  --exporter.years_of_history 5 \
  --exporter.baseDirectory data/synthea \
  Massachusetts

count=$(find data/synthea/fhir -name '*.json' ! -name '*Information*' | wc -l | tr -d ' ')
[ "$count" -eq 100 ] || { echo "Expected 100 patients, got $count" >&2; exit 1; }
echo "Patient bundles are in data/synthea/fhir"
